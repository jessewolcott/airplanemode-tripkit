# Trip kit: how it's built

For LLMs and engineers changing this app. The code wins when this disagrees; fix the notes.
Kept out of the image by `.dockerignore`.

## Files

| File | What |
|---|---|
| `app.py` | FastAPI: the store (`Trip`), who's who/admin calls, the API, the feed loop, `calendar.ics`, the page |
| `feeds.py` | Outside calendars: `normalise_url`, `fetch` (the only network code), `trim_calendar`, `parse_ics` |
| `money.py` | Pure settle-up maths: `to_minor`, `split`, `balances`, `settle`, `convert`, `summary` |
| `static/index.html` | The page: tabs Calendar / Packing / Money / Trip settings (admin) |
| `tests/test_trip.py` | API + maths + parser tests; `tests/fixtures/*.ics` (Google, Outlook, floating) and `portal.html` |

## Data (`DATA_DIR`, default `/data`)

- `trip.json` = `{settings, rates, people, events, packing, expenses, feeds}`, written atomically
  (`.tmp` then replace) on every change. A damaged file is renamed `trip.json.bad-<time>`.
- `feeds.json` = `{feed id: {try_at, ok_at, error, events, more, window}}`: the last good copy of
  each outside calendar. Machine-made; dropped entries for removed feeds on save.
- Every item has `id` (12 hex), `by` (`{name, avatar}` of the poster's who's who name, else their
  trip person, else null), `who`/`tok` (owner keys, never sent out), `created`.
  - people: `name` (≤ 20, unique, case-blind), `avatar` (≤ 8), `who`/`tok` = whose phone this
    person is (null for someone without one), `by_who`/`by_tok` = who added them. ≤ 30.
  - events: `title` ≤ 80, `date` (YYYY-MM-DD), `time`/`end_time` (HH:MM or "": all day; an end
    before the start means over midnight), `tz` (IANA, checked with `zoneinfo`), `place` ≤ 120,
    `notes` ≤ 500, `going` (people ids). ≤ 300. Start/end epochs are computed on the way out.
  - packing: `text` ≤ 80, `personal` (only its owner sees it), `done`, `done_by`. ≤ 600, ≤ 100
    personal each.
  - expenses: `title` ≤ 60, `amount` (string, exact to the currency's minor unit), `currency`
    (3 letters), `paid_by`, `split` (people ids, equal shares), `date`. ≤ 500.
  - rates: `{base, rates: {CUR: "1 CUR in base"}, at, by}`; anyone may set them.
  - settings: `{name ≤ 40, start, end}` (admin; ≤ 366 days).
  - feeds: `{id, name ≤ 40, url, color, added}`; ≤ 5; admin only.

## Who may do what

`caller()` builds a `Caller` (who's who person, browser token, admin). Changes need `X-Trip: 1`
and a key (who or token), and one accepted post a second per key. Own = same who **or** same
token (`Caller.owns`). Events, packing and expenses: anyone adds; owner or admin edits/removes.
Shared packing: anyone ticks. People: whoever added them, the person themself, or the admin;
not while an expense mentions them (409). `me_of()` finds the caller's trip person (by who, or
by token if not linked to a who); `sync_my_name()` links a token person to the who's who id once
the phone has a name, and copies who's who renames.

## Outside calendars

- `normalise_url`: `webcal(s)://` → `https://`; only http(s) with a host. Redirects re-checked.
- `fetch`: 10 s timeouts, 30 s overall, 4 MB cap, must contain `BEGIN:VCALENDAR` in the first
  4 KB (a captive portal's page doesn't). Errors become `FeedError` with a message for the admin.
- `trim_calendar`: before parsing, drops VEVENT blocks with no RRULE/RDATE/RECURRENCE-ID whose
  DTSTART..DTEND dates are outside the window ±2 days (text scan, no parse). Keeps memory low
  on secret addresses that export years of history.
- `parse_ics`: icalendar + recurring-ical-events (`skip_bad_series`) between the window's dates;
  drops `STATUS:CANCELLED`; one bad event is skipped, not fatal. Occurrence: `title`, `place`,
  `notes` (≤ 400), and either `all_day` + `date`/`end_date` (DTEND is exclusive), `floating`
  (naive time: `date`/`time`/`end_time`, shown as is), or `start`/`end` epochs + `tz` (IANA;
  Outlook's Windows names mapped with icalendar's `WINDOWS_TO_OLSON`). Google's UTC events come
  back in the calendar's `X-WR-TIMEZONE`. `id` = hash of UID + start. ≤ 500, `more` if cut.
- `window()`: the trip's dates −2/+3 days, else a week ago to 180 days on.
- The loop (`lifespan` → `feed_loop`): first run 20 s after start, then every minute it fetches
  feeds whose `try_at` is older than `FEED_EVERY`. Also on add, *Fetch all now*, and a settings
  change. One at a time (`_refresh_lock`); in a worker thread; `malloc_trim(0)` after each.
  `MALLOC_ARENA_MAX=2` in the image. Measured on amd64 with three feeds, one a 3.9 MB calendar
  of 10k events: RssAnon ~65 MB steady, VmHWM ~88 MB.
- Tests replace `fetch_feed`; `test_fetch_refuses_a_sign_in_page` runs the real `fetch` against
  a local server that answers with `portal.html`.

## Money

Amounts → minor units (`to_minor`: comma or point, > 0, < 1e9, no more decimals than the
currency has). `split`: equal shares, the first people in the list take the odd cents.
`balances` per currency (+ is owed). `settle`: biggest debtor pays biggest creditor until clear
(≤ n−1 payments; not always the fewest possible, always correct). `summary` adds "all in base"
when there's a base and a rate for every other currency used: each expense is converted
(half-up to the base's minor unit), then split, so the combined balances also add to zero.

## API

`GET api/trip` → `version, settings, admin, me (who's who), my_person, people [{id, name,
avatar, phone, is_me, removable}], events (own, with all_day/start/end/going/mine), outside
(feed occurrences + source {id, name, color, saved}), feeds (public), packing (visible to the
caller), expenses (newest first), money (summary), rates`. Others: see the docstring at the top
of `app.py`. `GET calendar.ics`: own events with VTIMEZONEs (`add_missing_timezones`), all-day as
DATE, "Going: …" in the description; outside calendars are not re-published.

## The page

Polls `api/trip` every 10 s while visible and no dialog is open; re-renders when `version`,
`admin` or `me` change. "Times in" (default the phone's zone, kept in `localStorage`) decides
each timed event's day and clock; the event's own zone's time shows beside it when different.
Day view: a strip of the trip's days (or the next 7) plus any day with something on it; starts
on today during the trip, else the next day ahead. List view hides past days behind a button.
Forms that are focused aren't overwritten by a poll (rates, settings). The add/edit event and
add-person forms are `<dialog>`s.
