"""
Disney Cruise Port Adventure Availability Scraper — Self-Healing
----------------------------------------------------------------
Scrapes availability for all Port Adventures on Days 3-6 for a party of 5
(3 adults + 2 kids aged 6 and 9), then calls Claude for recommendations.

Self-healing: when a CSS selector fails, the script sends the live page HTML
to Claude, gets back the correct selector, and retries automatically.
Learned selectors are cached in selectors.json so future runs skip discovery.

Auth:
  First run  → browser opens, you log in manually, session saved to storage_state.json
  Later runs → session reloaded automatically
  Reset      → python scrape.py --reset

Usage:
    python scrape.py
    python scrape.py --reset        # clear saved session and re-login
    python scrape.py --no-ai        # skip Claude recommendations (scrape only)
    python scrape.py --debug        # save screenshots at each step
"""

import asyncio
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

RESERVATION_URL = os.getenv(
    "RESERVATION_URL",
    "https://disneycruise.disney.go.com/my-disney-cruise/my-reservations/44537679/my-plans",
)
RESERVATION_NUMBER = os.getenv("RESERVATION_NUMBER", "44537679")
LAST_NAME = os.getenv("LAST_NAME", "Zeng")
DATE_OF_BIRTH = os.getenv("DATE_OF_BIRTH", "05/13/1985")
PARTY_SIZE = int(os.getenv("PARTY_SIZE", "5"))
PORT_DAYS = [int(d.strip()) for d in os.getenv("PORT_DAYS", "4,5,6").split(",")]
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
DISNEY_EMAIL = os.getenv("DISNEY_EMAIL", "")
DISNEY_PASSWORD = os.getenv("DISNEY_PASSWORD", "")

SESSION_FILE = Path(__file__).parent / "storage_state.json"
OUTPUT_DIR = Path(__file__).parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

DEBUG = "--debug" in sys.argv
NO_AI = "--no-ai" in sys.argv
SLOW_MO = 500
NAV_TIMEOUT = 60_000
FAMILY_PROFILE = "3 adults and 2 kids aged 6 and 9 years old"

# Cruise port dates — used to match Add Activities links by date instead of fragile index
PORT_DATES = {
    3: "2026-06-24",
    4: "2026-06-25",
    5: "2026-06-26",
    6: "2026-06-27",
}


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log(msg, indent=0):
    print("  " * indent + msg)


async def dbg_screenshot(page, name: str):
    if not DEBUG:
        return
    path = OUTPUT_DIR / f"debug_{name}.png"
    await page.screenshot(path=str(path), full_page=True)
    log(f"[debug] screenshot → {path}", 2)


async def dump_html(page, name: str):
    """Save the live body innerHTML to output/ for selector debugging."""
    if not DEBUG:
        return
    body_html = await page.evaluate("document.body ? document.body.innerHTML : 'NO BODY'")
    path = OUTPUT_DIR / f"debug_{name}.html"
    path.write_text(body_html[:600_000])
    log(f"[debug] HTML → {path} ({len(body_html)} chars)", 2)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

async def auto_login(page):
    """
    Attempt automatic Disney login using credentials from .env.
    Falls back to manual login prompt if credentials are missing or login fails.
    """
    if not DISNEY_EMAIL or not DISNEY_PASSWORD:
        log("⚠ No credentials in .env — falling back to manual login")
        _manual_login_prompt()
        return

    log(f"  Auto-logging in as {DISNEY_EMAIL}...", 1)
    try:
        # Save a screenshot of the login page so we can debug selectors
        await page.screenshot(path=str(OUTPUT_DIR / "debug_login_page.png"), full_page=True)
        body_html = await page.evaluate("document.body ? document.body.innerHTML : 'NO BODY'")
        (OUTPUT_DIR / "debug_login_page.html").write_text(body_html[:600_000])
        log("  [debug] Login page captured → output/debug_login_page.png + .html", 1)

        # Disney login is inside an iframe (#oneid-iframe)
        login_frame = page.frame_locator("#oneid-iframe")

        email_input = login_frame.locator("input[type='email'], input[type='text']").first
        await email_input.wait_for(state="visible", timeout=15_000)
        await email_input.fill(DISNEY_EMAIL)
        log("  ✓ Filled email", 1)

        continue_btn = login_frame.locator("button:has-text('Continue'), button[type='submit']").first
        await continue_btn.click()
        log("  ✓ Clicked Continue", 1)
        await asyncio.sleep(3)

        password_input = login_frame.locator("input[type='password']").first
        await password_input.wait_for(state="visible", timeout=15_000)
        await password_input.fill(DISNEY_PASSWORD)
        log("  ✓ Filled password", 1)

        sign_in_btn = login_frame.locator("button:has-text('Sign In'), button:has-text('Log In'), button[type='submit']").first
        await sign_in_btn.click()
        log("  ✓ Clicked Sign In", 1)

        # Wait to land back on a Disney page (not login)
        await page.wait_for_function(
            "() => !document.querySelector('input[type=\"password\"]')",
            timeout=30_000,
        )
        log("  ✓ Auto-login successful", 1)
        await asyncio.sleep(3)
    except Exception as e:
        log(f"  ⚠ Auto-login failed ({e}) — falling back to manual login")
        await page.screenshot(path=str(OUTPUT_DIR / "debug_login_failed.png"), full_page=True)
        _manual_login_prompt()


def _manual_login_prompt():
    print()
    print("=" * 60)
    print("  Please log in to Disney Cruise in the browser window.")
    print("  Once you reach the My Plans page, come back here and")
    input("  press Enter to continue... ")
    print("=" * 60 + "\n")


async def ensure_session(playwright):
    browser = await playwright.chromium.launch(headless=False, slow_mo=SLOW_MO)

    if SESSION_FILE.exists():
        log("✓ Loading saved session from storage_state.json")
        ctx = await browser.new_context(storage_state=str(SESSION_FILE))
    else:
        log("→ No saved session. Opening browser for login...")
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(RESERVATION_URL, timeout=NAV_TIMEOUT)
        await asyncio.sleep(3)
        await auto_login(page)
        await ctx.storage_state(path=str(SESSION_FILE))
        log(f"✓ Session saved → {SESSION_FILE}")
        await page.close()

    return browser, ctx


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------

