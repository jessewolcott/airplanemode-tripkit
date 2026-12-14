"""Trip kit: the group's calendar, packing list and shared expenses, on the hotspot.

Page (relative to the app's root; the platform serves it at /trip/):
  /                the phone page (calendar, packing, money; trip settings for the admin)
  /calendar.ics    the trip's own events as a calendar file (subscribe or download)

API (changes need the header "X-Trip: 1"):
  GET    api/trip                              everything the page shows
  GET    api/health
  POST   api/people {name, avatar, me}         someone on the trip (me = that's me, on this phone)
  DELETE api/people/{id}
  POST   api/events {title, date, time, end_time, tz, place, notes, going}
  PUT    api/events/{id}  (same body)          poster or admin
  POST   api/events/{id}/going {going}         put yourself on (or off) an event
  DELETE api/events/{id}
  POST   api/packing {text, personal}          personal items only show to whoever added them
  POST   api/packing/{id}/done {done}
  DELETE api/packing/{id}
  POST   api/expenses {title, amount, currency, paid_by, split, date}
  DELETE api/expenses/{id}
  PUT    api/rates {base, rates}               manual exchange rates for "all in one currency"
  admin only:
  PUT    api/settings {name, start, end}       the trip's name and dates
  GET    api/admin/feeds                       outside calendars with their links
  POST   api/feeds {name, url, color}          add one (fetched at once if the box is online)
  DELETE api/feeds/{id}
  POST   api/feeds/refresh                     fetch them all now

"Your own" = the same who's who person, or the same browser (the page's random X-Trip-Owner
token), as in TV Board. The admin (signed in to the admin panel) can change anything. Outside
calendar links are secrets: only the admin sees them; everyone sees the events, read-only.
"""
import asyncio
import contextlib
import ctypes
import datetime as dt
import json
import logging
import os
import re
import secrets
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import anyio
import icalendar
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

import feeds
import money

log = logging.getLogger("trip")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

HERE = Path(__file__).parent
DATA = Path(os.getenv("DATA_DIR", "/data"))
TRIP = DATA / "trip.json"
FEEDS = DATA / "feeds.json"
ADMIN_URL = os.getenv("ADMIN_URL", "").rstrip("/")
FEED_EVERY = int(os.getenv("FEED_EVERY", "1800"))   # seconds between fetches; 0 = never on its own

