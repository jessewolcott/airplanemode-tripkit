"""Trip kit tests: API, outside calendars (fixture files), settle-up maths, permissions.
Run: python tests/test_trip.py"""
import datetime as dt
import os
import re
import sys
import tempfile
import time
from pathlib import Path

os.environ.update(DATA_DIR=tempfile.mkdtemp(prefix="trip-test-"), ADMIN_URL="http://admin.test", FEED_EVERY="0")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIX = ROOT / "tests" / "fixtures"

from fastapi.testclient import TestClient  # noqa: E402

import app as tk  # noqa: E402
import logging  # noqa: E402
logging.getLogger("httpx").setLevel(logging.WARNING)
import feeds  # noqa: E402
import money  # noqa: E402

A, B = "A" * 24, "B" * 24                 # two browsers' owner tokens
H = {"X-Trip": "1", "X-Trip-Owner": A}
HB = {"X-Trip": "1", "X-Trip-Owner": B}
ADMIN = "a" * 32
SAM = {"id": "1" * 16, "name": "Sam", "avatar": "🦊", "known": True}
people = {}                               # am_who cookie -> who's who answer
web = {}                                  # url -> bytes, or an exception to raise


def fake_fetch(url):
    v = web.get(feeds.normalise_url(url))
    if v is None:
        raise feeds.FeedError("Couldn't reach it (Temporary failure in name resolution). Is the box online?")
    if isinstance(v, Exception):
        raise v
    if b"BEGIN:VCALENDAR" not in v[:4096].upper():
        raise feeds.FeedError("That isn't a calendar.")
    return v


def ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.text)
    return r.json()


def reset():
    for k in tk.Trip.LISTS:
        setattr(tk.trip, k, [])
    tk.trip.cache, tk.trip.last_post = {}, {}
    tk.trip.settings = {"name": "", "start": "", "end": ""}
    tk.trip.rates = {"base": "", "rates": {}, "at": None, "by": None}
    tk._cache.clear()
    c.cookies.clear()
    web.clear()
    people.clear()


def admin(on=True):
    if on:
        c.cookies.set("am_admin", ADMIN)
    else:
        c.cookies.delete("am_admin")
    tk._cache.clear()


def post(path, body, headers=H, code=200):
    tk.trip.last_post.clear()
    return ok(c.post(path, json=body, headers=headers), code)


def person(name, me=False, headers=H):
    return post("/api/people", {"name": name, "me": me}, headers)


def get(headers=H):
    return ok(c.get("/api/trip", headers=headers))


# ---------------- pages ----------------
def test_page_uses_relative_urls_and_the_home_button():
    html = c.get("/").text
    assert '"api/trip' in html and '"/api/' not in html
    assert not re.search(r'(src|href)="(https?:|//|/[^/])', html), re.findall(r'(?:src|href)="[^"]*"', html)
    assert re.findall(r'<a class="am-home" href="([^"]*)" aria-label="AirplaneMode home"', html) == ["../"]
    assert ok(c.get("/api/health"))["ok"]


# ---------------- people ----------------
def test_people_me_and_without_a_phone():
    reset()
    assert c.post("/api/people", json={"name": "Kim"}).status_code == 403            # no header
    me = person("Kim", me=True)
    assert me["is_me"] and me["phone"] and me["removable"]
    assert c.post("/api/people", json={"name": "Kim 2", "me": True}, headers=H).status_code == 409   # already me
    tk.trip.last_post.clear()
    assert c.post("/api/people", json={"name": "kim"}, headers=HB).status_code == 409  # same name
    gran = person("Gran", headers=HB)                                                  # no phone
    assert not gran["phone"] and not gran["is_me"]
    d = get(HB)
    assert d["my_person"] is None and [p["name"] for p in d["people"]] == ["Kim", "Gran"]
    assert [p["removable"] for p in d["people"]] == [False, True]                     # B added Gran
    assert c.delete(f"/api/people/{me['id']}", headers=HB).status_code == 403
    assert get()["my_person"] == me["id"]
    # who's who: the name follows, and a person added before picking a name gets linked
    c.cookies.set("am_who", "w" * 30)
    people["w" * 30] = SAM
    tk._cache.clear()
    d = get()
    mine = next(p for p in d["people"] if p["id"] == me["id"])
    assert mine["name"] == "Sam" and mine["avatar"] == "🦊" and d["my_person"] == me["id"]
    assert get(HB)["my_person"] == me["id"]                                           # Sam's other browser