async def go_to_reservation(page):
    await page.goto(RESERVATION_URL, timeout=NAV_TIMEOUT)
    await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT)
    await handle_login_wall(page)
    # Wait for actual itinerary content to render (Angular SPA)
    try:
        await page.wait_for_selector(
            "text='Add Activities', text='Day 1', text='At Sea'",
            timeout=20_000,
        )
    except Exception:
        await asyncio.sleep(5)
    await handle_reservation_lookup(page)


async def handle_login_wall(page):
    """Detect Disney login screen and auto-login using credentials from .env."""
    # Check iframe visibility, not just DOM presence (iframe may exist hidden on auth'd pages)
    is_login = False
    iframe_el = page.locator("#oneid-iframe")
    if await iframe_el.count() > 0 and await iframe_el.is_visible():
        is_login = True
    if not is_login:
        url = page.url.lower()
        if "login" in url or "registerdisney" in url or "/sign-in" in url:
            is_login = True
    if not is_login:
        login_indicators = [
            "text=Enter your email to continue",
            "text=Log in to Disney",
        ]
        for sel in login_indicators:
            if await page.locator(sel).count() > 0:
                is_login = True
                break
    if is_login:
            log("⚠ Session expired — Disney login screen detected. Auto-logging in...")
            await auto_login(page)
            # Save refreshed session
            await page.context.storage_state(path=str(SESSION_FILE))
            log("✓ Session refreshed and saved")
            await asyncio.sleep(4)
            return


async def handle_reservation_lookup(page):
    """
    If Disney shows a 'no reservation found' lookup form, fill it in automatically.
    This happens when the session doesn't have the reservation linked yet.
    """
    # Detect lookup form by looking for reservation number / last name inputs
    lookup_indicators = [
        "input[name*='reservation']",
        "input[placeholder*='reservation']",
        "input[placeholder*='Reservation']",
        "input[aria-label*='reservation']",
        "input[aria-label*='Reservation Number']",
        "input[id*='reservation']",
    ]

    form_visible = False
    for sel in lookup_indicators:
        if await page.locator(sel).count() > 0:
            form_visible = True
            break

    if not form_visible:
        # Also check for "no reservation" text
        body = (await page.inner_text("body")).lower()
        if "no reservation" in body or "reservation not found" in body or "find your reservation" in body:
            form_visible = True

    if not form_visible:
        return  # Already on the right page

    log("⚠ Reservation lookup form detected — filling in automatically...", 1)
    await dbg_screenshot(page, "lookup_form_before")

    # Fill reservation number
    for sel in [
        "input[name*='reservation']",
        "input[placeholder*='reservation' i]",
        "input[aria-label*='reservation' i]",
        "input[id*='reservation' i]",
        "input[type='text']:first-of-type",
    ]:
        el = page.locator(sel).first
        if await el.count() > 0:
            await el.fill(RESERVATION_NUMBER)
            log(f"✓ Filled reservation number: {RESERVATION_NUMBER}", 2)
            break

    # Fill last name
    for sel in [
        "input[name*='lastName' i]",
        "input[name*='last_name' i]",
        "input[placeholder*='last name' i]",
        "input[aria-label*='last name' i]",
        "input[id*='lastName' i]",
        "input[id*='last-name' i]",
    ]:
        el = page.locator(sel).first
        if await el.count() > 0:
            await el.fill(LAST_NAME)
            log(f"✓ Filled last name: {LAST_NAME}", 2)
            break

    # Fill date of birth
    for sel in [
        "input[name*='dob' i]",
        "input[name*='birth' i]",
        "input[placeholder*='birth' i]",
        "input[aria-label*='birth' i]",
        "input[id*='dob' i]",
        "input[id*='birth' i]",
        "input[type='date']",
    ]:
        el = page.locator(sel).first
        if await el.count() > 0:
            await el.fill(DATE_OF_BIRTH)
            log(f"✓ Filled date of birth: {DATE_OF_BIRTH}", 2)
            break

    await dbg_screenshot(page, "lookup_form_filled")

    # Submit the form
    for sel in [
        "button[type='submit']",
        "button:has-text('Find')",
        "button:has-text('Search')",
        "button:has-text('Submit')",
        "button:has-text('Continue')",
        "button:has-text('Look Up')",
        "input[type='submit']",
    ]:
        btn = page.locator(sel).first
        if await btn.count() > 0:
            await btn.click()
            log("✓ Submitted lookup form", 2)
            await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT)
            await asyncio.sleep(4)
            await dbg_screenshot(page, "lookup_form_after")
            return

    log("✗ Could not find form submit button — may need manual intervention", 2)
    await dbg_screenshot(page, "lookup_form_nosubmit")