MAX_PEOPLE, MAX_EVENTS, MAX_PACKING, MAX_PERSONAL, MAX_EXPENSES, MAX_FEEDS = 30, 300, 600, 100, 500, 5
POST_GAP = 1.0
PID_RE = re.compile(r"^[0-9a-f]{12}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
WHO_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TZ_RE = re.compile(r"^(UTC|[A-Za-z]+(/[A-Za-z0-9_+-]+){1,2})$")
CUR_RE = re.compile(r"^[A-Z]{3}$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
CACHE_S = 10


def clean(text, limit, multiline=False):
    text = "".join(ch for ch in str(text or "") if ch >= " " or (multiline and ch == "\n"))
    text = "\n".join(" ".join(line.split()) for line in text.strip().split("\n")) if multiline else " ".join(text.split())
    return re.sub(r"\n{3,}", "\n\n", text)[:limit]


def day(s, what="date"):
    try:
        d = dt.date.fromisoformat(str(s))
    except ValueError:
        d = None
    if d is None or len(str(s)) != 10 or not 2000 <= d.year <= 2100:
        raise HTTPException(400, f"Pick a {what}.")
    return d


def zone(name):
    name = str(name or "")
    if TZ_RE.match(name):
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    raise HTTPException(400, "Pick a time zone.")


# ---------------- the trip (one small JSON file) and the saved outside calendars ----------------
def _load(path, empty):
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
        raise ValueError("not an object")
    except FileNotFoundError:
        return empty
    except Exception as e:   # keep the damaged file for a human; start empty
        bad = path.with_name(f"{path.name}.bad-{int(time.time())}")
        log.warning("could not read %s (%s); kept it as %s", path, e, bad.name)
        with contextlib.suppress(OSError):
            path.replace(bad)
        return empty


def _save(path, data):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        log.warning("could not save %s: %s", path, e)


class Trip:
    LISTS = ("people", "events", "packing", "expenses", "feeds")

    def __init__(self):
        d = _load(TRIP, {})
        for k in self.LISTS:
            setattr(self, k, [x for x in d.get(k, []) if isinstance(x, dict) and PID_RE.match(str(x.get("id", "")))])
        s = d.get("settings") if isinstance(d.get("settings"), dict) else {}
        self.settings = {"name": str(s.get("name", ""))[:40], "start": s.get("start") or "", "end": s.get("end") or ""}
        r = d.get("rates") if isinstance(d.get("rates"), dict) else {}
        self.rates = {"base": r.get("base") or "", "rates": r.get("rates") or {}, "at": r.get("at"), "by": r.get("by")}
        c = _load(FEEDS, {})
        self.cache = {k: v for k, v in c.items() if isinstance(v, dict) and PID_RE.match(k)}
        self.version, self.last_post = 1, {}

    def save(self):
        self.version += 1
        _save(TRIP, {"settings": self.settings, "rates": self.rates, **{k: getattr(self, k) for k in self.LISTS}})

    def save_cache(self):
        self.version += 1
        self.cache = {k: v for k, v in self.cache.items() if any(f["id"] == k for f in self.feeds)}
        _save(FEEDS, self.cache)


trip = Trip()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


# ---------------- other services: who's who and the admin (both optional) ----------------
def _get_json(url, headers=None, timeout=3):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout) as r:
        return json.load(r)


def _ask_me(forwarded, who_cookie):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    if who_cookie:
        headers["Cookie"] = f"am_who={who_cookie}"
    try:
        d = _get_json(f"{ADMIN_URL}/api/me", headers)
        return d if d.get("known") else None
    except Exception:
        return None


def _ask_admin(token):
    try:
        req = urllib.request.Request(f"{ADMIN_URL}/api/admin/session", headers={"Cookie": f"am_admin={token}"})
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


ask_me, check_admin_token, fetch_feed = _ask_me, _ask_admin, feeds.fetch   # tests replace these
_cache = {}


async def cached(key, fn, *args, ttl=CACHE_S):
    hit = _cache.get(key)
    if hit and hit[1] > time.monotonic():
        return hit[0]
    value = await anyio.to_thread.run_sync(fn, *args)
    if len(_cache) > 512:
        _cache.clear()
    _cache[key] = (value, time.monotonic() + ttl)
    return value


async def whois(request: Request):
    if not ADMIN_URL:
        return None
    who = request.cookies.get("am_who", "")
    who = who if WHO_RE.match(who) else ""
    fwd = request.headers.get("x-forwarded-for", "")
    me = await cached(("me", fwd, who), ask_me, fwd, who)
    return {"id": me["id"], "name": str(me["name"])[:20], "avatar": str(me["avatar"])[:8]} if me else None


async def is_admin(request: Request):
    """The admin panel's session. Standalone (no ADMIN_URL: someone's laptop), everyone is."""
    if not ADMIN_URL:
        return True
    token = request.cookies.get("am_admin", "")
    if not TOKEN_RE.match(token):
        return False
    return await cached(("admin", token), check_admin_token, token, ttl=30)


class Caller:
    def __init__(self, who, tok, admin):
        self.who, self.tok, self.admin = who, tok, admin

    def owns(self, item, who_key="who", tok_key="tok"):
        return bool((self.who and item.get(who_key) == self.who["id"]) or (self.tok and item.get(tok_key) == self.tok))

    def can_change(self, item):
        return self.admin or self.owns(item)

    def name_tag(self):
        me = self.who or me_of(self)
        return {"name": me["name"], "avatar": me["avatar"]} if me else None

    @property
    def key(self):
        return self.who["id"] if self.who else self.tok


async def caller(request: Request, change=False):
    if change and request.headers.get("x-trip") != "1":
        raise HTTPException(403, "Missing request header.")
    tok = request.headers.get("x-trip-owner", "")
    c = Caller(await whois(request), tok if OWNER_RE.match(tok) else None, await is_admin(request))
    if change and not c.key:
        raise HTTPException(400, "Reload the page and try again.")
    return c


def new_item(c: Caller, **fields):
    """Stamp a new post; posts from one person need a moment between them."""
    if time.time() - trip.last_post.get(c.key, 0) < POST_GAP:
        raise HTTPException(429, "One moment between posts.")
    if len(trip.last_post) > 1000:
        trip.last_post.clear()
    trip.last_post[c.key] = time.time()
    me = c.who or me_of(c)                    # no who's who name: the trip's own "that's me"
    return {"id": secrets.token_hex(6), "by": {"name": me["name"], "avatar": me["avatar"]} if me else None,
            "who": c.who["id"] if c.who else None, "tok": c.tok, "created": int(time.time()), **fields}


def find(kind, iid):
    item = next((x for x in getattr(trip, kind) if x["id"] == iid), None) if PID_RE.match(iid) else None
    if not item:
        raise HTTPException(404, "It's already gone.")
    return item


def strip(item, c: Caller, *extra):
    hide = {"who", "tok", "by_who", "by_tok", *extra}
    return {k: v for k, v in item.items() if k not in hide} | {"mine": c.owns(item)}


# ---------------- people ----------------
def me_of(c: Caller):
    return next((p for p in trip.people if (c.who and p.get("who") == c.who["id"])
                 or (not p.get("who") and c.tok and p.get("tok") == c.tok)), None)


def person_out(p, c: Caller):
    return {"id": p["id"], "name": p["name"], "avatar": p["avatar"], "phone": bool(p.get("who") or p.get("tok")),
            "is_me": p is me_of(c),
            "removable": c.admin or c.owns(p, "by_who", "by_tok") or p is me_of(c)}


class Person(BaseModel):
    name: str = ""
    avatar: str = ""
    me: bool = False


@app.post("/api/people")
async def add_person(body: Person, request: Request):
    c = await caller(request, change=True)
    name = clean(body.name or (c.who["name"] if body.me and c.who else ""), 21)
    avatar = clean(body.avatar or (c.who["avatar"] if body.me and c.who else "") or "🙂", 9)
    if not name:
        raise HTTPException(400, "Who's this? Write a name.")
    if len(name) > 20 or len(avatar) > 8:
        raise HTTPException(400, "Keep the name to 20 characters.")
    if any(p["name"].casefold() == name.casefold() for p in trip.people):
        raise HTTPException(409, f"{name} is already on the trip.")
    if body.me and me_of(c):
        raise HTTPException(409, "You're already on the trip.")
    if len(trip.people) >= MAX_PEOPLE:
        raise HTTPException(409, f"The trip is full ({MAX_PEOPLE} people).")
    p = new_item(c, name=name, avatar=avatar)
    p["by_who"], p["by_tok"] = p.pop("who"), p.pop("tok")
    p["who"] = c.who["id"] if body.me and c.who else None
    p["tok"] = c.tok if body.me and not c.who else None
    trip.people.append(p)
    trip.save()
    return person_out(p, c)


@app.delete("/api/people/{pid}")
async def remove_person(pid: str, request: Request):
    c = await caller(request, change=True)
    p = find("people", pid)
    if not person_out(p, c)["removable"]:
        raise HTTPException(403, "Only whoever added them (or the admin) can take them off.")
    if any(e["paid_by"] == pid or pid in e["split"] for e in trip.expenses):
        raise HTTPException(409, f"{p['name']} is in the expenses: remove those first.")
    trip.people = [x for x in trip.people if x["id"] != pid]
    for e in trip.events:
        e["going"] = [g for g in e.get("going", []) if g != pid]
    trip.save()
    return {"ok": True}


def people_ids(ids, what):
    known = {p["id"] for p in trip.people}
    out = []
    for i in ids or []:
        if i not in known:
            raise HTTPException(400, f"Pick {what} from the people on the trip.")
        if i not in out:
            out.append(i)
    return out


# ---------------- events ----------------
class Event(BaseModel):
    title: str
    date: str
    time: str = ""
    end_time: str = ""
    tz: str = "UTC"
    place: str = ""
    notes: str = ""
    going: list[str] = []


def event_fields(body: Event):
    title = clean(body.title, 81)
    if not title:
        raise HTTPException(400, "What's happening?")
    if len(title) > 80:
        raise HTTPException(400, "Keep the title to 80 characters.")
    d = day(body.date)
    tz = zone(body.tz)
    f = {"title": title, "date": d.isoformat(), "time": "", "end_time": "", "tz": tz.key,
         "place": clean(body.place, 120), "notes": clean(body.notes, 500, multiline=True),
         "going": people_ids(body.going, "who's going")}
    if body.time:
        if not TIME_RE.match(body.time):
            raise HTTPException(400, "Pick a time (or leave it empty for all day).")
        f["time"] = body.time
        if body.end_time:
            if not TIME_RE.match(body.end_time):
                raise HTTPException(400, "Pick an end time, or leave it empty.")
            f["end_time"] = body.end_time
    elif body.end_time:
        raise HTTPException(400, "An end time needs a start time.")
    return f


def event_times(e):
    """(start, end) as Unix seconds for a timed event (end None if not given); (None, None) all day."""
    if not e["time"]:
        return None, None
    tz = ZoneInfo(e["tz"])
    d = dt.date.fromisoformat(e["date"])
    start = dt.datetime.combine(d, dt.time.fromisoformat(e["time"]), tz)
    end = None
    if e.get("end_time"):
        end = dt.datetime.combine(d, dt.time.fromisoformat(e["end_time"]), tz)
        if end <= start:                      # "22:00–01:00": over midnight
            end = dt.datetime.combine(d + dt.timedelta(days=1), dt.time.fromisoformat(e["end_time"]), tz)
    return int(start.timestamp()), int(end.timestamp()) if end else None


def event_out(e, c: Caller, names):
    start, end = event_times(e)
    return strip(e, c) | {"all_day": not e["time"], "start": start, "end": end, "source": None,
                          "going": [names[g] for g in e.get("going", []) if g in names]}


@app.post("/api/events")
async def add_event(body: Event, request: Request):
    c = await caller(request, change=True)
    f = event_fields(body)
    if len(trip.events) >= MAX_EVENTS:
        raise HTTPException(409, f"The calendar is full ({MAX_EVENTS} events). Remove old ones first.")
    e = new_item(c, **f)
    trip.events.append(e)
    trip.save()
    return event_out(e, c, names())


@app.put("/api/events/{eid}")
async def edit_event(eid: str, body: Event, request: Request):
    c = await caller(request, change=True)
    e = find("events", eid)
    if not c.can_change(e):
        raise HTTPException(403, "Only whoever added it (or the admin) can change it.")
    e.update(event_fields(body), updated=int(time.time()))
    trip.save()
    return event_out(e, c, names())


class Going(BaseModel):
    going: bool


@app.post("/api/events/{eid}/going")
async def set_going(eid: str, body: Going, request: Request):
    c = await caller(request, change=True)
    e = find("events", eid)
    me = me_of(c)
    if not me:
        raise HTTPException(409, "Add yourself to the trip first.")
    going = [g for g in e.get("going", []) if g != me["id"]] + ([me["id"]] if body.going else [])
    e["going"] = going
    trip.save()
    return event_out(e, c, names())


@app.delete("/api/events/{eid}")
async def remove_event(eid: str, request: Request):
    c = await caller(request, change=True)
    e = find("events", eid)
    if not c.can_change(e):
        raise HTTPException(403, "Only whoever added it (or the admin) can remove it.")
    trip.events = [x for x in trip.events if x["id"] != eid]
    trip.save()
    return {"ok": True}


# ---------------- packing ----------------
class Packing(BaseModel):
    text: str
    personal: bool = False


class Done(BaseModel):
    done: bool


def visible(item, c: Caller):
    return not item.get("personal") or c.owns(item)


@app.post("/api/packing")
async def add_packing(body: Packing, request: Request):
    c = await caller(request, change=True)
    text = clean(body.text, 81)
    if not text:
        raise HTTPException(400, "What should be packed?")
    if len(text) > 80:
        raise HTTPException(400, "Keep it to 80 characters.")
    mine = [x for x in trip.packing if x.get("personal") and c.owns(x)]
    if len(trip.packing) >= MAX_PACKING or (body.personal and len(mine) >= MAX_PERSONAL):
        raise HTTPException(409, "The list is full. Remove packed things first.")
    item = new_item(c, text=text, personal=body.personal, done=False, done_by=None)
    trip.packing.append(item)
    trip.save()
    return strip(item, c)


@app.post("/api/packing/{iid}/done")
async def tick(iid: str, body: Done, request: Request):
    c = await caller(request, change=True)
    item = find("packing", iid)
    if not visible(item, c):
        raise HTTPException(404, "It's already gone.")
    item["done"] = body.done
    me = c.who or me_of(c)
    item["done_by"] = {"name": me["name"], "avatar": me["avatar"]} if body.done and me else None
    trip.save()
    return strip(item, c)


@app.delete("/api/packing/{iid}")
async def remove_packing(iid: str, request: Request):
    c = await caller(request, change=True)
    item = find("packing", iid)
    if not visible(item, c):
        raise HTTPException(404, "It's already gone.")
    if not c.can_change(item):
        raise HTTPException(403, "Only whoever added it (or the admin) can remove it.")
    trip.packing = [x for x in trip.packing if x["id"] != iid]
    trip.save()
    return {"ok": True}


# ---------------- money ----------------
class Expense(BaseModel):
    title: str
    amount: str
    currency: str
    paid_by: str
    split: list[str]
    date: str = ""


@app.post("/api/expenses")
async def add_expense(body: Expense, request: Request):
    c = await caller(request, change=True)
    title = clean(body.title, 61)
    if not title:
        raise HTTPException(400, "What was it for?")
    if len(title) > 60:
        raise HTTPException(400, "Keep it to 60 characters.")
    cur = body.currency.strip().upper()
    if not CUR_RE.match(cur):
        raise HTTPException(400, "Pick a currency (three letters, like EUR).")
    try:
        minor = money.to_minor(body.amount, cur)
    except ValueError as e:
        raise HTTPException(400, str(e))
    paid = people_ids([body.paid_by], "who paid")
    split = people_ids(body.split, "who it's split between")
    if not paid:
        raise HTTPException(400, "Who paid?")
    if not split:
        raise HTTPException(400, "Split it between at least one person.")
    date = day(body.date).isoformat() if body.date else ""
    if len(trip.expenses) >= MAX_EXPENSES:
        raise HTTPException(409, f"That's {MAX_EXPENSES} expenses: settle up and remove old ones first.")
    e = new_item(c, title=title, amount=money.fmt(minor, cur), currency=cur, paid_by=paid[0], split=split, date=date)
    trip.expenses.append(e)
    trip.save()
    return strip(e, c)


@app.delete("/api/expenses/{xid}")
async def remove_expense(xid: str, request: Request):
    c = await caller(request, change=True)
    e = find("expenses", xid)
    if not c.can_change(e):
        raise HTTPException(403, "Only whoever added it (or the admin) can remove it.")
    trip.expenses = [x for x in trip.expenses if x["id"] != xid]
    trip.save()
    return {"ok": True}


class Rates(BaseModel):
    base: str = ""
    rates: dict[str, str] = {}


@app.put("/api/rates")
async def set_rates(body: Rates, request: Request):
    c = await caller(request, change=True)
    base = body.base.strip().upper()
    if base and not CUR_RE.match(base):
        raise HTTPException(400, "Pick the currency to settle in (three letters).")
    rates = {}
    for cur, r in list(body.rates.items())[:20]:
        cur = cur.strip().upper()
        if not CUR_RE.match(cur) or cur == base or not str(r).strip():
            continue
        try:
            v = money.Decimal(str(r).strip().replace(",", "."))
        except money.InvalidOperation:
            raise HTTPException(400, f"The rate for {cur} isn't a number.")
        if not v.is_finite() or not 0 < v < 1_000_000:
            raise HTTPException(400, f"The rate for {cur} isn't right.")
        rates[cur] = str(v.normalize()) if v == v.normalize() else str(v)
    trip.rates = {"base": base, "rates": rates if base else {}, "at": int(time.time()),
                  "by": c.name_tag()}
    trip.save()
    return trip.rates


# ---------------- settings and outside calendars (admin) ----------------
class Settings(BaseModel):
    name: str = ""
    start: str = ""
    end: str = ""


async def need_admin(request: Request):
    c = await caller(request, change=True)
    if not c.admin:
        raise HTTPException(403, "Only the admin can do that. Sign in to the admin panel first.")
    return c


@app.put("/api/settings")
async def set_settings(body: Settings, request: Request):
    await need_admin(request)
    start = day(body.start, "first day") if body.start else None
    end = day(body.end, "last day") if body.end else None
    if start and end and not 0 <= (end - start).days <= 366:
        raise HTTPException(400, "The last day must be after the first, within a year.")
    trip.settings = {"name": clean(body.name, 40), "start": start.isoformat() if start else "",
                     "end": end.isoformat() if end else ""}
    trip.save()
    refresh_soon()
    return trip.settings


def window():
    """The dates outside calendars are expanded for: the trip (a little either side), or from a
    week ago to six months ahead."""
    today = dt.date.today()
    s, e = trip.settings["start"], trip.settings["end"]
    start = dt.date.fromisoformat(s) - dt.timedelta(days=2) if s else today - dt.timedelta(days=7)
    end = dt.date.fromisoformat(e) + dt.timedelta(days=3) if e else max(start, today) + dt.timedelta(days=180)
    return start, max(end, start + dt.timedelta(days=1))


_refresh_lock = asyncio.Lock()


try:
    _trim = ctypes.CDLL("libc.so.6").malloc_trim
except OSError:          # not glibc (tests on Windows/macOS)
    _trim = None


def _fetch_and_parse(url, start, end):
    """One at a time (the refresh lock): a 4 MB calendar briefly needs ~50 MB more."""
    try:
        return feeds.parse_ics(fetch_feed(url), start, end)
    finally:
        if _trim:
            _trim(0)     # give the parse's memory back, or the next one stacks on top


async def refresh_feed(f):
    """Fetch one calendar. A failure (offline, sign-in page, bad file) keeps the saved copy."""
    entry = dict(trip.cache.get(f["id"]) or {})
    entry["try_at"] = int(time.time())
    start, end = window()
    try:
        events, more = await anyio.to_thread.run_sync(_fetch_and_parse, f["url"], start, end)
    except feeds.FeedError as e:
        entry["error"] = str(e)
        log.info("calendar %s: %s", f["name"], e)
    except Exception as e:
        entry["error"] = f"Couldn't read it ({type(e).__name__})."
        log.warning("calendar %s failed: %r", f["name"], e)
    else:
        entry.update(ok_at=entry["try_at"], error=None, events=events, more=more,
                     window=[start.isoformat(), end.isoformat()])
        log.info("calendar %s: %d events", f["name"], len(events))
    if any(x["id"] == f["id"] for x in trip.feeds):     # not removed meanwhile
        trip.cache[f["id"]] = entry
        trip.save_cache()


async def refresh_all(only_due=False):
    async with _refresh_lock:
        for f in list(trip.feeds):
            last = (trip.cache.get(f["id"]) or {}).get("try_at") or 0
            if not only_due or time.time() - last >= FEED_EVERY:
                await refresh_feed(f)


_tasks = set()


def refresh_soon():
    if trip.feeds:
        t = asyncio.get_running_loop().create_task(refresh_all())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)