# ---------------- events ----------------
def test_events_validation_times_and_permissions():
    reset()
    kim = person("Kim", me=True)
    for bad in [{"title": "", "date": "2027-07-02"}, {"title": "x", "date": "2027-13-01"},
                {"title": "x", "date": "2027-07-02", "time": "25:00", "tz": "UTC"},
                {"title": "x", "date": "2027-07-02", "time": "10:00", "tz": "Mars/Base"},
                {"title": "x", "date": "2027-07-02", "end_time": "10:00"},
                {"title": "x", "date": "2027-07-02", "going": ["ffffffffffff"]}]:
        tk.trip.last_post.clear()
        assert c.post("/api/events", json=bad, headers=H).status_code == 400, bad
    e = post("/api/events", {"title": " Dinner  at Ramiro ", "date": "2027-07-02", "time": "19:30", "end_time": "21:30",
                             "tz": "Europe/Lisbon", "place": "Av. Almirante Reis", "going": [kim["id"]]})
    assert e["title"] == "Dinner at Ramiro" and e["mine"] and not e["all_day"]
    assert e["start"] == int(dt.datetime(2027, 7, 2, 18, 30, tzinfo=dt.timezone.utc).timestamp())  # WEST = UTC+1
    assert e["end"] - e["start"] == 7200 and e["going"][0]["name"] == "Kim"
    late = post("/api/events", {"title": "Fado", "date": "2027-07-02", "time": "23:00", "end_time": "01:00", "tz": "Europe/Lisbon"})
    assert late["end"] - late["start"] == 7200                                         # over midnight
    allday = post("/api/events", {"title": "Sintra", "date": "2027-07-03", "tz": "Europe/Lisbon"})
    assert allday["all_day"] and allday["start"] is None
    assert "who" not in e and "tok" not in e
    # B can't change or remove Kim's; can put themself on it once they're on the trip
    body = {"title": "Dinner", "date": "2027-07-02", "time": "20:00", "tz": "Europe/Lisbon"}
    assert c.put(f"/api/events/{e['id']}", json=body, headers=HB).status_code == 403
    assert c.delete(f"/api/events/{e['id']}", headers=HB).status_code == 403
    assert c.post(f"/api/events/{e['id']}/going", json={"going": True}, headers=HB).status_code == 409
    bo = person("Bo", me=True, headers=HB)
    g = post(f"/api/events/{e['id']}/going", {"going": True}, HB)
    assert [p["name"] for p in g["going"]] == ["Kim", "Bo"]
    g = post(f"/api/events/{e['id']}/going", {"going": False}, HB)
    assert [p["name"] for p in g["going"]] == ["Kim"]
    # the poster edits; the admin may too
    e2 = ok(c.put(f"/api/events/{e['id']}", json=body | {"going": [bo["id"]]}, headers=H))
    assert e2["time"] == "20:00" and [p["name"] for p in e2["going"]] == ["Bo"]
    admin()
    ok(c.put(f"/api/events/{e['id']}", json=body | {"title": "Dinner (moved)"}, headers=HB))
    ok(c.delete(f"/api/events/{late['id']}", headers=HB))
    admin(False)
    d = get()
    assert [x["title"] for x in d["events"]] == ["Dinner (moved)", "Sintra"]
    # removing a person takes them off events
    ok(c.delete(f"/api/people/{bo['id']}", headers=HB))
    assert get()["events"][0]["going"] == []