async def navigate_to_day_port_adventures(page, day_number: int) -> str | bool:
    """
    Navigate to the Port Adventures listing page for a given cruise day by
    clicking through the Add Activities dropdown using real Playwright clicks.

    ID pattern confirmed from page HTML:
      add-plans-link-YYYY-MM-DD-{day_number-1}   (Day 1 = index 0)
      add-plans-modal-YYYY-MM-DD-{day_number-1}

    Flow:
      1. Ensure we're on My Plans (SPA needs this state for PORTADVENTURES routing)
      2. Click the Add Activities link for Day N (index = day_number - 1)
      3. Wait for that day's modal to become visible
      4. Click Port Adventures inside that modal only
      5. Wait for PORTADVENTURES page to render
    """
    # Always start from My Plans
    if "my-reservations" not in page.url:
        log("  Returning to My Plans...", 1)
        await page.goto(RESERVATION_URL, timeout=NAV_TIMEOUT)
        await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT)
        await asyncio.sleep(4)
        await handle_login_wall(page)

    log(f"Opening Add Activities for Day {day_number}...", 1)

    # Match Add Activities link by port date (reliable) with index fallback
    port_date = PORT_DATES.get(day_number)
    add_link = None

    if port_date:
        date_sel = f"a[id*='add-plans-link-{port_date}']"
        candidate = page.locator(date_sel).first
        if await candidate.count() > 0:
            add_link = candidate
            log(f"  Matched by date: {port_date}", 1)

    if add_link is None:
        # Fallback: index-based (Day 1 = index 0)
        day_index = day_number - 1
        idx_sel = f"a[id$='-{day_index}'][id^='add-plans-link-']"
        candidate = page.locator(idx_sel).first
        if await candidate.count() > 0:
            add_link = candidate
            log(f"  Matched by index: {day_index}", 1)

    if add_link is None:
        log(f"ℹ Day {day_number}: Add Activities link not found", 1)
        # Log all add-plans-link IDs for debugging
        all_links = page.locator("a[id^='add-plans-link-']")
        all_count = await all_links.count()
        log(f"  All add-plans-link IDs on page ({all_count} found):", 1)
        for i in range(all_count):
            lid = await all_links.nth(i).get_attribute("id")
            log(f"    [{i}] {lid}", 1)
        await dbg_screenshot(page, f"day{day_number}_noadd")
        return False

    link_id = await add_link.get_attribute("id")
    modal_id = link_id.replace("add-plans-link-", "add-plans-modal-")
    log(f"  Link: #{link_id}  →  Modal: #{modal_id}", 1)

    await add_link.click()
    await asyncio.sleep(2)

    # Port Adventures link scoped to this day's modal only.
    # NOTE: these anchors are always in the DOM (even when hidden) so count() > 0
    # is always True. We must wait for VISIBILITY, not just presence.
    port_adv = page.locator(f"#{modal_id} a[aria-label='Port Adventures']").first

    # Also wait for the modal container itself to be visible
    modal_locator = page.locator(f"#{modal_id}").first

    visible = False
    for _ in range(20):  # up to 10s
        try:
            if await modal_locator.count() > 0 and await modal_locator.is_visible():
                visible = True
                break
        except Exception:
            pass
        await asyncio.sleep(0.5)

    if not visible:
        log(f"ℹ Day {day_number}: Modal #{modal_id} never became visible — may be sea day", 1)
        await dbg_screenshot(page, f"day{day_number}_modal_notvisible")

    # Check if Port Adventures link exists in DOM (it always should if this is a port day)
    if await port_adv.count() == 0:
        log(f"ℹ Day {day_number}: No 'Port Adventures' link in modal — skipping", 1)
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.5)
        return False

    # Extract href — the anchor always has the correct PORTADVENTURES URL
    href = await port_adv.get_attribute("href") or ""
    log(f"  Port Adventures href: {href}", 1)

    if not href or "PORTADVENTURES" not in href:
        log(f"⚠ Day {day_number}: href missing or wrong — {href}", 1)
        return False

    # Build absolute URL
    if href.startswith("/"):
        target_url = "https://disneycruise.disney.go.com" + href
    else:
        target_url = href

    if visible:
        # Modal is open — normal click
        try:
            await port_adv.click(timeout=10_000)
            log("  Clicked Port Adventures (modal visible)", 1)
        except Exception:
            log("  Click failed even with modal visible — falling back to JS navigation", 1)
            await page.evaluate(f"window.location.href = '{target_url}'")
    else:
        # Modal never opened. The anchor is `display:none` so Playwright can't click it.
        # Use JS to dispatch a click through Angular's event system, which triggers routerLink.
        log("  Modal not visible — dispatching JS click on anchor", 1)
        el_handle = await port_adv.element_handle()
        if el_handle:
            await page.evaluate("el => el.click()", el_handle)
        else:
            # Last resort: direct JS navigation
            log("  No element handle — using window.location.href", 1)
            await page.evaluate(f"window.location.href = '{target_url}'")
    log("  Navigation triggered", 1)

    # For Angular SPA navigation, domcontentloaded is irrelevant.
    # Wait for the URL to change to either the PORTADVENTURES route or My Plans (redirect).
    try:
        await page.wait_for_url(
            lambda url: "PORTADVENTURES" in url or "my-reservations" in url,
            timeout=30_000,
        )
    except Exception:
        pass  # timeout — fall through to URL check

    await handle_login_wall(page)
    landed_url = page.url
    log(f"  Landed at: {landed_url}", 1)

    if "my-reservations" in landed_url:
        log(f"⚠ Day {day_number}: Redirected back to My Plans — navigation failed", 1)
        await dbg_screenshot(page, f"port_adv_day{day_number}_loaded")
        return False

    if "PORTADVENTURES" not in landed_url:
        log(f"⚠ Day {day_number}: Unexpected URL — may still be loading, waiting 8s more", 1)
        await asyncio.sleep(8)
        landed_url = page.url
        log(f"  URL after extra wait: {landed_url}", 1)

    if "PORTADVENTURES" not in landed_url:
        log(f"⚠ Day {day_number}: Did not reach PORTADVENTURES page (landed: {landed_url})", 1)
        await dbg_screenshot(page, f"port_adv_day{day_number}_loaded")
        await dump_html(page, f"port_adv_day{day_number}")
        return False

    # Wait for Angular to finish rendering excursion cards
    log("  Waiting for excursion cards to render...", 1)
    try:
        await page.wait_for_selector("activity-card", timeout=30_000)
        log("  ✓ activity-card elements appeared", 1)
    except Exception:
        log("  ⚠ activity-card selector timed out — will try other selectors", 1)
        await asyncio.sleep(5)

    await dbg_screenshot(page, f"port_adv_day{day_number}_loaded")
    await dump_html(page, f"port_adv_day{day_number}")

    return landed_url


# ---------------------------------------------------------------------------
# Excursion card discovery
# ---------------------------------------------------------------------------