async def feed_loop():
    await asyncio.sleep(20)
    while True:
        try:
            await refresh_all(only_due=True)
        except Exception as e:      # never let the loop die
            log.warning("calendar refresh failed: %r", e)
        await asyncio.sleep(60)


@contextlib.asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(feed_loop()) if FEED_EVERY > 0 else None
    yield
    if task:
        task.cancel()


app.router.lifespan_context = lifespan


def feed_out(f, admin):
    cache = trip.cache.get(f["id"]) or {}
    out = {"id": f["id"], "name": f["name"], "color": f["color"], "saved": cache.get("ok_at"),
           "count": len(cache.get("events") or []), "more": bool(cache.get("more"))}
    if admin:
        out |= {"url": f["url"], "tried": cache.get("try_at"), "error": cache.get("error"),
                "window": cache.get("window")}
    return out


class Feed(BaseModel):
    name: str
    url: str
    color: str = "#7fb8e6"


@app.get("/api/admin/feeds")
async def admin_feeds(request: Request):
    c = await caller(request)
    if not c.admin:
        raise HTTPException(403, "Only the admin can see the calendar links.")
    return {"feeds": [feed_out(f, True) for f in trip.feeds], "every": FEED_EVERY,
            "window": [d.isoformat() for d in window()]}


@app.post("/api/feeds")
async def add_feed(body: Feed, request: Request):
    await need_admin(request)
    name = clean(body.name, 41)
    if not name or len(name) > 40:
        raise HTTPException(400, "Give the calendar a short name (up to 40 characters).")
    try:
        url = feeds.normalise_url(body.url)
    except feeds.FeedError as e:
        raise HTTPException(400, str(e))
    if any(f["url"] == url for f in trip.feeds):
        raise HTTPException(409, "That calendar is already here.")
    if len(trip.feeds) >= MAX_FEEDS:
        raise HTTPException(409, f"Up to {MAX_FEEDS} outside calendars.")
    f = {"id": secrets.token_hex(6), "name": name, "url": url,
         "color": body.color if COLOR_RE.match(body.color) else "#7fb8e6", "added": int(time.time())}
    trip.feeds.append(f)
    trip.save()
    async with _refresh_lock:
        await refresh_feed(f)
    return feed_out(f, True)


