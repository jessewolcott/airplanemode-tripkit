# Trip kit (airplanemode-tripkit): notes for Claude

An AirplaneMode app at `/trip/`: the group's calendar (plus outside .ics calendars saved for
offline), packing list and shared expenses. The platform repo is `../airplanemode` (read its
`CLAUDE.md` and `docs/app-contract.md`). How it's built: `llm/README.md`.

## Commands

```powershell
.venv\Scripts\python tests\test_trip.py    # tests (CI runs them); venv: pip install -r requirements.txt httpx
docker compose up -d --build               # standalone: http://localhost:8777 (everyone is the admin)
```

## Rules the code depends on

- Page: **relative URLs** only (`api/trip`, `calendar.ics`); the home button; a test checks both.
- Changes need `X-Trip: 1`. "Your own" = same who's who person (`who`) **or** same browser
  (`tok` = the page's random `X-Trip-Owner`, `localStorage` `trip.owner`), as in TV Board.
  `who`/`tok`/`by_who`/`by_tok` never leave the server (`strip()`); the page gets `mine`.
- The admin (am_admin → `ADMIN_URL/api/admin/session`) changes anything, sets the trip's
  name/dates and the outside calendars. **Standalone (no `ADMIN_URL`) everyone is the admin.**
- **Outside calendar links are secrets**: only `GET api/admin/feeds` returns them. `api/trip`
  carries the events, the calendar's name/colour and when it was saved, never the URL.
- A failed fetch (offline, a hotel sign-in page, not a calendar, too big) **never touches the
  saved copy**; it only records `error`/`try_at`. `feeds.fetch` checks for `BEGIN:VCALENDAR`.
- Memory: parse one calendar at a time (`_refresh_lock`), `trim_calendar()` first (drops
  one-off events outside the window: secret addresses export years of history), `malloc_trim`
  after. Re-measure `RssAnon`/`VmHWM` (`/proc/1/status`) after touching parsing.
- Money is worked out in whole minor units (`money.py`); amounts are stored as strings. Zero-
  decimal currencies (JPY, KRW, VND…) are in `ZERO_DECIMALS`. No live exchange rates, ever.
- People can be removed only when no expense mentions them.
- Mark anything not checked on real hardware or real phones as untested.

## Not verified yet

- Real phones (checked in headless Chromium at 400×860 and 1280×860), the R6S (arm64 memory).
- Fetching through the box's uplink: checked from Docker Desktop against a real public Google
  calendar and a local file server, not through a hotel network or the home VPN.
- Subscribing to `calendar.ics` from iOS/Android calendar apps.

## Releasing

Push a `vX.Y.Z` tag. CI tests, then publishes `ghcr.io/jessewolcott/airplanemode-tripkit:X.Y.Z`
(arm64 + amd64). **Ask Jesse before pushing a release tag.** Released: 0.1.0. Then pin it in the platform's
`compose.yaml`. Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