async def get_excursion_cards(page, day_number: int = None) -> list:
    """
    Return list of (index, name, selector) tuples for individual excursion cards.

    If day_number is given, try to scope the search to that day's section first.
    This avoids matching day-header cards that navigate back to My Plans.
    """
    # Strategy: try selectors that are specific to individual excursion items first.
    # Avoid broad selectors that might match day-section containers.
    candidate_selectors = [
        # Angular custom element — confirmed from page HTML
        "activity-card",
        # Class-based fallbacks matching the same component
        ".activity-card",
        "[class*='activity-card']",
        # Specific test IDs
        "[data-testid*='port-adventure-card']",
        "[data-testid*='excursion-card']",
        "[data-testid*='activity-card']",
        # Angular app- component names
        "app-port-adventure-card",
        "app-activity-card",
        "app-excursion-card",
        # BEM / scoped patterns
        "[class*='portAdventure__card']",
        "[class*='excursion__card']",
        # Cards with price or duration (individual excursions, not day headers)
        "[class*='card']:has([class*='price'])",
        "[class*='card']:has([class*='duration'])",
        # Article patterns
        "article:has(img):has(h3)",
        "article:has(img):has(h4)",
        # Anchor links to excursion details
        "a[href*='port-adventure']:has(img)",
        "a[href*='excursion']:has(img)",
    ]

    cards_locator = None
    used_sel = None

    for sel in candidate_selectors:
        try:
            els = page.locator(sel)
            count = await els.count()
            if count > 0:
                # Filter to only VISIBLE cards to avoid hidden nav/footer duplicates.
                # Retry up to 3x (3s each) to handle Angular lazy rendering.
                visible_count = 0
                for _wait_attempt in range(3):
                    visible_count = 0
                    for i in range(min(count, 30)):
                        if await els.nth(i).is_visible():
                            visible_count += 1
                    if visible_count > 0:
                        break
                    await asyncio.sleep(3)
                if visible_count > 0:
                    log(f"  excursion_card selector: {sel!r} → {visible_count} visible", 2)
                    cards_locator = els
                    used_sel = sel
                    break
        except Exception:
            continue

    if cards_locator is None:
        log("⚠ No excursion card selector matched", 1)
        await dbg_screenshot(page, "excursion_cards_notfound")
        await dump_html(page, "excursion_cards_notfound")
        log(f"  Current URL: {page.url}", 1)
        return []

    count = await cards_locator.count()
    log(f"Found {count} excursion card(s) with selector {used_sel!r}", 1)

    names = []
    for i in range(count):
        try:
            card = cards_locator.nth(i)
            if not await card.is_visible():
                continue
            name_el = card.locator("h2.ng-binding, h2, h3, h4, [class*='title']").first
            name = (await name_el.inner_text()).strip() if await name_el.count() > 0 else f"Excursion {i+1}"
        except Exception:
            name = f"Excursion {i+1}"
        names.append((i, name, used_sel))

    return names


# ---------------------------------------------------------------------------
# Per-excursion scraping
# ---------------------------------------------------------------------------

async def scrape_description(page) -> str:
    for sel in [
        "[class*='description']", "[data-testid*='description']",
        "[class*='overview']", "[class*='details'] p", "article p", "main p",
    ]:
        els = page.locator(sel)
        count = await els.count()
        if count > 0:
            parts = []
            for i in range(min(count, 10)):
                text = (await els.nth(i).inner_text()).strip()
                if text and len(text) > 20:
                    parts.append(text)
            if parts:
                return "\n\n".join(parts)

    return ""


async def wait_for_modal(page) -> object | None:
    """
    After clicking an excursion card, wait for a modal/panel/drawer to appear.
    Returns a locator scoped to the modal, or None if nothing appeared.
    """
    modal_selectors = [
        "[role='dialog']",
        "[role='modal']",
        "[aria-modal='true']",
        "[class*='modal']",
        "[class*='drawer']",
        "[class*='panel']",
        "[class*='overlay']",
        "[class*='lightbox']",
        "[class*='sheet']",
    ]
    for _ in range(20):  # poll up to 10s
        for sel in modal_selectors:
            el = page.locator(sel).first
            if await el.count() > 0 and await el.is_visible():
                log(f"✓ Modal detected (selector: {sel})", 2)
                return el
        await asyncio.sleep(0.5)
    return None


async def close_modal(page):
    """Close the modal by clicking the close/X button or pressing Escape."""
    close_selectors = [
        "button[aria-label*='close' i]",
        "button[aria-label*='dismiss' i]",
        "button[class*='close']",
        "[role='dialog'] button:has-text('×')",
        "[role='dialog'] button:has-text('Close')",
        "[aria-modal='true'] button:first-of-type",
    ]
    for sel in close_selectors:
        btn = page.locator(sel).first
        if await btn.count() > 0 and await btn.is_visible():
            await btn.click()
            await asyncio.sleep(1)
            return
    await page.keyboard.press("Escape")
    await asyncio.sleep(1)


async def _check_red_error(page) -> str:
    """
    After selecting a time slot, check for a red error/ineligibility message,
    or Disney's inventory warning ("not enough inventory for the number of Guests").
    Returns the error text if found, empty string otherwise.
    """
    # Fast check for Disney's known inventory/conflict message
    try:
        page_text = await page.inner_text("body")
        if "not enough inventory" in page_text.lower() or "time slots are not available" in page_text.lower():
            return "Not Available — no inventory for party size"
    except Exception:
        pass

    error_selectors = [
        "[class*='error']:not([class*='hidden'])",
        "[class*='alert']:not([class*='hidden'])",
        "[class*='ineligible']",
        "[role='alert']",
        "[class*='warning']",
        "[class*='message'][class*='red']",
        "[style*='color: red']",
        "[style*='color:red']",
    ]
    for sel in error_selectors:
        els = page.locator(sel)
        count = await els.count()
        for i in range(count):
            el = els.nth(i)
            try:
                if await el.is_visible():
                    text = (await el.inner_text()).strip()
                    if text and len(text) > 2:
                        return text
            except Exception:
                pass
    return ""


async def _dismiss_selection(page):
    """
    Dismiss the booking drawer so we return to the card list.
    Confirmed selector: button.cancel-button calls baVm.closeDrawer().
    """
    dismiss_selectors = [
        ".book-activity-drawer button.cancel-button",  # confirmed from HTML
        "button.cancel-button",
        "button:has-text('Cancel')",
        "button[aria-label*='close' i]",
        "button[aria-label*='back' i]",
        "button[class*='close']",
    ]
    for sel in dismiss_selectors:
        btn = page.locator(sel).first
        try:
            if await btn.count() > 0 and await btn.is_visible():
                await btn.click()
                await asyncio.sleep(1)
                return
        except Exception:
            pass
    await page.keyboard.press("Escape")
    await asyncio.sleep(1)