@app.delete("/api/feeds/{fid}")
async def remove_feed(fid: str, request: Request):
    await need_admin(request)
    find("feeds", fid)
    trip.feeds = [f for f in trip.feeds if f["id"] != fid]
    trip.save()
    trip.save_cache()
    return {"ok": True}


@app.post("/api/feeds/refresh")
async def refresh_now(request: Request):
    await need_admin(request)
    if _refresh_lock.locked():
        raise HTTPException(409, "Already fetching them.")
    await refresh_all()
    return {"feeds": [feed_out(f, True) for f in trip.feeds]}


# ---------------- reading ----------------
def names():
    return {p["id"]: {"id": p["id"], "name": p["name"], "avatar": p["avatar"]} for p in trip.people}


def sync_my_name(c: Caller):
    """A who's who rename shows up on the trip too."""
    me = me_of(c)
    if me and c.who and not me.get("who"):          # added on this phone before picking a name
        me["who"], me["tok"] = c.who["id"], None
        trip.save()
    if me and c.who and me.get("who") == c.who["id"] and (me["name"], me["avatar"]) != (c.who["name"], c.who["avatar"]):
        if not any(p is not me and p["name"].casefold() == c.who["name"].casefold() for p in trip.people):
            me["name"], me["avatar"] = c.who["name"], c.who["avatar"]
            trip.save()


