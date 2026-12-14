# Trip kit

An [AirplaneMode](https://github.com/jessewolcott/airplanemode) app: the group's calendar,
packing list and shared expenses, for everyone on the travel router's hotspot. No accounts, no
internet needed (except to fetch outside calendars), no model.

![The calendar on a phone](docs/screenshots/phone-day.png)

- **Calendar**: plans with a day, time, time zone, place, notes and who's going. Day view and
  list. Anyone adds; whoever added it (or the admin) changes or removes it. Times show in the
  phone's time zone, or any other, with the event's own time beside it when they differ.
- **Outside calendars**: the admin pastes a calendar's `.ics` / `webcal://` link (Google's
  secret address, an iCloud public calendar, Outlook's published ICS). The box fetches it while
  it's online, every half hour, and keeps the last good copy for when it isn't, so the family
  calendar is there on the plane. Everyone sees those events, read-only, marked with the
  calendar's name and when it was saved; only the admin sees the link.
- **Subscribe**: `calendar.ics` is the trip's own events, for a phone's calendar app.
- **Packing**: a list for everyone (anyone ticks things off) and a private one per person.
- **Money**: who paid what, split between whom, in any currency. *Settle up* lists the payments
  that square everyone, per currency, or all in one currency at rates you type in.

| | |
|---|---|
| ![Money](docs/screenshots/phone-money.png) | ![Packing](docs/screenshots/phone-packing.png) |

## Run it

```sh
docker compose up -d --build        # standalone: http://localhost:8777 (everyone is the admin)
python tests/test_trip.py           # tests (pip install -r requirements.txt httpx)
```

On the box it runs from the platform repo at `/trip/`, with `ADMIN_URL=http://admin:8000` for
who's who names and the admin.

| Setting | Default | |
|---|---|---|
| `ADMIN_URL` | empty | The platform's admin service. Empty = standalone: no names, everyone is the admin. |
| `FEED_EVERY` | `1800` | Seconds between outside-calendar fetches; `0` = only when the admin asks. |
| `DATA_DIR` | `/data` | `trip.json` (everything) and `feeds.json` (saved outside calendars). |

Memory: ~40 MB; parsing an outside calendar at the 4 MB cap peaks around 90 MB (limit 128 MB).

## Release

Push a tag like `v0.1.0`. GitHub Actions runs the tests and publishes
`ghcr.io/jessewolcott/airplanemode-tripkit:0.1.0` for arm64 and amd64. Make the package public,
then pin the tag in the platform repo's `compose.yaml`.