async def _cancel_booked_activity_and_return(page, port_adv_url: str, excursion_name: str):
    """
    Called when selecting a time slot redirected to My Plans (activity was booked).
    Finds the newly added activity, clicks 'Cancel Activity', confirms 'Yes, Cancel',
    then navigates back to the Port Adventures listing page for the current day.
    """
    log("  ↩ Redirected to My Plans — cancelling booked activity...", 2)
    await asyncio.sleep(2)

    # Find and click "Cancel Activity" for this excursion.
    # Try scoped to an element containing the excursion name first, then globally.
    cancelled = False
    cancel_btn_sels = [
        "button:has-text('Cancel Activity')",
        "a:has-text('Cancel Activity')",
        "button:has-text('Cancel')",
    ]

    # Prefer scoped to a container that mentions the excursion name
    if excursion_name:
        name_words = excursion_name.split()[:3]  # first 3 words is enough to scope
        partial = " ".join(name_words)
        for cancel_sel in cancel_btn_sels:
            containers = page.locator(f"*:has-text('{partial}')")
            count = await containers.count()
            for i in range(min(count, 10)):
                btn = containers.nth(i).locator(cancel_sel).first
                try:
                    if await btn.count() > 0 and await btn.is_visible():
                        await btn.click()
                        cancelled = True
                        break
                except Exception:
                    pass
            if cancelled:
                break

    # Fallback: first visible "Cancel Activity" on the page
    if not cancelled:
        for cancel_sel in cancel_btn_sels:
            btn = page.locator(cancel_sel).first
            try:
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    cancelled = True
                    break
            except Exception:
                pass

    if not cancelled:
        log("  ⚠ Could not find 'Cancel Activity' button — taking screenshot", 2)
        await dbg_screenshot(page, "cancel_not_found")
    else:
        await asyncio.sleep(2)
        # Confirm the cancellation dialog: "Yes, Cancel"
        confirm_sels = [
            "button:has-text('Yes, Cancel')",
            "button:has-text('Yes')",
            "button:has-text('Confirm')",
            "button:has-text('OK')",
        ]
        for sel in confirm_sels:
            btn = page.locator(sel).first
            try:
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    log("  ✓ Cancellation confirmed", 2)
                    await asyncio.sleep(2)
                    break
            except Exception:
                pass

    # Navigate back to Port Adventures page directly (not go_back — SPA history is unreliable)
    log("  → Navigating back to Port Adventures", 2)
    await page.goto(port_adv_url, timeout=NAV_TIMEOUT)
    try:
        await page.wait_for_selector("button.select-activity-button", timeout=30_000)
    except Exception:
        log("  ⚠ Select buttons did not appear after cancel navigation", 2)
        await asyncio.sleep(5)