@app.get("/api/trip")
async def get_trip(request: Request):
    c = await caller(request)
    sync_my_name(c)
    n = names()
    outside = []
    for f in trip.feeds:
        cache = trip.cache.get(f["id"]) or {}
        for e in cache.get("events") or []:
            outside.append(e | {"source": {"id": f["id"], "name": f["name"], "color": f["color"],
                                           "saved": cache.get("ok_at")}})
    me = me_of(c)
    return {
        "version": trip.version, "settings": trip.settings, "admin": c.admin, "me": c.who,
        "my_person": me["id"] if me else None,
        "people": [person_out(p, c) for p in trip.people],
        "events": [event_out(e, c, n) for e in sorted(trip.events, key=lambda e: (e["date"], e["time"]))],
        "outside": outside,
        "feeds": [feed_out(f, False) for f in trip.feeds],
        "packing": [strip(x, c) for x in trip.packing if visible(x, c)],
        "expenses": [strip(x, c) for x in sorted(trip.expenses, key=lambda x: (x.get("date") or "", x["created"]), reverse=True)],
        "money": money.summary(trip.expenses, trip.rates["base"], trip.rates["rates"]),
        "rates": trip.rates,
    }


@app.get("/api/health")
async def health():
    return {"ok": True, "feeds": len(trip.feeds),
            "feeds_saved": sum(1 for f in trip.feeds if (trip.cache.get(f["id"]) or {}).get("ok_at"))}


