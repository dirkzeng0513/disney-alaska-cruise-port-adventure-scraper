# Scraper Notes — Disney Cruise Alaska 2026

Reservation `44537679` · Party of 5 (3 adults + kids aged 6 and 9)

## Port Days

| Day | Port | Date | Port Code |
|-----|------|------|-----------|
| 4 | Skagway, Alaska | 2026-06-25 | SGY |
| 5 | Juneau, Alaska | 2026-06-26 | JNU |
| 6 | Ketchikan, Alaska | 2026-06-27 | KTN |

Day 3 is Glacier Viewing (Stikine Icecap) — has Port Adventures but was excluded from scraping.

## URL Structure

Port Adventures listing page per day:
```
https://disneycruise.disney.go.com/my-disney-cruise/44537679/PORTADVENTURES/YYYY-MM-DD/?ship=DW&port=XXX
```

My Plans page:
```
https://disneycruise.disney.go.com/my-disney-cruise/my-reservations/44537679/my-plans
```

Port Adventures listing page per day (example for Day 4 — 2026-06-25):
```
https://disneycruise.disney.go.com/my-disney-cruise/44537679/PORTADVENTURES/2026-06-25/?ship=DW&port=SGY
```

Individual program selection (drop-down embedded in the **same** per-day page — URL does not change):
```
https://disneycruise.disney.go.com/my-disney-cruise/44537679/PORTADVENTURES/2026-06-25/?ship=DW&port=SGY
```

If a program **is available and a time is selected**, the page **redirects back to My Plans**:
```
https://disneycruise.disney.go.com/my-disney-cruise/my-reservations/44537679/my-plans
```
→ Activity now appears in the My Plans list  
→ Must click **"Cancel Activity"** then confirm **"Yes, Cancel"**  
→ Then navigate back to the Port Adventures page and continue with the next activity  
→ Goal: compile a list of all activities available for a party of 5 **without permanently booking anything**

## Page Structure (Angular 18 SPA)

- My Plans is a vertical itinerary list — not tabs
- Each day row has an `<add-plans>` component containing an `<a role="button">` (not a `<button>`)
- Clicking "Add Activities" opens a `div.add-plans-modal` popover
- Port Adventures items inside the popover: `a.row-anchor.actTypeItem[aria-label="Port Adventures"][href*="PORTADVENTURES"]`
- These anchors are in the DOM even when hidden — hrefs can be extracted without opening the popover

## Excursion Cards

On the PORTADVENTURES listing page, individual excursion cards are Angular `<activity-card>` custom elements.

Known class structure:
- `activity-card` — root custom element
- `.activity-card` — inner div with card layout
- `.activity-card-img-container` — left image column
- `.activity-card-body-container` — right content column
- `.activity-card-title` — excursion name (`h4`)
- `.activity-card-time` — departure time
- `.activity-card-info` — label/detail rows (date, duration, price)

## Booking Flow Per Excursion

Clicking an excursion card does NOT navigate to a new URL — same URL, content updates in place (modal or panel).

**Step-by-step flow:**

1. Click the **"Select"** button on the card
2. **Guest checkboxes** appear — one per party member (5 total)
   - If a name/checkbox is **greyed out (disabled)** → that guest is ineligible → mark excursion as **Ineligible**
   - If all 5 checkboxes are enabled, check them all
3. **"Select Time" dropdown** appears
   - If timeslot options are **greyed out** → no availability → mark as **Not Available**
   - If a timeslot is selectable, click it
4. After selecting a time, check for a **red error message** about ineligibility
   - Red message present → mark as **Ineligible**
   - No red message → mark as **Available** with that time slot

**Availability states:**
| State | Condition |
|-------|-----------|
| `Available` | All guests checkable + time selectable + no red error |
| `Not Available` | All guests checkable but all time slots greyed out |
| `Ineligible` | One or more guest checkboxes greyed out, OR red error after time selection |

## Auth

- First run: browser opens, log in manually, session saved to `storage_state.json`
- Subsequent runs: session loaded automatically
- If session expires mid-run: script detects login screen and pauses for manual re-login
- Reset session: `uv run python scrape.py --reset`

## Navigation History / What We Learned

- `a:has-text('Port Adventures')` matched the **site footer link** (`/port-adventures/overview/`) which is always visible — causing wrong navigation. Fix: extract href directly from hidden dropdown anchors.
- `[class*='activity-card']` matched day-section headers, not individual excursion cards — clicking them navigated back to My Plans. Fix: use `activity-card` custom element tag.
- `page.content()` returns only the Angular shell HTML (head is ~150KB of scripts, body is cut off). Fix: use `document.body.innerHTML` via `page.evaluate()` for HTML dumps.
- Excursion cards do **NOT** navigate to a new URL — same URL, content updates in place. Earlier code incorrectly used `page.go_back()`. Fix: click "Select" button, interact with checkboxes/dropdown on the same page, then dismiss with close/Escape.

## Screenshots

Place reference screenshots here (e.g. from manual browsing) to document page structure:

- `portadv_listing_dayN.png` — Port Adventures listing page for a given day
- `excursion_detail.png` — individual excursion detail page