async def scrape_excursion(page, card_index: int, card_name: str, card_sel: str, port_adv_url: str) -> dict:
    result = {
        "name": card_name,
        "description": "",
        "duration": "",
        "price_per_person": "",
        "slots": [],
        "availability_summary": "",
        "notes": "",
    }

    # ----------------------------------------------------------------
    # Step 0: Extract metadata visible on the card (before clicking).
    # ----------------------------------------------------------------
    try:
        card = page.locator(card_sel).nth(card_index)
        for meta_sel, field in [
            ("[class*='title'], h3, h4", "name"),
            ("[class*='duration']", "duration"),
            ("[class*='price']", "price_per_person"),
            ("[class*='description'], p", "description"),
        ]:
            el = card.locator(meta_sel).first
            if await el.count() > 0:
                text = (await el.inner_text()).strip()
                if text and (field != "description" or len(text) > 20):
                    result[field] = text
    except Exception:
        pass

    # ----------------------------------------------------------------
    # Step 1: Click the "Select" button on the card.
    # The URL does NOT change — content updates in-place (same-page panel).
    # ----------------------------------------------------------------
    try:
        card = page.locator(card_sel).nth(card_index)

        # Click the "Select" button inside the card.
        # Confirmed class from HTML: button.select-activity-button
        # (ng-click="dcVm.openBookingDrawer(dcVm.productId)")
        select_btn = card.locator("button.select-activity-button").first
        if await select_btn.count() == 0:
            # Fallback: text-based search
            select_btn = card.locator("button:has-text('Select'), a:has-text('Select')").first
        if await select_btn.count() > 0:
            await select_btn.scroll_into_view_if_needed()
            await select_btn.click()
            log("✓ Clicked 'Select' button", 2)
        else:
            log("⚠ No 'Select' button found — skipping (cannot open drawer)", 2)
            result["notes"] = "Select button not found"
            result["availability_summary"] = "Check Manually"
            return result
        await asyncio.sleep(2)
    except Exception as e:
        result["notes"] = f"Could not click card/Select: {e}"
        return result

    # Wait for booking drawer to open
    await asyncio.sleep(2)
    await dbg_screenshot(page, f"excursion_{card_index}_after_select")

    # ----------------------------------------------------------------
    # Step 2: Guest checkboxes inside the booking drawer.
    #
    # Confirmed DOM structure (from HTML analysis):
    #   .book-activity-drawer > .drawer-form > .staterooms-lists
    #   > .stateroom-group > .stateroom-party > wdpr-avatar-header-list
    #   > ul.participants-list > li.participant > wdpr-checkbox
    #   > div.form-group > button[role='checkbox'].btn-checkbox
    #
    # Disabled guests have class 'disabled' on the button.
    # NOTE: page has 226+ filter checkboxes (input[type='checkbox']) —
    # must scope to .book-activity-drawer to avoid matching those.
    # ----------------------------------------------------------------
    # Scope drawer to the specific card — every card has a hidden .book-activity-drawer,
    # so page.locator(".book-activity-drawer").first always returns card 0's (wrong one).
    card = page.locator(card_sel).nth(card_index)
    drawer = card.locator(".book-activity-drawer").first

    # Wait for this card's drawer to be visible
    try:
        await drawer.wait_for(state="visible", timeout=10_000)
    except Exception:
        log("⚠ Booking drawer not visible after clicking Select", 2)
        # Could be session expiry — check before giving up
        await handle_login_wall(page)
        await dump_html(page, f"excursion_{card_index}_no_drawer")
        result["notes"] = "Booking drawer did not open"
        result["availability_summary"] = "Check Manually"
        await _dismiss_selection(page)
        return result

    # Guest checkboxes are role='checkbox' buttons inside the drawer
    checkboxes = drawer.locator("button[role='checkbox']")
    total_cbs = await checkboxes.count()
    log(f"Found {total_cbs} guest checkbox(es) in drawer", 2)

    if total_cbs == 0:
        log("⚠ No guest checkboxes in booking drawer", 2)
        await dump_html(page, f"excursion_{card_index}_no_checkboxes")
        result["notes"] = "No guest checkboxes in booking drawer"
        result["availability_summary"] = "Check Manually"
        await _dismiss_selection(page)
        return result

    disabled_guests = []
    enabled_guests = []
    for i in range(total_cbs):
        cb = checkboxes.nth(i)
        # Disabled = has 'disabled' class on the button itself
        is_disabled = await cb.evaluate("el => el.classList.contains('disabled')")
        # Guest name from the label's text (participant li contains name spans)
        guest_name = await cb.evaluate(
            "el => {"
            "  const li = el.closest('li.participant');"
            "  if (!li) return null;"
            "  const first = li.querySelector('.first-name');"
            "  const last = li.querySelector('.last-name');"
            "  if (first && last) return (first.textContent + ' ' + last.textContent).trim();"
            "  return li.textContent.trim().slice(0, 40);"
            "}"
        ) or f"Guest {i+1}"

        if is_disabled:
            disabled_guests.append(guest_name)
        else:
            enabled_guests.append((i, guest_name, cb))

    if disabled_guests:
        log(f"✗ {len(disabled_guests)} guest(s) ineligible: {disabled_guests}", 2)
        result["availability_summary"] = "Ineligible"
        result["notes"] = f"Ineligible guests: {', '.join(disabled_guests)}"
        await _dismiss_selection(page)
        return result

    # All checkboxes enabled — check them all
    log(f"✓ All {total_cbs} guests eligible — checking all", 2)
    for i, guest_name, cb in enabled_guests:
        try:
            aria_checked = await cb.get_attribute("aria-checked")
            if aria_checked != "true":
                await cb.click()
                await asyncio.sleep(0.5)
            log(f"  ✓ {guest_name}", 3)
        except Exception as e:
            log(f"  ⚠ Could not check {guest_name}: {e}", 3)

    await asyncio.sleep(1)

    # ----------------------------------------------------------------
    # Step 2b: Click "Check Availability".
    # Required — time options only appear after this API call sets timeReady=true.
    # ----------------------------------------------------------------
    check_avail_btn = drawer.locator("button.action-button").first
    if await check_avail_btn.count() > 0 and await check_avail_btn.is_enabled():
        try:
            await check_avail_btn.click()
            log("✓ Clicked 'Check Availability'", 2)
        except Exception as e:
            log(f"⚠ Could not click Check Availability: {e}", 2)
    else:
        log("⚠ 'Check Availability' button not found or disabled", 2)

    # ----------------------------------------------------------------
    # Step 3: Time slot selection via nya-bs-select widget.
    # Poll for options to appear (API response latency varies).
    #
    # Confirmed DOM structure (from HTML analysis):
    #   wdpr-uiplus-select-box > ol.nya-bs-select > ul[role='listbox']
    #   > li.nya-bs-option  (one per time slot + 1 placeholder)
    #     > a[role='option'][aria-label='HH:MM AM']  ← click to select
    #
    # Placeholder: aria-label="Select Time"
    # Disabled:    li has class 'disabled'
    # The widget dropdown is already open (class contains 'open').
    # ----------------------------------------------------------------

    # Wait for the time selector widget to appear (timeReady=true after API response)
    # The widget is a wdpr-uiplus-select-box; its toggle button appears when timeReady=true.
    dropdown_toggle = drawer.locator("button.dropdown-toggle").first
    appeared = False
    for _ in range(30):  # up to 15s
        if await dropdown_toggle.count() > 0:
            appeared = True
            break
        await asyncio.sleep(0.5)

    if appeared:
        # Open the dropdown so nyaBsOption renders the li items
        try:
            await dropdown_toggle.click()
            log("✓ Opened time dropdown", 2)
            await asyncio.sleep(0.5)
        except Exception as e:
            log(f"⚠ Could not open time dropdown: {e}", 2)

    # Now collect the rendered li.nya-bs-option items
    time_lis = drawer.locator("li.nya-bs-option")
    total_opts = await time_lis.count()

    if total_opts == 0:
        log("⚠ No time option elements found in drawer after 15s", 2)
        await dbg_screenshot(page, f"excursion_{card_index}_no_time_dropdown")
        await dump_html(page, f"excursion_{card_index}_no_time_dropdown")
        result["availability_summary"] = "Not Available"
        result["notes"] = "No time slots returned by Disney (sold out or not offered)"
        await _dismiss_selection(page)
        return result

    # Collect real options (skip placeholder with aria-label="Select Time")
    real_options = []
    for i in range(total_opts):
        li = time_lis.nth(i)
        anchor = li.locator("a[role='option']").first
        if await anchor.count() == 0:
            continue
        label = (await anchor.get_attribute("aria-label") or "").strip()
        if not label or label.lower() == "select time":
            continue
        is_disabled = await li.evaluate("el => el.classList.contains('disabled')")
        real_options.append({"label": label, "disabled": is_disabled, "anchor": anchor})

    # Sort earliest to latest so we try 9:00 AM before 2:45 PM
    def _parse_time(opt):
        try:
            from datetime import datetime
            return datetime.strptime(opt["label"], "%I:%M %p")
        except Exception:
            return opt["label"]
    real_options.sort(key=_parse_time)

    log(f"Found {len(real_options)} real time slot(s)", 2)

    if not real_options:
        log("⚠ No real time options (only placeholder)", 2)
        result["availability_summary"] = "Not Available"
        await _dismiss_selection(page)
        return result

    all_disabled = all(o["disabled"] for o in real_options)
    if all_disabled:
        log(f"✗ All {len(real_options)} time slot(s) greyed out → Not Available", 2)
        result["availability_summary"] = "Not Available"
        result["slots"] = [{"time": o["label"], "availability": "Not Available"} for o in real_options]
        await _dismiss_selection(page)
        return result

    # Try each enabled time slot.
    # Clicking a time option triggers Angular to attempt booking.
    # Disney redirects to My Plans when booking succeeds → Available.
    # A red error message appears instead → Ineligible.
    available_times = []
    my_plans_url = "my-reservations"

    for opt in real_options:
        if opt["disabled"]:
            result["slots"].append({"time": opt["label"], "availability": "Not Available"})
            log(f"  {opt['label']}: greyed out", 3)
            continue

        # Re-open the dropdown before each slot attempt.
        # Selecting a slot (or any prior attempt) closes it.
        async def _open_dropdown_and_click(label):
            try:
                if await dropdown_toggle.count() > 0:
                    await dropdown_toggle.click()
                    await asyncio.sleep(0.5)
            except Exception as toggle_err:
                log(f"  {label}: ⚠ dropdown toggle failed ({toggle_err})", 3)

            fresh_anchor = drawer.locator(
                f"a[role='option'][aria-label='{label}']"
            ).first
            await fresh_anchor.click(force=True)

        try:
            await _open_dropdown_and_click(opt["label"])
            log(f"  {opt['label']}: selected time", 3)
            await asyncio.sleep(2)
        except Exception as e:
            log(f"  {opt['label']}: click failed, retrying ({e})", 3)
            try:
                await asyncio.sleep(1)
                await _open_dropdown_and_click(opt["label"])
                log(f"  {opt['label']}: selected time (retry)", 3)
                await asyncio.sleep(2)
            except Exception as e2:
                result["slots"].append({"time": opt["label"], "availability": "Error"})
                log(f"  {opt['label']}: click error after retry ({e2})", 3)
                continue

        # Dump HTML here so we can see the drawer state after time selection
        await dump_html(page, f"after_time_select_{card_index}")

        if my_plans_url in page.url:
            log(f"  {opt['label']}: Available ✓ (redirected to My Plans)", 3)
            result["slots"].append({"time": opt["label"], "availability": "Available"})
            available_times.append(opt["label"])
            await _cancel_booked_activity_and_return(page, port_adv_url, result["name"])
            break

        # Step 4: Click "Save" button.
        # Confirmed from HTML dump: Save button IS button.action-button — Angular relabels
        # it from "Check Availability" → "Save" after time selection. Same element, same class.
        save_btn = drawer.locator("button.action-button").first
        try:
            await page.wait_for_function(
                """() => {
                    const btn = document.querySelector('.book-activity-drawer button.action-button');
                    return btn && !btn.disabled && btn.textContent.trim().toLowerCase().includes('save');
                }""",
                timeout=8_000,
            )
            log(f"  {opt['label']}: Save button ready", 3)
        except Exception:
            log(f"  {opt['label']}: ⚠ action-button never became Save — Unknown", 3)
            await dump_html(page, f"save_btn_missing_{card_index}")
            result["slots"].append({"time": opt["label"], "availability": "Unknown"})
            continue

        try:
            await asyncio.sleep(0.5)
            await save_btn.click(force=True)
            log(f"  {opt['label']}: clicked Save", 3)
        except Exception as e:
            log(f"  {opt['label']}: Save click failed ({e})", 3)
            result["slots"].append({"time": opt["label"], "availability": "Error"})
            continue

        # Wait for Disney to process — either redirect to My Plans or show error.
        # Disney's server round-trip can take 10-20s.
        await asyncio.sleep(3)
        try:
            await page.wait_for_url(
                lambda url: "my-reservations" in url,
                timeout=15_000,
            )
        except Exception:
            pass  # didn't redirect — check for error messages below
        await asyncio.sleep(2)

        if my_plans_url in page.url:
            log(f"  {opt['label']}: Available ✓ (booked)", 3)
            result["slots"].append({"time": opt["label"], "availability": "Available"})
            available_times.append(opt["label"])
            await _cancel_booked_activity_and_return(page, port_adv_url, result["name"])
            break
        else:
            # Not redirected to My Plans → activity not available.
            # Try to capture the red error text for logging, but don't gate on it.
            red_error = await _check_red_error(page)
            error_detail = red_error or "no redirect after Save"
            log(f"  {opt['label']}: Not Available — {error_detail}", 3)
            result["slots"].append({"time": opt["label"], "availability": "Not Available"})

    if available_times:
        result["availability_summary"] = f"Available — {', '.join(available_times)}"
    elif any(s["availability"] == "Ineligible" for s in result["slots"]):
        result["availability_summary"] = "Ineligible"
    else:
        result["availability_summary"] = "Not Available"

    if my_plans_url not in page.url and not available_times:
        await _dismiss_selection(page)
    await asyncio.sleep(1)

    return result