@app.get("/calendar.ics")
async def calendar_ics():
    """The trip's own events (not the outside calendars: those belong to whoever shared them)."""
    cal = icalendar.Calendar()
    cal.add("prodid", "-//AirplaneMode//Trip kit//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", trip.settings["name"] or "Trip")
    n = names()
    for e in sorted(trip.events, key=lambda e: (e["date"], e["time"])):
        ev = icalendar.Event()
        ev.add("uid", f"{e['id']}@airplanemode-trip")
        ev.add("dtstamp", dt.datetime.fromtimestamp(e.get("updated") or e["created"], dt.timezone.utc))
        ev.add("summary", e["title"])
        d = dt.date.fromisoformat(e["date"])
        if e["time"]:
            tz = ZoneInfo(e["tz"])
            start, end = event_times(e)
            ev.add("dtstart", dt.datetime.fromtimestamp(start, tz))
            ev.add("dtend", dt.datetime.fromtimestamp(end, tz) if end else dt.datetime.fromtimestamp(start + 3600, tz))
        else:
            ev.add("dtstart", d)
            ev.add("dtend", d + dt.timedelta(days=1))
        if e.get("place"):
            ev.add("location", e["place"])
        going = [n[g]["name"] for g in e.get("going", []) if g in n]
        desc = "\n\n".join(x for x in (e.get("notes"), "Going: " + ", ".join(going) if going else "") if x)
        if desc:
            ev.add("description", desc)
        cal.add_component(ev)
    with contextlib.suppress(Exception):
        cal.add_missing_timezones()
    return Response(cal.to_ical(), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="trip.ics"', "Cache-Control": "no-cache"})


@app.exception_handler(HTTPException)
async def http_error(_req, exc):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.get("/")
async def index():
    return FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})
