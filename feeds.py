"""Outside calendars: fetch an .ics / webcal link while the box is online, turn it into a short
list of occurrences for the trip's window, keep the last good copy.

Pure parts (parse_ics) are tested with the files in tests/fixtures. fetch() is the only network
code; the app runs it in a thread and never lets a failure touch the saved copy.
"""
import datetime as dt
import hashlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import icalendar
import recurring_ical_events
from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

MAX_BYTES = 4 * 1024 * 1024     # a Google calendar with years of history is ~1-2 MB
TIMEOUT = 10                    # seconds for connecting and for each read
DEADLINE = 30                   # seconds for the whole download
MAX_EVENTS = 500                # occurrences kept per calendar
USER_AGENT = "AirplaneMode-TripKit/0.1 (+offline travel router)"


class FeedError(Exception):
    """A fetch or parse that failed. The message is shown to the admin."""


def normalise_url(url):
    """webcal:// → https://; only http(s) with a host. Raises FeedError."""
    url = str(url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    if url.lower().startswith("webcals://"):
        url = "https://" + url[10:]
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise FeedError("Use an https:// or webcal:// calendar link.")
    if any(ch.isspace() for ch in url) or len(url) > 2000:
        raise FeedError("That link doesn't look right.")
    return url


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        normalise_url(newurl)            # still http(s)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_Redirects)


def fetch(url):
    """The calendar's bytes. Raises FeedError with a message for the admin."""
    url = normalise_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "text/calendar, text/plain;q=0.8, */*;q=0.5"})
    end = time.monotonic() + DEADLINE
    try:
        with _opener.open(req, timeout=TIMEOUT) as r:
            chunks, size = [], 0
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise FeedError(f"The calendar is bigger than {MAX_BYTES // 1024 // 1024} MB.")
                if time.monotonic() > end:
                    raise FeedError("The download took too long.")
                chunks.append(chunk)
    except FeedError:
        raise
    except urllib.error.HTTPError as e:
        raise FeedError(f"The calendar's server answered {e.code}"
                        + (" (is the link still shared?)" if e.code in (401, 403, 404) else ".")) from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise FeedError(f"Couldn't reach it ({reason}). Is the box online?") from e
    data = b"".join(chunks)
    if b"BEGIN:VCALENDAR" not in data[:4096].upper():
        raise FeedError("That isn't a calendar (a hotel sign-in page, or a web page instead of the .ics link?).")
    return data


def _text(comp, key, limit):
    v = comp.get(key)
    if v is None:
        return ""
    s = str(v).replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch for ch in s if ch >= " " or ch == "\n").strip()
    return s[:limit]


def _tz_label(value, prop):
    tz = value.tzinfo
    key = getattr(tz, "key", None) or getattr(tz, "zone", None)
    if key:
        return str(key)
    tzid = prop.params.get("TZID") if prop is not None and hasattr(prop, "params") else None
    if tzid:   # Outlook writes Windows names ("W. Europe Standard Time"): the page needs IANA ones
        return WINDOWS_TO_OLSON.get(str(tzid), str(tzid))
    return "UTC" if value.utcoffset() == dt.timedelta(0) else value.strftime("UTC%z")


def _occurrence(comp):
    """One occurrence → the dict the page shows, or None to skip it."""
    if str(comp.get("STATUS", "")).upper() == "CANCELLED":
        return None
    start_prop = comp.get("DTSTART")
    if start_prop is None:
        return None
    start = start_prop.dt
    end_prop = comp.get("DTEND")
    end = end_prop.dt if end_prop is not None else None
    if end is None and comp.get("DURATION") is not None:
        end = start + comp["DURATION"].dt
    title = _text(comp, "SUMMARY", 120) or "(no title)"
    ev = {"title": title, "place": _text(comp, "LOCATION", 160), "notes": _text(comp, "DESCRIPTION", 400)}
    uid = str(comp.get("UID", "")) or title
    if isinstance(start, dt.datetime):
        if start.tzinfo is None:                       # "floating": the same clock time anywhere
            ev.update(all_day=False, floating=True, date=start.date().isoformat(),
                      time=start.strftime("%H:%M"), start=None, tz=None,
                      end_time=end.strftime("%H:%M") if isinstance(end, dt.datetime) else "")
        else:
            ev.update(all_day=False, floating=False, date=start.date().isoformat(), time=start.strftime("%H:%M"),
                      start=int(start.timestamp()), tz=_tz_label(start, start_prop),
                      end=int(end.timestamp()) if isinstance(end, dt.datetime) and end.tzinfo else None)
        key = start.isoformat()
    else:                                              # all day: DTEND is the day after the last
        last = (end - dt.timedelta(days=1)) if isinstance(end, dt.date) and not isinstance(end, dt.datetime) \
            and end > start else start
        ev.update(all_day=True, floating=False, date=start.isoformat(), end_date=last.isoformat(),
                  time="", start=None, tz=None)
        key = start.isoformat()
    ev["id"] = hashlib.sha1(f"{uid}|{key}".encode()).hexdigest()[:12]
    return ev


_DATE_RE = re.compile(rb"^(DTSTART|DTEND)[^:]*:(\d{8})", re.M)


def trim_calendar(data, start, end):
    """Drop one-off events that are clearly outside the window before the real parse.
    A calendar's secret address exports its whole history (years of events, megabytes), and
    parsing all of that would need several times the app's memory. Repeating events and anything
    whose dates can't be read are kept; two days either side covers time zones."""
    lo = (start - dt.timedelta(days=2)).strftime("%Y%m%d").encode()
    hi = (end + dt.timedelta(days=2)).strftime("%Y%m%d").encode()
    out, pos = [], 0
    while True:
        i = data.find(b"BEGIN:VEVENT", pos)
        if i < 0:
            out.append(data[pos:])
            break
        j = data.find(b"END:VEVENT", i)
        if j < 0:
            out.append(data[pos:])
            break
        j += len(b"END:VEVENT")
        block = data[i:j]
        keep = True
        if not re.search(rb"^(RRULE|RDATE|RECURRENCE-ID)", block, re.M):
            dates = dict(_DATE_RE.findall(block))
            s = dates.get(b"DTSTART")
            if s:
                e = dates.get(b"DTEND", s)
                keep = s <= hi and e >= lo
        out.append(data[pos:i])
        if keep:
            out.append(block)
        pos = j
    return b"".join(out)


def parse_ics(data, start, end, limit=MAX_EVENTS):
    """Occurrences between two dates (inclusive of `start`, exclusive of `end`), soonest first.
    Recurring events are expanded (RRULE, RDATE, EXDATE); cancelled ones dropped.
    Raises FeedError if it isn't a calendar."""
    try:
        cal = icalendar.Calendar.from_ical(trim_calendar(data, start, end))
    except Exception as e:
        raise FeedError(f"Couldn't read the calendar ({str(e)[:80]}).") from e
    if getattr(cal, "name", "") != "VCALENDAR":
        raise FeedError("That isn't a calendar.")
    try:
        comps = recurring_ical_events.of(cal, skip_bad_series=True).between(start, end)
    except Exception as e:
        raise FeedError(f"Couldn't expand the calendar's repeating events ({str(e)[:80]}).") from e
    out, seen = [], set()
    for comp in comps:
        try:
            ev = _occurrence(comp)
        except Exception:                              # one odd event shouldn't lose the calendar
            continue
        if ev and ev["id"] not in seen:
            seen.add(ev["id"])
            out.append(ev)
    out.sort(key=lambda e: (e["date"], e["time"] or "", e["title"]))
    return out[:limit], len(out) > limit