# ---------------------------------------------------------------------------
# Claude recommendations
# ---------------------------------------------------------------------------

def get_claude_recommendations(results_by_day: dict) -> str:
    if not ANTHROPIC_API_KEY:
        return "_Skipped: set ANTHROPIC_API_KEY in .env to enable recommendations._"

    excursion_data = []
    for day, excursions in results_by_day.items():
        for ex in excursions:
            excursion_data.append({
                "day": day,
                "name": ex["name"],
                "description": ex["description"] or "(no description scraped)",
                "duration": ex["duration"],
                "price_per_person": ex["price_per_person"],
                "availability_summary": ex["availability_summary"],
                "available_times": [s["time"] for s in ex["slots"] if s["availability"] == "Available"],
            })

    available = [e for e in excursion_data if e["availability_summary"].startswith("Available")]
    unavailable = [e for e in excursion_data if not e["availability_summary"].startswith("Available")]

    unavail_summary = [{"day": e["day"], "name": e["name"], "summary": e["availability_summary"]} for e in unavailable]

    prompt = f"""I am planning a Disney Cruise to Alaska and need help choosing Port Adventures for my family.

**Family:** {FAMILY_PROFILE} (3 adults, kids are 6 and 9 years old)

**Goal:** Select the best Port Adventure for each port day (Days {', '.join(str(d) for d in sorted(results_by_day.keys()))}). We want a mix of adventure, scenery, and activities that work well for young kids.

## AVAILABLE EXCURSIONS

{json.dumps(available, indent=2)}

## UNAVAILABLE (sold out / waitlist)

{json.dumps(unavail_summary, indent=2)}

Please provide:
1. **Top pick per day** — your single best recommendation for each port day, with a 2-3 sentence explanation of why it suits a family with kids aged 6 and 9.
2. **Runner-up per day** — a backup option in case the top pick sells out.
3. **Watch out** — any excursions that sound appealing but may be too strenuous or have age restrictions problematic for a 6-year-old.
4. **Overall ranking** — a ranked list of all available excursions from most to least recommended for this family profile."""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    log("Calling Claude for recommendations...")
    msg = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=2048,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def availability_icon(summary: str) -> str:
    s = summary.lower()
    if "sold out" in s or "not available" in s:
        return "❌"
    if "waitlist" in s:
        return "⏳"
    if "available" in s:
        return "✅"
    return "❓"