def test_calendar_export():
    reset()
    kim = person("Kim", me=True)
    post("/api/events", {"title": "Dinner", "date": "2027-07-02", "time": "19:30", "tz": "Europe/Lisbon",
                         "place": "Ramiro", "notes": "Booked for 6", "going": [kim["id"]]})
    post("/api/events", {"title": "Sintra", "date": "2027-07-03", "tz": "Europe/Lisbon"})
    tk.trip.settings["name"] = "Lisbon 2027"
    r = c.get("/calendar.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    ics = r.text
    assert "X-WR-CALNAME:Lisbon 2027" in ics and "BEGIN:VTIMEZONE" in ics and "TZID:Europe/Lisbon" in ics
    assert "DTSTART;TZID=Europe/Lisbon:20270702T193000" in ics and "DTSTART;VALUE=DATE:20270703" in ics
    assert "Going: Kim" in ics
    # it reads back with the same times
    evs, _ = feeds.parse_ics(r.content, dt.date(2027, 7, 1), dt.date(2027, 7, 5))
    assert [(e["title"], e["time"], e["tz"]) for e in evs] == [("Dinner", "19:30", "Europe/Lisbon"), ("Sintra", "", None)]


# ---------------- outside calendars ----------------
W = (dt.date(2027, 6, 1), dt.date(2027, 9, 1))


def test_parse_google_export():
    evs, more = feeds.parse_ics((FIX / "google.ics").read_bytes(), *W)
    titles = [e["title"] for e in evs]
    assert not more
    assert "Tram tour" not in titles and "Outside the window" not in titles                  # cancelled, too late
    assert titles.count("Breakfast") == 4                                                     # COUNT=5 minus EXDATE
    assert "2027-07-03" not in [e["date"] for e in evs if e["title"] == "Breakfast"]
    hotel = next(e for e in evs if e["title"] == "Hotel Avenida")
    assert hotel["all_day"] and (hotel["date"], hotel["end_date"]) == ("2027-07-01", "2027-07-03")
    dinner = next(e for e in evs if e["title"].startswith("Dinner"))
    assert (dinner["date"], dinner["time"], dinner["tz"]) == ("2027-07-02", "19:30", "Europe/Lisbon")
    assert dinner["start"] == int(dt.datetime(2027, 7, 2, 18, 30, tzinfo=dt.timezone.utc).timestamp())
    assert dinner["place"] == "Av. Almirante Reis 1, Lisboa" and "R-4471" in dinner["notes"]
    flight = next(e for e in evs if e["title"].startswith("Flight"))
    assert flight["start"] == int(dt.datetime(2027, 7, 4, 8, 15, tzinfo=dt.timezone.utc).timestamp())
    assert len({e["id"] for e in evs}) == len(evs)
    # the text pre-filter drops one-off events outside the window, keeps repeating ones
    raw = (FIX / "google.ics").read_bytes()
    t = feeds.trim_calendar(raw, *W)
    assert b"Outside the window" not in t and b"SUMMARY:Breakfast" in t and b"Hotel Avenida" in t
    assert b"BEGIN:VTIMEZONE" in t and t.rstrip().endswith(b"END:VCALENDAR")
    assert b"Breakfast" in feeds.trim_calendar(raw, dt.date(2030, 1, 1), dt.date(2030, 2, 1))   # RRULE: kept
    assert b"Dinner" not in feeds.trim_calendar(raw, dt.date(2030, 1, 1), dt.date(2030, 2, 1))


def test_parse_outlook_and_floating():
    evs, _ = feeds.parse_ics((FIX / "outlook.ics").read_bytes(), *W)
    assert [e["date"] for e in evs] == ["2027-07-10", "2027-07-11", "2027-07-12"]
    assert evs[0]["tz"] == "Europe/Berlin" and evs[0]["place"] == "Köln Rheinufer"          # Windows name mapped
    assert evs[0]["start"] == int(dt.datetime(2027, 7, 10, 8, 0, tzinfo=dt.timezone.utc).timestamp())
    evs, _ = feeds.parse_ics((FIX / "floating.ics").read_bytes(), *W)
    assert evs[0]["floating"] and (evs[0]["time"], evs[0]["end_time"]) == ("12:00", "13:30")
    try:
        feeds.parse_ics((FIX / "portal.html").read_bytes(), *W)
        raise AssertionError("a sign-in page parsed as a calendar")
    except feeds.FeedError:
        pass
    assert feeds.normalise_url("webcal://p01-caldav.icloud.com/x.ics") == "https://p01-caldav.icloud.com/x.ics"
    for bad in ["ftp://x/y.ics", "file:///etc/passwd", "javascript:alert(1)", "https://", "not a url"]:
        try:
            feeds.normalise_url(bad)
            raise AssertionError(bad)
        except feeds.FeedError:
            pass


def test_fetch_refuses_a_sign_in_page():
    """The real fetch() checks what came back: a hotel's sign-in page isn't saved as a calendar."""
    import http.server
    import threading
    page = (FIX / "portal.html").read_bytes()

    class Portal(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Portal)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        feeds.fetch(f"http://127.0.0.1:{srv.server_port}/cal.ics")
        raise AssertionError("fetched a sign-in page")
    except feeds.FeedError as e:
        assert "isn't a calendar" in str(e)
    finally:
        srv.shutdown()


URL = "https://calendar.google.com/calendar/ical/abc%40group.calendar.google.com/private-secret123/basic.ics"


def test_outside_calendar_admin_only_offline_and_last_good_copy():
    reset()
    tk.trip.settings = {"name": "Lisbon", "start": "2027-07-01", "end": "2027-07-14"}
    body = {"name": "Family", "url": URL.replace("https://", "webcal://"), "color": "#ff8800"}
    assert c.post("/api/feeds", json=body, headers=H).status_code == 403                  # not the admin
    assert c.get("/api/admin/feeds", headers=H).status_code == 403
    admin()
    # added while offline: kept, with the error, nothing shown yet
    f = post("/api/feeds", body)
    assert f["url"] == URL and f["saved"] is None and "online" in f["error"]
    assert c.post("/api/feeds", json=body, headers=H).status_code == 409                  # already there
    # online: fetched, merged into the calendar for everyone, read-only, without the link
    web[URL] = (FIX / "google.ics").read_bytes()
    r = ok(c.post("/api/feeds/refresh", headers=H))["feeds"][0]
    assert r["error"] is None and r["count"] == 7 and r["window"] == ["2027-06-29", "2027-07-17"]
    admin(False)
    d = get(HB)
    assert URL not in str(d) and "secret123" not in str(d)
    assert d["feeds"] == [{"id": f["id"], "name": "Family", "color": "#ff8800", "saved": r["tried"], "count": 7, "more": False}]
    assert {e["source"]["name"] for e in d["outside"]} == {"Family"} and len(d["outside"]) == 7
    assert all("mine" not in e for e in d["outside"])
    saved = d["feeds"][0]["saved"]
    # offline again, then a hotel sign-in page: the saved copy stays
    admin()
    web.clear()
    r = ok(c.post("/api/feeds/refresh", headers=H))["feeds"][0]
    assert r["count"] == 7 and r["error"] and r["tried"] >= saved
    web[URL] = (FIX / "portal.html").read_bytes()
    r = ok(c.post("/api/feeds/refresh", headers=H))["feeds"][0]
    assert r["count"] == 7 and "isn't a calendar" in r["error"]
    # it survives a restart (feeds.json), and removing the calendar removes its events
    again = tk.Trip()
    assert len(again.cache[f["id"]]["events"]) == 7 and again.feeds[0]["url"] == URL
    ok(c.delete(f"/api/feeds/{f['id']}", headers=H))
    assert get()["outside"] == [] and tk.trip.cache == {}


# ---------------- packing ----------------
def test_packing_shared_and_personal():
    reset()
    shared = post("/api/packing", {"text": "Sun cream"})
    mine = post("/api/packing", {"text": "Passport", "personal": True})
    d = get(HB)
    assert [x["text"] for x in d["packing"]] == ["Sun cream"]                             # B can't see A's personal
    assert c.post(f"/api/packing/{mine['id']}/done", json={"done": True}, headers=HB).status_code == 404
    t = post(f"/api/packing/{shared['id']}/done", {"done": True}, HB)                       # anyone ticks shared
    assert t["done"]
    assert c.delete(f"/api/packing/{shared['id']}", headers=HB).status_code == 403
    assert post(f"/api/packing/{mine['id']}/done", {"done": True})["done"]
    ok(c.delete(f"/api/packing/{mine['id']}", headers=H))
    assert [x["text"] for x in get()["packing"]] == ["Sun cream"]


# ---------------- money ----------------
def test_settle_up_maths():
    assert money.split(1000, ["a", "b", "c"]) == {"a": 334, "b": 333, "c": 333}
    assert money.to_minor("12.5", "EUR") == 1250 and money.to_minor("1200", "JPY") == 1200
    for bad, cur in [("12.345", "EUR"), ("10.5", "JPY"), ("0", "EUR"), ("-3", "EUR"), ("abc", "EUR"), ("NaN", "EUR")]:
        try:
            money.to_minor(bad, cur)
            raise AssertionError((bad, cur))
        except ValueError:
            pass
    ex = [{"amount": "90.00", "currency": "EUR", "paid_by": "a", "split": ["a", "b", "c"]},
          {"amount": "30.00", "currency": "EUR", "paid_by": "b", "split": ["a", "b", "c"]},
          {"amount": "10.00", "currency": "EUR", "paid_by": "c", "split": ["b", "c"]},
          {"amount": "3000", "currency": "JPY", "paid_by": "c", "split": ["a", "b", "c"]}]
    s = money.summary(ex)
    eur = next(x for x in s["currencies"] if x["currency"] == "EUR")
    assert eur["spent"] == "130.00"
    assert eur["balances"] == {"a": "50.00", "b": "-15.00", "c": "-35.00"}
    assert eur["payments"] == [{"from": "c", "to": "a", "amount": "35.00"}, {"from": "b", "to": "a", "amount": "15.00"}]
    jpy = next(x for x in s["currencies"] if x["currency"] == "JPY")
    assert jpy["payments"] == [{"from": "a", "to": "c", "amount": "1000"}, {"from": "b", "to": "c", "amount": "1000"}]
    assert s["combined"] is None
    s = money.summary(ex, "EUR", {})
    assert s["missing_rates"] == ["JPY"] and s["combined"] is None
    s = money.summary(ex, "EUR", {"JPY": "0.006"})                                        # ¥3000 = €18
    assert s["combined"]["balances"] == {"a": "44.00", "b": "-21.00", "c": "-23.00"}
    assert s["combined"]["payments"] == [{"from": "c", "to": "a", "amount": "23.00"}, {"from": "b", "to": "a", "amount": "21.00"}]
    # balances always add up to zero, and the payments clear them
    import random
    rnd = random.Random(7)
    for _ in range(200):
        ppl = list("abcdef")[: rnd.randint(2, 6)]
        ex = [{"amount": f"{rnd.randint(1, 50000) / 100:.2f}", "currency": "EUR", "paid_by": rnd.choice(ppl),
               "split": rnd.sample(ppl, rnd.randint(1, len(ppl)))} for _ in range(rnd.randint(1, 12))]
        bal = money.balances(ex)["EUR"]
        assert sum(bal.values()) == 0
        pays = money.settle(bal)
        assert len(pays) <= len([v for v in bal.values() if v]) - 1 if any(bal.values()) else not pays
        for f, t, m in pays:
            bal[f] += m
            bal[t] -= m
        assert not any(bal.values())


def test_expenses_api():
    reset()
    kim = person("Kim", me=True)
    bo = person("Bo", headers=HB)
    for bad in [{"title": "", "amount": "10", "currency": "EUR", "paid_by": kim["id"], "split": [kim["id"]]},
                {"title": "x", "amount": "10", "currency": "euro", "paid_by": kim["id"], "split": [kim["id"]]},
                {"title": "x", "amount": "10.555", "currency": "EUR", "paid_by": kim["id"], "split": [kim["id"]]},
                {"title": "x", "amount": "10", "currency": "EUR", "paid_by": "ffffffffffff", "split": [kim["id"]]},
                {"title": "x", "amount": "10", "currency": "EUR", "paid_by": kim["id"], "split": []}]:
        tk.trip.last_post.clear()
        assert c.post("/api/expenses", json=bad, headers=H).status_code == 400, bad
    x = post("/api/expenses", {"title": "Dinner", "amount": "84,5", "currency": "eur", "paid_by": kim["id"],
                               "split": [kim["id"], bo["id"], bo["id"]], "date": "2027-07-02"})
    assert (x["amount"], x["currency"], x["split"]) == ("84.50", "EUR", [kim["id"], bo["id"]])
    post("/api/expenses", {"title": "Taxi", "amount": "2400", "currency": "JPY", "paid_by": bo["id"], "split": [kim["id"], bo["id"]]}, HB)
    d = get()
    assert d["money"]["currencies"][0]["payments"] == [{"from": bo["id"], "to": kim["id"], "amount": "42.25"}]
    assert c.delete(f"/api/people/{bo['id']}", headers=HB).status_code == 409               # in the expenses
    assert c.delete(f"/api/expenses/{x['id']}", headers=HB).status_code == 403
    # rates: settle everything in EUR
    assert c.put("/api/rates", json={"base": "EUR", "rates": {"JPY": "abc"}}, headers=H).status_code == 400
    ok(c.put("/api/rates", json={"base": "EUR", "rates": {"JPY": "0.0062", "EUR": "1"}}, headers=H))
    d = get()
    assert d["rates"]["rates"] == {"JPY": "0.0062"}
    assert d["money"]["combined"]["payments"] == [{"from": bo["id"], "to": kim["id"], "amount": "34.81"}]  # 42.25 − 7.44
    ok(c.delete(f"/api/expenses/{x['id']}", headers=H))


# ---------------- settings, storage ----------------
def test_settings_admin_only_and_a_damaged_file_is_kept():
    reset()
    body = {"name": "Lisbon", "start": "2027-07-01", "end": "2027-07-14"}
    assert c.put("/api/settings", json=body, headers=H).status_code == 403
    admin()
    assert c.put("/api/settings", json=body | {"end": "2027-06-01"}, headers=H).status_code == 400
    assert ok(c.put("/api/settings", json=body, headers=H))["name"] == "Lisbon"
    assert tk.window() == (dt.date(2027, 6, 29), dt.date(2027, 7, 17))
    assert tk.Trip().settings["name"] == "Lisbon"
    tk.TRIP.write_text("{not json", encoding="utf-8")
    t = tk.Trip()
    assert t.events == [] and not tk.TRIP.exists()
    assert any(p.name.startswith("trip.json.bad-") for p in tk.DATA.iterdir())


def test_standalone_everyone_is_admin():
    reset()
    old = tk.ADMIN_URL
    tk.ADMIN_URL = ""
    try:
        assert get()["admin"] is True and get()["me"] is None
    finally:
        tk.ADMIN_URL = old


def fake_me(fwd, who):
    return people.get(who)


if __name__ == "__main__":
    tk.ask_me = fake_me
    tk.check_admin_token = lambda t: t == ADMIN
    tk.fetch_feed = fake_fetch
    with TestClient(tk.app) as c:
        for name, fn in list(globals().items()):
            if name.startswith("test_"):
                fn()
                print("ok  ", name)