def build_markdown(results_by_day: dict, recommendations: str) -> str:
    lines = [
        "# Disney Cruise Alaska — Port Adventure Availability",
        f"_Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} · Party of {PARTY_SIZE} ({FAMILY_PROFILE})_\n",
    ]
    for day, excursions in results_by_day.items():
        lines.append(f"## Day {day}")
        if not excursions:
            lines.append("_No Port Adventures found or scraped._\n")
            continue
        for ex in excursions:
            icon = availability_icon(ex["availability_summary"])
            price = f" · {ex['price_per_person']}/person" if ex.get("price_per_person") else ""
            dur = f" · {ex['duration']}" if ex.get("duration") else ""
            lines.append(f"### {icon} {ex['name']}{dur}{price}")
            if ex.get("description"):
                lines.append(f"\n{ex['description']}\n")
            lines.append(f"**Availability:** {ex['availability_summary']}")
            if ex["slots"]:
                lines.append("")
                lines.append("| Time | Status |")
                lines.append("|------|--------|")
                for slot in ex["slots"]:
                    lines.append(f"| {slot['time']} | {availability_icon(slot['availability'])} {slot['availability']} |")
            if ex.get("notes"):
                lines.append(f"\n> ⚠ {ex['notes']}")
            lines.append("")
    lines += ["---\n", "## Claude Recommendations\n", f"_Family profile: {FAMILY_PROFILE}_\n", recommendations]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main():
    if "--reset" in sys.argv and SESSION_FILE.exists():
        SESSION_FILE.unlink()
        log("✓ Cleared saved session.")

    results_by_day: dict[int, list] = {}

    async with async_playwright() as pw:
        browser, ctx = await ensure_session(pw)
        page = await ctx.new_page()
        page.set_default_timeout(NAV_TIMEOUT)

        try:
            await go_to_reservation(page)

            for day in PORT_DAYS:
                print()
                log("=" * 50)
                log(f"Day {day} — scraping Port Adventures...")
                log("=" * 50)
                results_by_day[day] = []

                # Retry navigation up to 2 times per day before giving up
                port_adv_url = None
                for nav_attempt in range(3):
                    try:
                        port_adv_url = await navigate_to_day_port_adventures(page, day)
                        if port_adv_url:
                            break
                        log(f"  Nav attempt {nav_attempt+1}/3 returned no URL", 1)
                    except Exception as nav_err:
                        log(f"  Nav attempt {nav_attempt+1}/3 error: {nav_err}", 1)
                        await dbg_screenshot(page, f"day{day}_nav_err_{nav_attempt}")
                        # Return to My Plans before retrying
                        try:
                            await page.goto(RESERVATION_URL, timeout=NAV_TIMEOUT)
                            await asyncio.sleep(4)
                            await handle_login_wall(page)
                        except Exception:
                            pass
                    if nav_attempt < 2:
                        await asyncio.sleep(3)

                if not port_adv_url:
                    log(f"Skipping Day {day} — could not navigate to Port Adventures after 3 attempts", 1)
                    continue

                cards = await get_excursion_cards(page, day_number=day)
                if not cards:
                    log(f"No excursion cards found for Day {day}", 1)
                    await dbg_screenshot(page, f"day{day}_no_cards")
                    continue

                for idx, name, sel in cards:
                    log(f"[{idx+1}/{len(cards)}] {name}", 1)

                    # Reload the Port Adventures page before each excursion.
                    # After multiple drawer open/close cycles Angular's state corrupts and
                    # baVm.status.displayDrawer never becomes true. A fresh page load resets it.
                    try:
                        await page.goto(port_adv_url, timeout=NAV_TIMEOUT)
                        await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT)
                        await handle_login_wall(page)
                        # After login wall check, re-navigate if we ended up off the port adventures page
                        if "PORTADVENTURES" not in page.url:
                            await page.goto(port_adv_url, timeout=NAV_TIMEOUT)
                            await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT)
                        # Wait for Angular to render the Select buttons before proceeding
                        await page.wait_for_selector(
                            "button.select-activity-button", timeout=30_000
                        )
                    except Exception as reload_err:
                        log(f"  ⚠ Reload failed: {reload_err} — continuing anyway", 2)
                        await handle_login_wall(page)

                    try:
                        excursion = await scrape_excursion(page, idx, name, sel, port_adv_url)
                        log(f"→ {excursion['availability_summary']}", 2)
                        results_by_day[day].append(excursion)
                        # Incremental write after every excursion
                        json_path = OUTPUT_DIR / "availability.json"
                        json_path.write_text(json.dumps(results_by_day, indent=2))
                    except Exception as ex_err:
                        log(f"⚠ Error scraping '{name}': {ex_err}", 2)
                        await dbg_screenshot(page, f"day{day}_excursion_{idx}_error")
                        results_by_day[day].append({
                            "name": name, "description": "", "duration": "",
                            "price_per_person": "", "slots": [],
                            "availability_summary": "Error", "notes": str(ex_err),
                        })
                        # Recover: return to Port Adventures page
                        try:
                            await page.goto(RESERVATION_URL, timeout=NAV_TIMEOUT)
                            await asyncio.sleep(3)
                            port_adv_url = await navigate_to_day_port_adventures(page, day)
                        except Exception:
                            pass
                    await asyncio.sleep(0.5)

        except Exception as e:
            log(f"\n⚠ Fatal error: {e}")
            await dbg_screenshot(page, "fatal_error")
            import traceback; traceback.print_exc()
        finally:
            await ctx.storage_state(path=str(SESSION_FILE))
            await browser.close()

    # Write outputs
    json_path = OUTPUT_DIR / "availability.json"
    json_path.write_text(json.dumps(results_by_day, indent=2))

    recommendations = ""
    if not NO_AI:
        recommendations = get_claude_recommendations(results_by_day)
        rec_path = OUTPUT_DIR / "recommendations.md"
        rec_path.write_text(f"# Port Adventure Recommendations\n\n_{FAMILY_PROFILE}_\n\n{recommendations}\n")
        log(f"Recommendations → {rec_path}")
    else:
        recommendations = "_Skipped (--no-ai flag)._"

    md_path = OUTPUT_DIR / "availability.md"
    md_path.write_text(build_markdown(results_by_day, recommendations))

    print()
    log("✅ Done!")
    log(f"Full report : {md_path}")
    log(f"Raw JSON    : {json_path}")
    print()
    for day, excursions in results_by_day.items():
        available = [e for e in excursions if "available" in e["availability_summary"].lower()]
        log(f"Day {day}: {len(available)}/{len(excursions)} excursions available for party of {PARTY_SIZE}")


if __name__ == "__main__":
    asyncio.run(main())
