"""Personal flight-deal watcher.

Checks round-trip fares from Salt Lake City and Washington DC to a few cities,
works out what each route normally costs for that month of travel, and emails
you when one drops well below that.

Run:  python watch.py           (live, needs IGNAV_API_KEY)
      MOCK=1 python watch.py    (fake fares, for testing)
"""
import base64
import json
import os
import random
import smtplib
import sqlite3
import ssl
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

import price_guard
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

# ---------------------------------------------------------------- settings
HOME = os.environ.get("HOME_AIRPORT", "SLC")

# Travel window: the whole trip (out and back) must fall between these dates.
TRIP_START = date.fromisoformat(os.environ.get("TRIP_START", "2027-05-08"))
TRIP_END = date.fromisoformat(os.environ.get("TRIP_END", "2027-06-20"))
STAY_DAYS = int(os.environ.get("STAY_DAYS", "10"))      # main trip length, checked every run
# Other lengths (Jack, 11-21: 9-12 nights) are checked once a day, on the first run of each
# Mountain-time day, and reused by the day's other runs (~48 extra requests a day).
STAYS = sorted({STAY_DAYS, *[int(x) for x in os.environ.get("FLEX_STAYS", "9,11,12").split(",") if x]})
FLEX_MAX_AGE_HOURS = 36   # use once-a-day prices this long, in case a day's flex check fails

# Each group is a set of home airports and the cities watched from them.
# Destinations: code, name, rough normal round trip (used until each travel
# month has enough history). A group with several airports takes the cheapest
# of them for each date.
GROUPS = [
    # FIXED "normal" fares: roughly what each trip went for in Nov 2026 checks.
    # An email goes out at 30% under: Dublin <= $508, Warsaw <= $595,
    # Shanghai <= $700, Lima <= $700, Buenos Aires <= $928.
    dict(key=HOME, label="Salt Lake City", short="SLC", origins=[HOME], fixed_normal=True,
         great=0.70, dests=[
        ("DUB", "Dublin",        725),
        ("WAW", "Warsaw",        850),
        ("PVG", "Shanghai",     1000),
        ("LIM", "Lima",         1000),
        # Buenos Aires removed 11-21 (Jack). Berlin + Budapest added 11-21; usual fares = live
        # 2-seat prices that day (BER $856, BUD $910): alert at <= $602 / $637.
        ("BER", "Berlin",        860),
        ("BUD", "Budapest",      910),
    ]),
    # Searched as the WAS metro code (1 lookup instead of 2) with BWI thrown out.
    # Prices here are FIXED "normal" fares, not learned from history: roughly what
    # these trips were going for in Nov 2026 checks (DUB $679, WAW $765, CAI $810-941).
    # An email goes out at 30% under: Dublin <= $490, Warsaw <= $532, Cairo <= $630,
    # which is true sale territory for the East Coast in May/June.
    dict(key="DC", label="Washington, DC", short="DCA/IAD", origins=["WAS"], exclude=["BWI"],
         fixed_normal=True, great=0.70, dests=[
        ("DUB", "Dublin",   700),
        ("WAW", "Warsaw",   760),
        ("BER", "Berlin",   720),     # added 11-21 at that day's live price ($720): alert at <= $504
        # Cairo + Budapest from DC dropped 11-21 (Jack): DC kept only as a maybe-start for Europe.
    ]),
]

MAX_STOPS = 1                 # default: skip 2-3 stop junk itineraries
CITY_STOPS = {(HOME, "PVG"): 2}   # per-route exceptions (2 stops saved ~$460 to Shanghai in a test)


def rkey(g, dest):
    """Storage key for a route. SLC routes keep the bare city code so old history still counts."""
    return dest if g["key"] == HOME else f"{g['key']}-{dest}"


def stops_for(g, dest):
    """Max stops for a route. A MAX_STOPS env var (used by test runs) overrides every route."""
    if os.environ.get("MAX_STOPS"):
        return int(os.environ["MAX_STOPS"])
    return CITY_STOPS.get((g["key"], dest), MAX_STOPS)


def stops_label(g=None):
    if os.environ.get("MAX_STOPS"):
        return f"{os.environ['MAX_STOPS']} stop max"
    groups = [g] if g else GROUPS
    extra = ", ".join(f"{s} for {n}" for gg in groups for c, n, _ in gg["dests"]
                      if (s := CITY_STOPS.get((gg["key"], c))))
    return f"{MAX_STOPS} stop max" + (f" ({extra})" if extra else "")
SCORCHING = float(os.environ.get("SCORCHING_RATIO", "0.50"))   # 50%+ below normal (replaced 40% "Rare" 11-20)
GREAT = float(os.environ.get("GREAT_RATIO", "0.75"))    # 25%+ below normal
REALERT_DAYS = 7          # quiet period per city unless it gets 10% cheaper
HISTORY_DAYS = 120
MIN_HISTORY_DAYS = 14     # distinct days of data for a travel month before trusting it

API_KEY = os.environ.get("IGNAV_API_KEY", "")
MOCK = os.environ.get("MOCK") == "1"
TO = os.environ.get("ALERT_EMAIL", "")
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
# v5 (2026-11-21): prices are for 2 travelers, stored PER PERSON. v4 was 1 adult, so it isn't mixed in.
DB = Path(os.environ.get("DB_PATH", "data/fares-v5.db"))

# Two travelers (Jack + wife). Ignav's calendar price is the whole-party total, so every
# price is divided by ADULTS and handled per person. Usual fares/thresholds stay per person.
ADULTS = int(os.environ.get("ADULTS", "2"))
NEW_LOW_MIN = 15          # $ per person a fare must beat the old all-time low by to email
NEW_LOW_MIN_DAYS = 7      # days of checks for a city before new-low emails start
DIGEST_WEEKDAY = 6        # Sunday (Mountain time): weekly summary email
DIGEST_HOUR = 6           # first run on Sunday at/after 6 AM MT sends it
PAGE_URL = "https://jackieson25-web.github.io/wasatch-fares/"
STALE_HOURS = 12          # page shows a warning if it hasn't updated in this long

# Rising-price warning: email when a city is this far above its 14-day low (after 7 days of data).
CLIMB_MIN = 60            # $ per person...
CLIMB_PCT = 0.08          # ...or 8%, whichever is bigger
CLIMB_REPEAT_DAYS = 7     # then quiet for a week unless it climbs another $50
CLIMB_STEP = 50

# Two-city trips: fly into one city, home from the other (you get between them yourselves).
# Checked once a day on the 3 cheapest dates of the first city's round trips (~18 requests a day).
OPEN_JAW = [(HOME, "DUB", "WAW"), ("DC", "DUB", "WAW"), (HOME, "BER", "WAW"), ("DC", "BER", "WAW")]   # Lima/Buenos Aires dropped 11-21 (Jack)
OPEN_JAW_DATES = 3
# Paused 11-30 (Jack booked the city trip): no city or two-city checks, only TRIPS (Madeira).
# The page keeps showing their last checked prices. Set CITIES_PAUSED=0 to bring the checks back.
CITIES_PAUSED = os.environ.get("CITIES_PAUSED", "1") == "1"
# Page-only markup (Jack, 11-30): shown Warsaw/Dublin prices are raised by this factor, including
# two-city trips that touch them. Stored prices, alerts and emails stay real. {} = off.
PAGE_MARKUP = {"WAW": 1.25, "DUB": 1.25}
OPEN_JAW_COMBOS = {f"{g}:{x}-{y}" for g, a, b in OPEN_JAW for x, y in ((a, b), (b, a))}

# Multi-stop trips (Jack, 11-22): home -> stop 1 (n nights) -> stop 2 (m nights) -> home.
# Ignav prices at most 2 flights per search, so each trip = one open-jaw ticket (home -> stop 1,
# stop 2 -> home) + a separate one-way hop stop 1 -> stop 2. Checked every run, on the TRIP_SAMPLE
# cheapest departure dates of the home <-> stop 1 round-trip calendar (~6 requests a run).
# 11-22: started as Lisbon (2) + Madeira (4) = $1,207 pp ($1,140 ticket + $66 hop); Jack: the Lisbon
# stopover is too expensive, so it's now a plain 6-night DC <-> Madeira round trip.
TRIPS = [dict(key="DC-MADEIRA", group="DC", name="Madeira from DC", code="FNC", code2=None,
              legs=[("FNC", "Madeira", 6)],
              start=date(2027, 6, 1), end=date(2027, 6, 30),
              usual=1130)]          # first live price 11-22: $1,125 pp (Jun 9-15); alert at <= $791
TRIP_SAMPLE = 4                     # 2-stop trips: dates priced per check
TRIP_SAMPLE_RT = 2                  # round trips: cheapest dates rechecked to rule out BWI
GREAT_TRIP = 0.70                   # same 30%-under rule as the city routes
TRIP_LINKS = {}                     # route key -> Google Flights link for trips (filled each run)
# Test mode: fresh prices, then ONLY the weekly summary, sent to SMTP_USER alone with [TEST].
TEST_DIGEST = os.environ.get("TEST_DIGEST") == "1"

# Airline-sold fares only (Jack, 11-30): Ignav's cheapest price is sometimes only sold by a
# discount agency (holidaybreakz: a $326 pp "Dublin" fare that Google Flights didn't show).
# When a city's price is this far under its usual fare, it's rechecked with booking-links and only
# counts if an airline sells it; the airline's own price is used. Two-city trips are always checked.
AIRLINE_CHECK_RATIO = 0.90
AIRLINE_CHECK_DATES = 2             # cheapest departure dates tried per city
AIRLINE_CHECK_ITINERARIES = 3       # cheapest itineraries tried per date


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


WORKERS = int(os.environ.get("WORKERS", "6"))   # Ignav searches run this many at a time


def fetch_all(jobs):
    """Run independent Ignav lookups in parallel. jobs: [(key, fn, args)].
    Returns {key: (result, error)}; one failure never stops the others."""
    out = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {k: ex.submit(fn, *a) for k, fn, a in jobs}
        for k, f in futs.items():
            try:
                out[k] = (f.result(), None)
            except Exception as e:
                out[k] = (None, e)
    return out


def per_person(amount):
    return float(amount) / ADULTS


def nights(dep, ret):
    return (date.fromisoformat(ret) - date.fromisoformat(dep)).days


STAY_LABEL = f"{STAYS[0]}–{STAYS[-1]}" if len(STAYS) > 1 else str(STAY_DAYS)


# ---------------------------------------------------------------- fare data
def api(path, body, tries=3):
    """POST to Ignav. Retries temporary upstream errors (424/429/503 aren't billed)."""
    for attempt in range(tries):
        req = Request("https://ignav.com" + path, data=json.dumps(body).encode(),
                      headers={"X-Api-Key": API_KEY, "Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=90) as r:
                return json.load(r)
        except HTTPError as e:
            msg = f"{path} HTTP {e.code}: {e.read()[:300].decode(errors='ignore')}"
            if e.code not in (424, 429, 500, 502, 503) or attempt == tries - 1:
                raise RuntimeError(msg)
        except OSError as e:          # timeouts, dropped connections
            msg = f"{path}: {e}"
            if attempt == tries - 1:
                raise RuntimeError(msg)
        time.sleep(4 * (attempt + 1))


def departure_window(stay):
    """First and last departure dates that keep the whole trip inside the window."""
    return max(TRIP_START, date.today() + timedelta(days=1)), TRIP_END - timedelta(days=stay)


def cheapest_dates(g, dest, seed, stay):
    """[(depart, return, price, airport)] for every departure date in the window,
    cheapest of the group's airports for each date."""
    best, failed = {}, None
    for origin in g["origins"]:
        try:
            for dep, ret, price in (mock_dates(origin, dest, seed, stay) if MOCK
                                    else airport_dates(g, origin, dest, stay)):
                if dep not in best or price < best[dep][2]:
                    best[dep] = (dep, ret, price, origin)
        except RuntimeError as e:
            failed = e
    if not best and failed:
        raise failed
    return [best[d] for d in sorted(best)]


def airport_dates(g, origin, dest, stay):
    start, end = departure_window(stay)
    out, lo, failed = [], start, None
    while lo <= end:                      # Ignav allows at most 31 dates per request
        hi = min(lo + timedelta(days=30), end)
        try:
            data = api("/api/fares/cheapest-dates", {
                "origin": origin, "destination": dest, "stay_days": stay, "market": "US",
                "max_stops": stops_for(g, dest), "adults": ADULTS,
                "departure_date_range": {"start": lo.isoformat(), "end": hi.isoformat()},
            })
            out += [(d["departure_date"], d.get("return_date"), per_person(d["price"]["amount"]))
                    for d in data.get("dates", []) if d.get("status") == "priced" and d.get("price")]
        except RuntimeError as e:         # skip this month, keep the rest
            log(f"  {origin}-{dest} {lo:%b %d}-{hi:%b %d} skipped: {str(e)[:120]}")
            failed = e
        lo = hi + timedelta(days=1)
    if not out and failed:
        raise failed
    return out


def round_trip(g, origin, dest, depart, ret):
    """Cheapest-first itineraries for one date pair, minus any that leave from or
    come back to an excluded airport (e.g. BWI inside the WAS metro code)."""
    data = api("/api/fares/round-trip", {"origin": origin, "destination": dest, "market": "US",
                                         "departure_date": depart, "return_date": ret,
                                         "max_stops": stops_for(g, dest), "adults": ADULTS})
    skip = set(g.get("exclude", ()))

    def ok(i):
        out, back = i["outbound"].get("segments", []), i.get("inbound", {}).get("segments", [])
        return not ((out and out[0].get("departure_airport") in skip) or
                    (back and back[-1].get("arrival_airport") in skip))
    return sorted((i for i in data.get("itineraries", []) if ok(i)), key=lambda i: i["price"]["amount"])


def verify(g, dest, dates):
    """For groups with excluded airports, the date scan can't say which airport a
    fare is from, so reprice its cheapest date with a full search (1 API call) and
    keep only allowed airports. Returns ((depart, return, price, airport), itinerary)."""
    dep, ret, price, _ = min(dates, key=lambda x: x[2])
    if MOCK:
        return (dep, ret, round(price * 1.06), "IAD"), None
    its = round_trip(g, g["origins"][0], dest, dep, ret)
    if not its:
        return None, None
    best = its[0]
    airport = best["outbound"]["segments"][0].get("departure_airport") or g["origins"][0]
    log(f"  {dest} {dep}: calendar ${price:.0f} pp vs full search ${per_person(best['price']['amount']):.0f} pp "
        f"(raw ${float(best['price']['amount']):.0f} for {ADULTS})")
    return (dep, ret, per_person(best["price"]["amount"]), airport), best


def airline_offer(ignav_id, total=None):
    """What it costs to buy an itinerary straight from the airline(s), as a party total.
    Returns (total, url, seller) or None when some part of it is only sold by agencies
    (or Ignav has no links for it). 1 request; a 404 'itinerary_not_found' isn't billed."""
    if not ignav_id:
        return None
    try:
        data = api("/api/fares/booking-links", {"ignav_id": ignav_id})
    except RuntimeError as e:
        log(f"    booking links: {str(e)[:100]}")
        return None
    opts = data.get("booking_options") or []
    if not opts:
        return None
    cost, url, sellers, agencies = 0.0, None, [], set()
    for opt in opts:                      # one link per option is needed; links within it are alternatives
        best = None
        for l in opt.get("links", []):
            amount = (l.get("price") or {}).get("amount") or 0
            if l.get("provider_type") != "airline":
                agencies.add(l.get("provider_name") or "?")
            elif l.get("url") and amount > 0 and (best is None or amount < best[0]):
                u = l["url"] if l["url"].startswith("http") else "https://" + l["url"]
                best = (float(amount), u, l.get("provider_name") or "airline")
        if best is None:
            log(f"    agency-only ({', '.join(sorted(agencies))[:80]}), skipped")
            return None
        cost += best[0]
        url = url or best[1]
        sellers.append(best[2])
    # Link prices should be the party total like the itinerary's; if they look per person, scale up.
    if total and ADULTS > 1 and abs(cost * ADULTS - float(total)) < abs(cost - float(total)):
        cost *= ADULTS
    return cost, url, " + ".join(dict.fromkeys(sellers))


def airline_round_trip(g, dest, dates):
    """Cheapest airline-sold fare among the cheapest few dates in `dates`
    [(depart, return, price, airport)]. Returns ((depart, return, pp price, airport), itinerary,
    url, seller) or None if every itinerary tried was agency-only."""
    tried = set()
    for dep, ret, price, airport in sorted(dates, key=lambda x: x[2]):
        if (dep, ret) in tried:
            continue
        tried.add((dep, ret))
        if len(tried) > AIRLINE_CHECK_DATES:
            break
        origin = g["origins"][0] if g.get("exclude") else airport
        for it in round_trip(g, origin, dest, dep, ret)[:AIRLINE_CHECK_ITINERARIES]:
            offer = airline_offer(it.get("ignav_id"), it["price"]["amount"])
            if offer:
                ap = it["outbound"]["segments"][0].get("departure_airport") or airport
                return (dep, ret, per_person(offer[0]), ap), it, offer[1], offer[2]
    return None


def flight_details(g, origin, dest, depart, ret, best=None, url=None):
    """Airline, stops and a booking link for one date pair. The link is the airline's own
    site when Ignav has one, else Google Flights (never an agency, Jack 11-30)."""
    link = gflights(origin, dest, depart, ret)
    if MOCK:
        r = random.Random(dest + depart)
        return r.choice(["Delta", "United", "KLM"]), r.choice([0, 1]), link
    try:
        if best is None:
            its = round_trip(g, origin, dest, depart, ret)
            if not its:
                return None, None, link
            best = its[0]
        segs = best["outbound"].get("segments", [])
        airline = best["outbound"].get("carrier") or (segs[0]["operating_carrier_name"] if segs else None)
        stops = max(0, len(segs) - 1)
        if url is None:
            offer = airline_offer(best.get("ignav_id"), best["price"]["amount"])
            url = offer[1] if offer else None
        return airline, stops, url or link
    except Exception as e:
        log(f"  details for {dest} failed: {e}")
        return None, None, link


def mock_dates(origin, dest, seed, stay):
    today = date.today()
    start, end = departure_window(stay)
    rr = random.Random(f"{origin}{dest}{today}")
    sale, depth, at = rr.random() < 0.3, rr.uniform(0.5, 0.8), rr.randint(0, 25)
    out = []
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        r = random.Random(f"{origin}{dest}{d}{today}")
        f = r.uniform(0.93, 1.25)
        if sale and at <= i <= at + 15 and r.random() < 0.6:
            f = depth * r.uniform(0.95, 1.08)
        out.append((d.isoformat(), (d + timedelta(days=stay)).isoformat(), round(seed * f)))
    return out


# ---------------------------------------------------------------- storage
def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS prices (origin TEXT, dest TEXT, depart TEXT, ret TEXT, price REAL,
                                       seen TEXT DEFAULT (datetime('now')));
    CREATE INDEX IF NOT EXISTS p_dest ON prices(origin, dest, depart);
    CREATE TABLE IF NOT EXISTS alerts (dest TEXT, price REAL, sent TEXT DEFAULT (datetime('now')));
    CREATE TABLE IF NOT EXISTS lows (dest TEXT PRIMARY KEY, price REAL, depart TEXT, ret TEXT,
                                     found TEXT, origin TEXT);
    -- today's cheapest per city after every check (verified price for DC): feeds charts + digest
    CREATE TABLE IF NOT EXISTS snapshots (dest TEXT, price REAL, depart TEXT, origin TEXT,
                                          seen TEXT DEFAULT (datetime('now')));
    CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    -- latest price for every departure date and trip length (feeds the date grid + flex lengths)
    CREATE TABLE IF NOT EXISTS calendar (dest TEXT, depart TEXT, ret TEXT, price REAL, origin TEXT,
                                         seen TEXT DEFAULT (datetime('now')));
    CREATE TABLE IF NOT EXISTS trips (key TEXT PRIMARY KEY, depart TEXT, ret TEXT, price REAL, origin TEXT,
                                      main REAL, hop REAL, hop_date TEXT, seen TEXT DEFAULT (datetime('now')));
    CREATE TABLE IF NOT EXISTS openjaw (combo TEXT PRIMARY KEY, depart TEXT, ret TEXT, price REAL,
                                        origin TEXT, rt_price REAL, seen TEXT DEFAULT (datetime('now')));
    """)
    return c


def normal_price(c, group, dest, depart, seed):
    """25th percentile of fares for the same travel month: what you can
    usually get with flexible dates that month. Falls back to the seed price
    until there are MIN_HISTORY_DAYS separate days of data for that month."""
    rows = c.execute("""SELECT price, date(seen) FROM prices WHERE origin=? AND dest=?
                        AND substr(depart,1,7)=? AND seen >= datetime('now', ?)""",
                     (group, dest, depart[:7], f"-{HISTORY_DAYS} days")).fetchall()
    if len({r[1] for r in rows}) >= MIN_HISTORY_DAYS:
        return statistics.quantiles(sorted(r[0] for r in rows), n=4)[0], True
    return seed, False


def best_deal(c, group, code, seed, dates):
    """Best (ratio, depart, ret, price, airport, normal, trusted) across dates,
    each judged against the normal price for its own travel month."""
    best = None
    for dep, ret, price, origin in dates:
        normal, trusted = normal_price(c, group, code, dep, seed)
        r = price / normal
        if best is None or r < best[0]:
            best = (r, dep, ret, price, origin, normal, trusted)
    return best


# ---------------------------------------------------------------- email
def pretty(iso):
    d = date.fromisoformat(iso)
    return d.strftime("%a %b ") + str(d.day)


def send_email(deals):
    if len(deals) == 1:
        d = deals[0]
        subject = f"{'🔥 SCORCHING: ' if d['tier'] == 'Scorching deal' else '✈ '}{d['name']} ${d['price']:.0f} per person (usually ~${d['normal']:.0f})"
    else:
        hot = any(d["tier"] == "Scorching deal" for d in deals)
        subject = f"{'🔥 SCORCHING: ' if hot else '✈ '}{len(deals)} flight deals: " + ", ".join(f"{d['name']} ${d['price']:.0f}" for d in deals[:4])

    cards, text = [], []
    for d in deals:
        stops = "" if d["stops"] is None else (" · Nonstop" if d["stops"] == 0 else f" · {d['stops']} stop{'s' if d['stops'] > 1 else ''}")
        airline = f" · {escape(d['airline'])}" if d["airline"] else ""
        others = ", ".join(f"{pretty(o[0])} (${o[2]:.0f})" for o in d["others"][:5])
        color = "#b4232c" if d["tier"] == "Scorching deal" else "#9a5b00"
        basis = "" if d["trusted"] else " · normal = starting estimate"
        cards.append(f"""
<div style="border:1px solid #e5e7eb;border-radius:12px;padding:16px;margin:0 0 14px">
  <div style="font-size:11px;font-weight:bold;letter-spacing:.06em;text-transform:uppercase;color:{color}">{d['tier']} · {d['origin']} → {d['dest']}</div>
  <div style="font-size:22px;font-weight:bold;margin:4px 0">{escape(d['name'])}</div>
  <div style="font-size:28px;font-weight:bold">${d['price']:.0f}<span style="font-size:14px;font-weight:normal"> per person</span>
    <span style="font-size:14px;font-weight:normal;color:#6b7280;text-decoration:line-through">${d['normal']:.0f}</span>
    <span style="font-size:14px;color:#1f7a4d">{d['pct']}% off</span>
    <span style="font-size:12px;font-weight:normal;color:#6b7280">{basis}</span></div>
  <div style="color:#374151;margin:6px 0 10px;font-size:14px">{money(d['price'] * ADULTS)} total for {ADULTS} · {pretty(d['depart'])} – {pretty(d['ret'])} ({nights(d['depart'], d['ret'])} nights){airline}{stops}</div>
  {f'<div style="font-size:13px;color:#374151;margin:0 0 12px">Similar prices: {others}</div>' if others else ''}
  <a href="{escape(d['link'])}" style="display:inline-block;background:#14233a;color:#fff;font-weight:bold;text-decoration:none;padding:10px 16px;border-radius:8px">Check this fare →</a>
</div>""")
        text.append(f"{d['tier']}: {d['name']} ${d['price']:.0f} per person, {money(d['price'] * ADULTS)} for {ADULTS} (usually ~${d['normal']:.0f} pp), "
                    f"{d['depart']} to {d['ret']}. {d['link']}" + (f"\n  Similar: {others}" if others else ""))

    html = f"""<div style="font-family:Helvetica,Arial,sans-serif;max-width:560px;margin:auto;color:#14233a">
<p style="font-size:15px">Round trip, economy, {ADULTS} adults (prices per person, {ADULTS} seats checked), {stops_label()}. Cheap fares can disappear within hours, so confirm before you book.</p>
{''.join(cards)}</div>"""
    return deliver(subject, "\n\n".join(text), html)


def deliver(subject, text, html):
    to = SMTP_USER if TEST_DIGEST else TO        # test summary: Jack's own Gmail only
    if TEST_DIGEST:
        subject = "[TEST] " + subject
    msg = EmailMessage()
    msg["From"] = f"Fare Watch <{SMTP_USER or 'fare-watch@localhost'}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    if not (SMTP_USER and SMTP_PASSWORD and to):
        Path("outbox").mkdir(exist_ok=True)
        p = Path("outbox") / f"{datetime.now():%Y%m%d-%H%M%S-%f}.eml"
        p.write_bytes(bytes(msg))
        log(f"email not configured, saved to {p}")
        return True
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=30) as s:
        s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)
    log(f"emailed {'SMTP_USER only' if TEST_DIGEST else 'alert list'}: {subject}")
    return True


def daily(c, key, days=60):
    """[(day, cheapest per-person fare that day)] from the after-check snapshots."""
    return c.execute("""SELECT date(seen), MIN(price) FROM snapshots WHERE dest=?
                        AND seen >= datetime('now', ?) GROUP BY date(seen) ORDER BY 1""",
                     (key, f"-{days} days")).fetchall()


def week_change(c, key, price):
    """Per-person change vs the cheapest fare on the latest day at least 7 days ago, or None."""
    row = c.execute("""SELECT MIN(price) FROM snapshots WHERE dest=? AND date(seen) =
                         (SELECT MAX(date(seen)) FROM snapshots WHERE dest=? AND seen <= datetime('now', '-7 days'))""",
                    (key, key)).fetchone()
    return None if row[0] is None else price - row[0]


def change_words(diff):
    if diff is None:
        return "no week-ago price yet"
    if abs(diff) < 5:
        return "about the same as a week ago"
    return f"{'down' if diff < 0 else 'up'} {money(abs(diff))} from a week ago"


def card(title, lines, link=None, accent="#14233a"):
    btn = (f'<a href="{escape(link)}" style="display:inline-block;margin-top:8px;color:#14233a;font-weight:bold">'
           'Check this fare →</a>') if link else ""
    body = "".join(f'<div style="font-size:14px;color:#374151;margin-top:2px">{l}</div>' for l in lines)
    return (f'<div style="border:1px solid #e5e7eb;border-left:4px solid {accent};border-radius:10px;'
            f'padding:12px 14px;margin:0 0 10px"><div style="font-size:16px;font-weight:bold">{title}</div>'
            f'{body}{btn}</div>')


def send_new_lows(lows):
    """One email listing every city that just set a new all-time low."""
    if len(lows) == 1:
        d = lows[0]
        subject = f"📉 New low: {d['name']} {money(d['price'])} per person (was {money(d['prev'])})"
    else:
        subject = f"📉 {len(lows)} new lows: " + ", ".join(f"{d['name']} {money(d['price'])}" for d in lows[:4])
    cards, text = [], []
    for d in lows:
        lines = [f"<b>{money(d['price'])} per person</b> · {money(d['price'] * ADULTS)} for {ADULTS} · "
                 f"old low {money(d['prev'])}",
                 f"{pretty(d['depart'])} – {pretty(d['ret'])} · from {d['origin']}"]
        cards.append(card(escape(d["name"]), lines, d["link"], "#1f7a4d"))
        text.append(f"{d['name']}: new low {money(d['price'])} per person ({money(d['price'] * ADULTS)} for {ADULTS}), "
                    f"was ${d['prev']:.0f}. {d['depart']} to {d['ret']}. {d['link']}")
    html = f"""<div style="font-family:Helvetica,Arial,sans-serif;max-width:560px;margin:auto;color:#14233a">
<p style="font-size:15px">Cheapest price seen since tracking started (at least {money(NEW_LOW_MIN)} per person under the old low). Not necessarily a deal, but the best so far.</p>
{''.join(cards)}<p style="font-size:13px"><a href="{PAGE_URL}">All prices and trends →</a></p></div>"""
    return deliver(subject, "\n\n".join(text) + f"\n\n{PAGE_URL}", html)


def send_digest(c, current):
    """Sunday summary: every city's price now, all-time low, and week-over-week change."""
    lows = {r[0]: r[1] for r in c.execute("SELECT dest, price FROM lows")}
    sections, text, moved = [], [], []
    for g in GROUPS:
        rows = []
        for code, city, _ in g["dests"]:
            key = rkey(g, code)
            if key not in current:
                continue
            dep, ret, price, origin = current[key]
            diff = week_change(c, key, price)
            if diff is not None:
                moved.append(diff)
            lp = lows.get(key, price)
            low = "at its all-time low" if price - lp < 1 else f"all-time low {money(lp)}"
            accent = ("#1f7a4d" if diff is not None and diff <= -5 else
                      "#b4232c" if diff is not None and diff >= 5 else "#c9d1dc")
            rows.append((price, card(f"{escape(city)} · {money(price)} per person",
                                     [f"{money(price * ADULTS)} for {ADULTS} · {change_words(diff)} · {low}",
                                      f"Cheapest: {pretty(dep)} – {pretty(ret)} from {origin}"],
                                     gflights(origin, code, dep, ret), accent)))
            text.append(f"{g['short']} to {city}: {money(price)} pp ({money(price * ADULTS)} for {ADULTS}), "
                        f"{change_words(diff)}, {low}")
        if rows:
            sections.append(f'<h3 style="font-size:15px;margin:18px 0 8px">From {escape(g["label"])}</h3>'
                            + "".join(r[1] for r in sorted(rows, key=lambda r: r[0])))
    oj = []
    for row in c.execute("SELECT combo, depart, ret, price, origin FROM openjaw WHERE seen >= datetime('now', '-3 days') ORDER BY price").fetchall():
        combo, dep, ret, price, origin = row
        if combo not in OPEN_JAW_COMBOS:   # pairs since removed from OPEN_JAW
            continue
        gkey, pair = combo.split(":")
        into, home_from = pair.split("-")
        diff = week_change(c, oj_key(combo), price)
        lp = lows.get(oj_key(combo), price)
        low = "at its all-time low" if price - lp < 1 else f"all-time low {money(lp)}"
        oj.append(card(f"Into {into}, home from {home_from} · {money(price)} per person",
                       [f"{money(price * ADULTS)} for {ADULTS} · {change_words(diff)} · {low}",
                        f"{pretty(dep)} – {pretty(ret)} from {origin}"],
                       gflights_multi(origin, into, home_from, dep, ret), "#e9a23b"))
        text.append(f"Two-city {gkey} into {into}, home from {home_from}: ${price:.0f} pp, {change_words(diff)}, {low}")
    if oj:
        sections.append('<h3 style="font-size:15px;margin:18px 0 8px">Two-city trips</h3>' + "".join(oj))
    tr = []
    for t in TRIPS:
        if t["key"] not in current:
            continue
        dep, ret, price, origin = current[t["key"]]
        diff = week_change(c, t["key"], price)
        if diff is not None:
            moved.append(diff)
        lp = lows.get(t["key"], price)
        low = "at its all-time low" if price - lp < 1 else f"all-time low {money(lp)}"
        hop_date = (c.execute("SELECT hop_date FROM trips WHERE key=?", (t["key"],)).fetchone() or [dep])[0]
        tr.append(card(f"{escape(t['name'])} · {money(price)} per person",
                       [f"{money(price * ADULTS)} for {ADULTS} · {change_words(diff)} · {low}",
                        f"{pretty(dep)} – {pretty(ret)} from {origin}"],
                       trip_link(t, origin, dep, hop_date, ret), "#e9a23b"))
        text.append(f"{t['name']}: {money(price)} pp, {change_words(diff)}, {low}")
    if tr:
        sections.append('<h3 style="font-size:15px;margin:18px 0 8px">Other trips</h3>' + "".join(tr))
    if not sections:
        return False
    downs, ups = sum(1 for d in moved if d <= -5), sum(1 for d in moved if d >= 5)
    subject = f"🗓 Weekly fares: {downs} down, {ups} up this week" if moved else "🗓 Weekly fares summary"
    html = f"""<div style="font-family:Helvetica,Arial,sans-serif;max-width:560px;margin:auto;color:#14233a">
<p style="font-size:15px">Your weekly look at {STAY_LABEL}-night round trips for {ADULTS}, prices per person. Green edge = cheaper than a week ago, red = pricier, gray = flat or too new to tell.</p>
{''.join(sections)}<p style="font-size:13px;margin-top:16px"><a href="{PAGE_URL}">See the trend charts →</a></p></div>"""
    return deliver(subject, "\n".join(text) + f"\n\n{PAGE_URL}", html)


def mountain_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Denver"))
    except Exception:
        return datetime.now(timezone.utc) - timedelta(hours=7)


def maybe_digest(c, current):
    now = mountain_now()
    iso = now.isocalendar()
    week = f"{iso[0]}-W{iso[1]:02d}"
    forced = os.environ.get("DIGEST_NOW") == "1"
    if not forced and not (now.weekday() == DIGEST_WEEKDAY and now.hour >= DIGEST_HOUR):
        return
    sent = c.execute("SELECT v FROM meta WHERE k='digest_week'").fetchone()
    if not forced and sent and sent[0] == week:
        return
    try:
        if send_digest(c, current):
            c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('digest_week', ?)", (week,))
            c.commit()
            log(f"weekly summary sent ({week})")
    except Exception as e:            # never let the summary break a run
        log(f"weekly summary failed: {e}")


def sparkline(series, now_price):
    """Small inline SVG trend of the daily cheapest fare. Hover a day for its price."""
    if len(series) < 2:
        return '<div class="trend">Trend line starts after 2 days of checks</div>'
    W, H, P = 200, 40, 5
    ps = [p for _, p in series]
    lo, hi = min(ps), max(ps)
    span = max(hi - lo, 1.0)
    n = len(series)
    xs = [P + (W - 2 * P) * i / (n - 1) for i in range(n)]
    ys = [P + (H - 2 * P) * (1 - (p - lo) / span) for p in ps]
    path = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    step = (W - 2 * P) / (n - 1)
    hits = "".join(
        f'<g class="hit"><rect x="{max(0, x - step / 2):.1f}" y="0" width="{step:.1f}" height="{H}"/>'
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4"/><title>{pretty(d)}: {money(p)} per person</title></g>'
        for (d, p), x, y in zip(series, xs, ys))
    label = (f"Cheapest fare per person over the last {n} days: low {money(lo)}, high {money(hi)}, "
             f"now {money(now_price)}")
    return (f'<svg class="spark" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" aria-label="{label}">'
            f'<path d="{path}"/><circle class="end" cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="4"/>{hits}</svg>'
            f'<div class="trend">{n}-day range {money(lo)}–{money(hi)}</div>')


def meta_get(c, k):
    row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def meta_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, v))


def save_calendar(c, key, stay, rows):
    """Replace one trip length's dates for a city with this run's prices."""
    c.execute("DELETE FROM calendar WHERE dest=? AND CAST(julianday(ret) - julianday(depart) AS INTEGER)=?",
              (key, stay))
    c.executemany("INSERT INTO calendar(dest, depart, ret, price, origin) VALUES (?,?,?,?,?)",
                  [(key, d, r, p, o) for d, r, p, o in rows])


def calendar_rows(c, key):
    """[(depart, return, price, airport)] for every date and length priced recently."""
    return [tuple(r) for r in c.execute(
        "SELECT depart, ret, price, origin FROM calendar WHERE dest=? AND seen >= datetime('now', ?)",
        (key, f"-{FLEX_MAX_AGE_HOURS} hours"))]


def find_climbs(c, current, names):
    """Cities now well above their 14-day low: waiting has stopped paying off, for now."""
    out = []
    for key, (dep, ret, price, origin) in current.items():
        days = c.execute("SELECT COUNT(DISTINCT date(seen)) FROM snapshots WHERE dest=?", (key,)).fetchone()[0]
        if days < NEW_LOW_MIN_DAYS:
            continue
        low = c.execute("""SELECT price, date(seen) FROM snapshots WHERE dest=? AND seen >= datetime('now', '-14 days')
                           ORDER BY price LIMIT 1""", (key,)).fetchone()
        if not low or price - low[0] < max(CLIMB_MIN, CLIMB_PCT * low[0]):
            continue
        last = meta_get(c, f"climb:{key}")
        if last:
            lp, ld = last.split("|")
            recent = date.fromisoformat(ld) > date.today() - timedelta(days=CLIMB_REPEAT_DAYS)
            if recent and price < float(lp) + CLIMB_STEP:
                continue
        name, code = names[key]
        log(f"price climbing: {name} ${price:.0f} pp vs 14-day low ${low[0]:.0f} on {low[1]}")
        out.append(dict(key=key, name=name, price=price, low=low[0], low_day=low[1], depart=dep, ret=ret,
                        origin=origin, link=TRIP_LINKS.get(key) or gflights(origin, code, dep, ret)))
    return out


def send_climbs(c, climbs):
    if len(climbs) == 1:
        d = climbs[0]
        subject = f"📈 {d['name']} is climbing: {money(d['price'])} per person, up {money(d['price'] - d['low'])}"
    else:
        subject = f"📈 {len(climbs)} cities climbing: " + ", ".join(
            f"{d['name']} +{money(d['price'] - d['low'])}" for d in climbs[:4])
    cards, text = [], []
    for d in climbs:
        up = d["price"] - d["low"]
        cards.append(card(escape(d["name"]), [
            f"<b>{money(d['price'])} per person</b> · {money(d['price'] * ADULTS)} for {ADULTS}",
            f"Up {money(up)} ({round(100 * up / d['low'])}%) from {money(d['low'])} on {pretty(d['low_day'])}",
            f"Cheapest now: {pretty(d['depart'])} – {pretty(d['ret'])} ({nights(d['depart'], d['ret'])} nights) from {d['origin']}"],
            d["link"], "#b4232c"))
        text.append(f"{d['name']}: ${d['price']:.0f} pp, up ${up:.0f} from ${d['low']:.0f} on {d['low_day']}. {d['link']}")
    html = f"""<div style="font-family:Helvetica,Arial,sans-serif;max-width:560px;margin:auto;color:#14233a">
<p style="font-size:15px">These cities have risen well above their lowest price of the last 2 weeks. Fares usually climb as the trip gets closer, so if one of these is your pick, waiting may no longer pay off.</p>
{''.join(cards)}<p style="font-size:13px"><a href="{PAGE_URL}">See the trend charts →</a></p></div>"""
    if deliver(subject, "\n\n".join(text) + f"\n\n{PAGE_URL}", html):
        for d in climbs:
            meta_set(c, f"climb:{d['key']}", f"{d['price']:.2f}|{date.today().isoformat()}")
        c.commit()


def open_jaw_search(g, into, home_from, dep, ret):
    """Itineraries home -> `into` on dep, `home_from` -> home on ret, cheapest first:
    [(pp price, airport, ignav_id, party total)]. (1 request)"""
    stops = max(stops_for(g, into), stops_for(g, home_from))
    data = api("/api/fares/search", {"market": "US", "adults": ADULTS, "legs": [
        {"origin": g["origins"][0], "destination": into, "departure_date": dep, "max_stops": stops},
        {"origin": home_from, "destination": g["origins"][0], "departure_date": ret, "max_stops": stops}]})
    skip = set(g.get("exclude", ()))
    out = []
    for it in data.get("itineraries", []):
        legs = it.get("legs") or []
        if not legs or not it.get("price"):
            continue
        first, last = legs[0].get("segments") or [{}], legs[-1].get("segments") or [{}]
        if first[0].get("departure_airport") in skip or last[-1].get("arrival_airport") in skip:
            continue
        out.append((per_person(it["price"]["amount"]), first[0].get("departure_airport") or g["origins"][0],
                    it.get("ignav_id"), it["price"]["amount"]))
    return sorted(out, key=lambda x: x[0])     # cheapest first; airline check happens in check_open_jaws


def mock_open_jaw(combo, dep, rt_price, airport):
    r = random.Random(combo + dep)
    return [(round(rt_price * r.uniform(0.95, 1.3)), airport, None, None)]


def oj_key(combo):
    """History key for a two-city trip in snapshots/lows (kept apart from city codes)."""
    return f"OJ:{combo}"


def log_open_jaw(c, combo, dep, ret, price, origin, seen=None):
    """Keep every two-city price (chart) and its all-time low (Jack, 2026-11-24)."""
    key, seen = oj_key(combo), seen or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("INSERT INTO snapshots(dest, price, depart, origin, seen) VALUES (?,?,?,?,?)",
              (key, price, dep, origin, seen))
    row = c.execute("SELECT price FROM lows WHERE dest=?", (key,)).fetchone()
    if row is None or price < row[0]:
        c.execute("INSERT OR REPLACE INTO lows(dest, price, depart, ret, found, origin) VALUES (?,?,?,?,?,?)",
                  (key, price, dep, ret, seen[:10], origin))


def seed_open_jaw_history(c):
    """One time: start each two-city trip's history from its last saved price."""
    for combo, dep, ret, price, origin, seen in c.execute(
            "SELECT combo, depart, ret, price, origin, seen FROM openjaw").fetchall():
        if not c.execute("SELECT 1 FROM snapshots WHERE dest=? LIMIT 1", (oj_key(combo),)).fetchone():
            log_open_jaw(c, combo, dep, ret, price, origin, seen)
    c.commit()


def check_open_jaws(c, current):
    """Once a day: both directions of each city pair, on the first city's cheapest dates.
    All the searches run in parallel."""
    plan, jobs = [], []
    for gkey, a, b in OPEN_JAW:
        g = next(x for x in GROUPS if x["key"] == gkey)
        for into, home_from in ((a, b), (b, a)):
            combo = f"{gkey}:{into}-{home_from}"
            rt = sorted(calendar_rows(c, rkey(g, into)), key=lambda x: x[2])
            seen_deps = set()
            for dep, ret, price, _ in rt:
                if dep in seen_deps:
                    continue
                seen_deps.add(dep)
                job = (combo, dep, ret)
                jobs.append((job, mock_open_jaw, (combo, dep, price, g["origins"][0] if gkey == HOME else "IAD"))
                            if MOCK else (job, open_jaw_search, (g, into, home_from, dep, ret)))
                if len(seen_deps) == OPEN_JAW_DATES:
                    break
            plan.append((g, gkey, into, home_from, combo))
    results = fetch_all(jobs)
    for g, gkey, into, home_from, combo in plan:
        cands = []                        # (pp, airport, ignav_id, total, dep, ret) across dates
        for (cb, dep, ret), (res, err) in results.items():
            if cb != combo:
                continue
            if err:
                log(f"  two-city {combo} {dep}: {str(err)[:120]}")
                continue
            cands += [(*x, dep, ret) for x in res or []]
        cands.sort(key=lambda x: x[0])
        best, tries = None, 0
        for pp, airport, ignav_id, total, dep, ret in cands:
            if MOCK:
                best = (dep, ret, pp, airport)
                break
            if not ignav_id:
                continue
            tries += 1
            if tries > AIRLINE_CHECK_ITINERARIES * 2:
                break
            offer = airline_offer(ignav_id, total)
            if offer:
                best = (dep, ret, per_person(offer[0]), airport)
                if best[2] > pp + 1:
                    log(f"  two-city {combo}: cheapest ${cands[0][0]:.0f} pp was agency-sold; "
                        f"airline price ${best[2]:.0f} pp")
                break
        if cands and not best:
            log(f"  two-city {combo}: no airline-sold fare in the {tries} cheapest, skipped")
        if best:
            rt_now = current.get(rkey(g, into), (None, None, None))[2]
            c.execute("INSERT OR REPLACE INTO openjaw(combo, depart, ret, price, origin, rt_price, seen) "
                      "VALUES (?,?,?,?,?,?, datetime('now'))", (combo, *best, rt_now))
            log_open_jaw(c, combo, best[0], best[1], best[2], best[3])
            log(f"two-city {combo}: ${best[2]:.0f} pp {best[0]}..{best[1]}"
                + (f" (round trip to {into} ${rt_now:.0f})" if rt_now else ""))
    c.commit()


def trip_link(t, origin, dep, hop_date, ret):
    if len(t["legs"]) == 1:
        return gflights(origin, t["legs"][0][0], dep, ret)
    (a, _, _), (b, _, _) = t["legs"]
    return gflights_tfs([(origin, a, dep), (a, b, hop_date), (b, origin, ret)])


def priced(data):
    return [(d["departure_date"], per_person(d["price"]["amount"])) for d in data.get("dates", [])
            if d.get("status") == "priced" and d.get("price")]


def check_trip(c, t):
    """Cheapest per-person total for a multi-stop trip, or None.
    Returns (depart, return, total, airport, main ticket, hop, hop date)."""
    g = next(x for x in GROUPS if x["key"] == t["group"])
    if len(t["legs"]) == 1:
        return check_round_trip(c, t, g)
    (a, _, n1), (b, _, n2) = t["legs"]
    total = n1 + n2
    lo = max(t["start"], date.today() + timedelta(days=1))
    hi = min(t["end"] - timedelta(days=total), lo + timedelta(days=30))   # 31 dates per request
    if lo > hi:
        return None
    if MOCK:
        r = random.Random(f"{t['key']}{date.today()}")
        rt = sorted(((lo + timedelta(days=i)).isoformat(), round(950 * r.uniform(0.9, 1.25)))
                    for i in range((hi - lo).days + 1))
        hops = {(lo + timedelta(days=i + n1)).isoformat(): round(r.uniform(55, 130))
                for i in range((hi - lo).days + 1)}
    else:
        body = {"market": "US", "adults": ADULTS, "max_stops": stops_for(g, a)}
        rt = priced(api("/api/fares/cheapest-dates", {**body, "origin": g["origins"][0], "destination": a,
                         "stay_days": total, "departure_date_range": {"start": lo.isoformat(), "end": hi.isoformat()}}))
        hops = dict(priced(api("/api/fares/cheapest-dates", {**body, "origin": a, "destination": b,
                    "departure_date_range": {"start": (lo + timedelta(days=n1)).isoformat(),
                                             "end": (hi + timedelta(days=n1)).isoformat()}})))
    best = None
    for dep, _ in sorted(rt, key=lambda x: x[1])[:TRIP_SAMPLE]:
        d0 = date.fromisoformat(dep)
        hop_date, ret = (d0 + timedelta(days=n1)).isoformat(), (d0 + timedelta(days=total)).isoformat()
        if hop_date not in hops:
            continue
        if MOCK:
            main_p, airport = round(dict(rt)[dep] * 1.08), "IAD"
        else:
            try:
                res = open_jaw_search(g, a, b, dep, ret)
            except RuntimeError as e:
                log(f"  {t['key']} {dep}: {str(e)[:120]}")
                continue
            if not res:
                continue
            main_p, airport = res[0][:2]          # (not airline-checked; no 2-stop trip is active)
        tot = main_p + hops[hop_date]
        if best is None or tot < best[2]:
            best = (dep, ret, tot, airport, main_p, hops[hop_date], hop_date)
    if best:
        c.execute("INSERT OR REPLACE INTO trips(key, depart, ret, price, origin, main, hop, hop_date, seen) "
                  "VALUES (?,?,?,?,?,?,?,?, datetime('now'))", (t["key"], *best))
        c.commit()
    return best


def check_round_trip(c, t, g):
    """One-destination trip with its own dates: calendar scan, then the cheapest dates
    rechecked with a full search (drops BWI for DC). Same return shape as check_trip."""
    dest, _, total = t["legs"][0]
    lo = max(t["start"], date.today() + timedelta(days=1))
    hi = min(t["end"] - timedelta(days=total), lo + timedelta(days=30))
    if lo > hi:
        return None
    if MOCK:
        r = random.Random(f"{t['key']}{date.today()}")
        rt = [((lo + timedelta(days=i)).isoformat(), round(t["usual"] * r.uniform(0.85, 1.2)))
              for i in range((hi - lo).days + 1)]
    else:
        rt = priced(api("/api/fares/cheapest-dates", {
            "origin": g["origins"][0], "destination": dest, "stay_days": total, "market": "US",
            "adults": ADULTS, "max_stops": stops_for(g, dest),
            "departure_date_range": {"start": lo.isoformat(), "end": hi.isoformat()}}))
    picks = sorted(rt, key=lambda x: x[1])[:TRIP_SAMPLE_RT]
    best = None
    for dep, cal_price in picks:
        ret = (date.fromisoformat(dep) + timedelta(days=total)).isoformat()
        if MOCK or not g.get("exclude"):
            price, airport = cal_price, ("IAD" if MOCK else g["origins"][0])
        else:
            try:
                its = round_trip(g, g["origins"][0], dest, dep, ret)
            except RuntimeError as e:
                log(f"  {t['key']} {dep}: {str(e)[:120]}")
                continue
            if not its:
                continue
            pick = its[0]
            if per_person(pick["price"]["amount"]) <= t["usual"] * AIRLINE_CHECK_RATIO:
                pick = None                       # big drop: only count it if an airline sells it
                for it in its[:AIRLINE_CHECK_ITINERARIES]:
                    offer = airline_offer(it.get("ignav_id"), it["price"]["amount"])
                    if offer:
                        pick = dict(it, price={**it["price"], "amount": offer[0]})
                        TRIP_LINKS[(t["key"], dep)] = offer[1]
                        break
                if pick is None:
                    log(f"  {t['key']} {dep}: ${per_person(its[0]['price']['amount']):.0f} pp is agency-only, skipped")
                    continue
            price = per_person(pick["price"]["amount"])
            airport = pick["outbound"]["segments"][0].get("departure_airport") or g["origins"][0]
        if best is None or price < best[2]:
            best = (dep, ret, price, airport, price, None, None)
    if best:
        c.execute("INSERT OR REPLACE INTO trips(key, depart, ret, price, origin, main, hop, hop_date, seen) "
                  "VALUES (?,?,?,?,?,?,?,?, datetime('now'))", (t["key"], *best))
        c.commit()
    return best


def trip_rows(c, current, lows):
    rows = []
    for t in TRIPS:
        key = t["key"]
        row = c.execute("SELECT depart, ret, price, origin, main, hop, hop_date FROM trips WHERE key=?", (key,)).fetchone()
        if not row:
            continue
        dep, ret, price, origin, main_p, hop_p, hop_date = row
        cur = key in current
        lp = lows.get(key, (price, dep, ret, date.today().isoformat(), origin))
        low = ('<span class="now"><b>All-time low</b></span>' if price - lp[0] < 1 else
               f'<span class="now">All-time low {money(lp[0])} · {pretty(lp[1])} · found {pretty(lp[3])}</span>')
        if not cur:
            low = '<span class="now">Not checked this time</span>'
        moved = change_words(week_change(c, key, price)) if cur else ""
        if len(t["legs"]) == 1:
            code_html = t["code"]
            stay_txt = f"{nights(dep, ret)} nights"
            detail = "Round trip on one ticket, 2 seats, per person."
        else:
            (a, an, n1), (b, bn, n2) = t["legs"]
            code_html = f"{a}<small>+{b}</small>"
            stay_txt = f"{n1} nights {escape(an)}, {n2} nights {escape(bn)}"
            detail = (f"DC → {escape(an)} and {escape(bn)} → DC on one ticket, {money(main_p)}; plus {escape(an)} → "
                      f"{escape(bn)} on {pretty(hop_date)}, {money(hop_p)} (separate ticket). Per person.")
        rows.append(f"""
      <li class="row">
        <span class="code">{code_html}</span>
        <div class="mid"><div class="city">{escape(t['name'])}</div>
          <div class="dates">From {origin} · {pretty(dep)} – {pretty(ret)} · {stay_txt}</div>
          <div class="trend">{detail}</div>
          <div class="chart">{sparkline(daily(c, key), price)}</div></div>
        <div class="right"><span class="price">{money(price)}</span><span class="pp">per person · {money(price * ADULTS)} for {ADULTS}</span>{low}<span class="now">{moved}</span></div>
        <a class="check" href="{escape(trip_link(t, origin, dep, hop_date, ret))}" target="_blank" rel="noopener">Check this trip on Google Flights</a>
      </li>""")
    if not rows:
        return ""
    return f"""
<section aria-labelledby="trips">
  <div class="head"><h2 id="trips">Other trips <span class="sub">June 2027 · {ADULTS} travelers · checked every run</span></h2></div>
  <ol class="board">{''.join(rows)}
  </ol>
</section>"""


def gflights_tfs(legs):
    """Google Flights multi-city search link. Google ignores multi-city wording in ?q= (it drops to
    its home page), so this builds the encoded `tfs` search it uses itself (Jack, 11-30).
    legs: [(from, to, YYYY-MM-DD)]."""
    def varint(n):
        out = b""
        while True:
            low, n = n & 0x7F, n >> 7
            if not n:
                return out + bytes([low])
            out += bytes([low | 0x80])

    def text(field, s):
        s = s.encode() if isinstance(s, str) else s
        return varint(field << 3 | 2) + varint(len(s)) + s

    def num(field, n):
        return varint(field << 3) + varint(n)
    msg = b"".join(text(3, text(2, d) + text(13, text(2, a)) + text(14, text(2, b))) for a, b, d in legs)
    msg += num(8, 1) * ADULTS + num(9, 1) + num(19, 3)       # adults, economy, multi-city
    return ("https://www.google.com/travel/flights/search?tfs=" +
            base64.urlsafe_b64encode(msg).decode().rstrip("=") + "&hl=en&curr=USD")


def gflights_multi(origin, into, home_from, depart, ret):
    return gflights_tfs([(origin, into, depart), (home_from, origin, ret)])


# Sequential ramp (one hue): darker green = cheaper. Light/dark mode steps, text ink per step.
GRID_LIGHT = ["#e9f5ee", "#c6e7d3", "#8fcdaa", "#4ea77a", "#1f7a4d"]
GRID_DARK = ["#1c3a2c", "#21503a", "#2a6b4b", "#3c8d63", "#5fc38f"]


def date_grid(rows, label):
    """Calendar heatmap: every departure date's cheapest per-person fare (any trip length)."""
    by_day = {}
    for dep, ret, price, origin in rows:
        if dep not in by_day or price < by_day[dep][1]:
            by_day[dep] = (ret, price, origin)
    if not by_day:
        return ""
    prices = sorted(p for _, p, _ in by_day.values())
    cuts = [prices[min(len(prices) - 1, int(len(prices) * q))] for q in (0.2, 0.4, 0.6, 0.8)]

    def step(p):                       # 4 = cheapest fifth ... 0 = priciest fifth
        return 4 - sum(p > x for x in cuts)
    first = date.fromisoformat(min(by_day))
    last = date.fromisoformat(max(by_day))
    d = first - timedelta(days=first.weekday())          # back to Monday
    cells = []
    while d <= last:
        iso = d.isoformat()
        day = f"{d:%b} {d.day}" if (d.day == 1 or d == first) else str(d.day)
        if iso in by_day and d >= first:
            ret, p, o = by_day[iso]
            k = step(p)
            cells.append(f'<span class="cell s{k}" title="{pretty(iso)} · {nights(iso, ret)} nights, back {pretty(ret)} · '
                         f'{money(p)} per person">{day}<b>{money(p)}</b></span>')
        elif first <= d <= last:
            cells.append(f'<span class="cell none" title="{pretty(iso)}: no price">{day}<b>–</b></span>')
        else:
            cells.append('<span class="cell pad"></span>')
        d += timedelta(days=1)
    head = "".join(f"<span>{x}</span>" for x in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))
    legend = ('<span class="legend">cheaper ' + "".join(f'<i class="s{k}"></i>' for k in (4, 3, 2, 1, 0))
              + ' pricier</span>')
    return (f'<details class="grid"><summary>Every departure date ({label})</summary>'
            f'<div class="cal"><div class="wk">{head}</div><div class="days">{"".join(cells)}</div></div>'
            f'<p class="gnote">Cheapest {STAY_LABEL}-night trip leaving each day, per person; hover a day for the '
            f'trip length and return date. {legend}</p></details>')


def open_jaw_rows(c, g, current):
    rows = []
    for gkey, a, b in OPEN_JAW:
        if gkey != g["key"]:
            continue
        cities = {code: city for code, city, _ in g["dests"]}
        for into, home_from in ((a, b), (b, a)):
            row = c.execute("SELECT depart, ret, price, origin, seen FROM openjaw WHERE combo=?"
                            + ("" if CITIES_PAUSED else " AND seen >= datetime('now', '-3 days')"),   # paused: keep last
                            (f"{gkey}:{into}-{home_from}",)).fetchone()
            if not row:
                continue
            dep, ret, price, origin, seen = row
            rt_in = current.get(rkey(g, into), (None, None, None))[2]
            rt_out = current.get(rkey(g, home_from), (None, None, None))[2]
            vs = []
            if rt_in:
                vs.append(f"{money(abs(price - rt_in))} {'more' if price >= rt_in else 'less'} than a round trip to {cities[into]}"
                          if abs(price - rt_in) >= 5 else f"about the same as a round trip to {cities[into]}")
            if rt_out:
                vs.append(f"{cities[home_from]} round trip is {money(rt_out)}")
            hop = ("a short flight" if "DUB" in (into, home_from)       # Ireland: sea in the way
                   else "train, bus or a cheap regional flight")
            key = oj_key(f"{gkey}:{into}-{home_from}")
            lrow = c.execute("SELECT price, depart, found FROM lows WHERE dest=?", (key,)).fetchone()
            if not lrow or price - lrow[0] < 1:
                low = '<span class="now"><b>All-time low</b></span>'
            else:
                low = f'<span class="now">All-time low {money(lrow[0])} · {pretty(lrow[1])} · found {pretty(lrow[2])}</span>'
            moved = change_words(week_change(c, key, price))
            rows.append((price, f"""
      <li class="row">
        <span class="code">{into}<small>→{home_from}</small></span>
        <div class="mid"><div class="city">Into {escape(cities[into])}, home from {escape(cities[home_from])}</div>
          <div class="dates">From {origin} · {pretty(dep)} – {pretty(ret)} · {nights(dep, ret)} nights</div>
          <div class="trend">{escape(' · '.join(vs))}. Getting from {escape(cities[into])} to {escape(cities[home_from])} is on you ({hop}).</div>
          <div class="chart">{sparkline(daily(c, key), price)}</div></div>
        <div class="right"><span class="price">{money(price)}</span><span class="pp">per person · {money(price * ADULTS)} for {ADULTS}</span>{low}<span class="now">{moved}</span></div>
        <a class="check" href="{escape(gflights_multi(origin, into, home_from, dep, ret))}" target="_blank" rel="noopener">Check this trip on Google Flights</a>
      </li>"""))
    return "".join(r[1] for r in sorted(rows, key=lambda r: r[0]))


# ---------------------------------------------------------------- web page
SITE = Path(os.environ.get("SITE_DIR", "site"))


def money(x):
    return f"${x:,.0f}"


def drop_agency_history(c):
    """One time (11-30): before the airline-only check, agency fares got into the history
    (Dublin $326/$452 pp). Drop city prices past the Great-deal line, which no airline fare
    has hit, and restart two-city history, since every two-city price was unchecked."""
    if meta_get(c, "agency_cleanup") == "1":
        return False
    for g in GROUPS:
        for code, _, seed in g["dests"]:
            key, floor = rkey(g, code), seed * g.get("great", GREAT)
            n = c.execute("DELETE FROM snapshots WHERE dest=? AND price < ?", (key, floor)).rowcount
            low = c.execute("SELECT price FROM lows WHERE dest=?", (key,)).fetchone()
            if not n and not (low and low[0] < floor):
                continue
            c.execute("DELETE FROM lows WHERE dest=?", (key,))
            best = c.execute("SELECT price, depart, origin, seen FROM snapshots WHERE dest=? "
                             "ORDER BY price LIMIT 1", (key,)).fetchone()
            if best:
                ret = (date.fromisoformat(best[1]) + timedelta(days=STAY_DAYS)).isoformat()
                c.execute("INSERT INTO lows(dest, price, depart, ret, found, origin) VALUES (?,?,?,?,?,?)",
                          (key, best[0], best[1], ret, best[3][:10], best[2]))
            log(f"cleanup: {key} dropped {n} agency-looking price(s) under ${floor:.0f}"
                + (f"; all-time low now ${best[0]:.0f}" if best else ""))
    for combo in OPEN_JAW_COMBOS:
        for table, col in (("snapshots", "dest"), ("lows", "dest")):
            c.execute(f"DELETE FROM {table} WHERE {col}=?", (oj_key(combo),))
        c.execute("DELETE FROM openjaw WHERE combo=?", (combo,))
    meta_set(c, "agency_cleanup", "1")
    c.commit()
    log("cleanup: two-city history restarted (airline-sold prices only from now on)")
    return True


def marked_up_copy(c, current):
    """In-memory copy of the price db with PAGE_MARKUP applied, for building the page only.
    A two-city trip touching a marked-up city is raised once (the larger factor), not per city."""
    m = sqlite3.connect(":memory:")
    c.backup(m)
    cur = dict(current)
    for g in GROUPS:
        for code, f in PAGE_MARKUP.items():
            k = rkey(g, code)
            for table in ("snapshots", "lows", "calendar"):
                m.execute(f"UPDATE {table} SET price = price * ? WHERE dest = ?", (f, k))
            if k in cur:
                d, r, p, o = cur[k]
                cur[k] = (d, r, p * f, o)
    for combo in OPEN_JAW_COMBOS:
        f = max([PAGE_MARKUP[x] for x in combo.split(":")[1].split("-") if x in PAGE_MARKUP], default=1)
        if f != 1:
            for table in ("snapshots", "lows"):
                m.execute(f"UPDATE {table} SET price = price * ? WHERE dest = ?", (f, oj_key(combo)))
            m.execute("UPDATE openjaw SET price = price * ? WHERE combo = ?", (f, combo))
    m.commit()
    return m, cur


def build_site(c, current):
    """Write site/index.html: lowest fare ever found per city, plus today's cheapest.
    The lowest-ever record is kept in its own table so it survives price-history cleanup."""
    today = datetime.now(timezone.utc)
    for key, (dep, ret, price, origin) in current.items():
        row = c.execute("SELECT price FROM lows WHERE dest=?", (key,)).fetchone()
        if row is None or price < row[0]:
            c.execute("INSERT OR REPLACE INTO lows(dest, price, depart, ret, found, origin) VALUES (?,?,?,?,?,?)",
                      (key, price, dep, ret, today.date().isoformat(), origin))
    c.commit()
    seed_open_jaw_history(c)
    lows = {r[0]: r[1:] for r in c.execute("SELECT dest, price, depart, ret, found, origin FROM lows")}
    paused = {}                           # key -> when it was last checked (cities are paused)
    if CITIES_PAUSED:
        current = dict(current)           # page only; alerts/lows use the real one
        for g in GROUPS:
            for code, _, _ in g["dests"]:
                key = rkey(g, code)
                row = c.execute("SELECT price, depart, origin, seen FROM snapshots WHERE dest=? "
                                "ORDER BY seen DESC LIMIT 1", (key,)).fetchone()
                if not row or key in current:
                    continue
                r2 = c.execute("SELECT ret FROM calendar WHERE dest=? AND depart=? ORDER BY price LIMIT 1",
                               (key, row[1])).fetchone()
                ret = r2[0] if r2 else (date.fromisoformat(row[1]) + timedelta(days=STAY_DAYS)).isoformat()
                current[key] = (row[1], ret, row[0], row[2])
                paused[key] = row[3]

    try:
        from zoneinfo import ZoneInfo
        stamp = today.astimezone(ZoneInfo("America/Denver")).strftime("%a %b %-d, %-I:%M %p MT")
    except Exception:
        stamp = today.strftime("%a %b %d, %H:%M UTC")
    updated_ms = int(today.timestamp() * 1000)
    start, end = departure_window(STAYS[-1])[0], departure_window(STAYS[0])[1]

    sections = []
    for g in GROUPS:
        names = {rkey(g, d[0]): (d[0], d[1]) for d in g["dests"]}
        order = sorted((k for k in names if k in lows),
                       key=lambda k: current[k][2] if k in current else lows[k][0])
        rows = []
        for key in order:
            code, name = names[key]
            lp, ldep, lret, found, lorig = lows[key]
            cur = current.get(key)
            if cur:                       # big number = today's cheapest fare
                dep, ret, price, origin = cur
                low = ('<span class="now"><b>All-time low</b></span>' if price - lp < 1 else
                       f'<span class="now">All-time low {money(lp)} · {pretty(ldep)} · found {pretty(found)}</span>')
                if key in paused:
                    low += f'<span class="now">Checks paused · last checked {pretty(paused[key][:10])}</span>'
            else:                         # city failed this check: fall back to the record
                dep, ret, price, origin = ldep, lret, lp, lorig or g["origins"][0]
                low = '<span class="now">All-time low · not checked this time</span>'
            via = f"From {origin} · " if g["key"] != HOME else ""
            moved = change_words(week_change(c, key, price)) if cur else ""
            trend = sparkline(daily(c, key), price)
            rows.append(f"""
      <li class="row">
        <span class="code">{code}</span>
        <div class="mid"><div class="city">{escape(name)}</div>
          <div class="dates">{via}{pretty(dep)} – {pretty(ret)} · {nights(dep, ret)} nights</div>
          <div class="chart">{trend}</div></div>
        <div class="right"><span class="price">{money(price)}</span><span class="pp">per person · {money(price * ADULTS)} for {ADULTS}</span>{low}<span class="now">{moved}</span></div>
        <a class="check" href="{escape(gflights(origin, code, dep, ret))}" target="_blank" rel="noopener">Check this fare on Google Flights</a>
        {date_grid(calendar_rows(c, key), "scan prices, may include BWI" if g.get("exclude") else "round trip")}
      </li>""")
        if not rows:
            continue
        oj = open_jaw_rows(c, g, current)
        hid = g["key"].lower()
        sections.append(f"""
<section aria-labelledby="{hid}">
  <div class="head"><h2 id="{hid}">From {escape(g['label'])} <span class="sub">{escape(g['short'])} · {escape(stops_label(g))}</span></h2></div>
  <ol class="board">{''.join(rows)}
  </ol>
  {f'<h3 class="ojh">Two-city trips from {escape(g["label"])}</h3><ol class="board">{oj}</ol>' if oj else ''}
</section>""")

    sections.append(trip_rows(c, current, lows))
    html = PAGE.format(
        stay=STAY_LABEL, start=pretty(start.isoformat()), end=pretty(end.isoformat()),
        home_by=pretty(TRIP_END.isoformat()), stamp=stamp, sections="".join(sections),
        hours="4 times a day", adults=ADULTS, updated_ms=updated_ms, stale_hours=STALE_HOURS)
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "index.html").write_text(html, encoding="utf-8")
    log(f"page written to {SITE / 'index.html'}")


def gflights(origin, dest, depart, ret):
    return ("https://www.google.com/travel/flights?q=" +
            quote(f"Flights from {origin} to {dest} on {depart} returning {ret} for {ADULTS} adults"))


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wasatch Fares</title>
<meta name="robots" content="noindex">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&family=DM+Sans:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root {{ --bg:#faf6ef; --surface:#fff; --line:#e7e1d6; --ink:#14233a; --ink-2:#3a4b63; --muted:#6b7280;
  --band:#14233a; --band-ink:#faf6ef; --band-muted:#c9d1dc; --gold:#e9a23b; --gold-ink:#8a5300;
  --good:#1f7a4d; --serif:"Fraunces",Georgia,serif; --sans:"DM Sans",system-ui,-apple-system,"Segoe UI",sans-serif; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0f1828; --surface:#172338; --line:#26344c; --ink:#eef1f5;
  --ink-2:#c3ccd8; --muted:#93a0b2; --band:#0a1220; --band-muted:#a9b4c3; --gold:#f0b14f; --gold-ink:#f5c77d;
  --good:#5fc38f; color-scheme:dark; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); font-family:var(--sans); line-height:1.55; -webkit-font-smoothing:antialiased; }}
.wrap {{ max-width:880px; margin:0 auto; padding-left:max(16px,env(safe-area-inset-left,0px)); padding-right:max(16px,env(safe-area-inset-right,0px)); }}
h1,h2 {{ font-family:var(--serif); line-height:1.1; letter-spacing:-.01em; margin:0; text-wrap:balance; }}
a {{ color:inherit; }} a:focus-visible {{ outline:2px solid var(--gold); outline-offset:3px; }}
.band {{ background:var(--band); color:var(--band-ink); }}
.band .wrap {{ padding-block:22px 40px; display:grid; gap:28px; }}
.logo {{ display:inline-flex; align-items:center; gap:10px; font-family:var(--serif); font-weight:700; font-size:1.2rem; }}
.eyebrow {{ text-transform:uppercase; letter-spacing:.12em; font-size:.75rem; font-weight:700; color:var(--gold); margin:0 0 10px; }}
h1 {{ font-size:clamp(2rem,5.5vw,3.1rem); }} h1 em {{ font-style:italic; color:var(--gold); }}
.lede {{ color:var(--band-muted); max-width:36em; margin:14px 0 0; font-size:1.05rem; }}
.facts {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:18px; }}
.fact {{ border:1px solid rgba(250,246,239,.25); border-radius:999px; padding:5px 13px; font-size:.88rem; }}
main .wrap {{ padding-block:32px 48px; display:grid; gap:36px; }}
.head {{ display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:8px 20px; }}
h2 {{ font-size:1.6rem; }}
section h2 {{ font-size:1.25rem; }}
.sub {{ font-family:var(--sans); font-size:.85rem; font-weight:500; color:var(--muted); letter-spacing:0; margin-left:6px; }}.stamp {{ color:var(--muted); font-size:.9rem; font-variant-numeric:tabular-nums; }}
.board {{ list-style:none; margin:14px 0 0; padding:0; background:var(--surface); border:1px solid var(--line); border-radius:14px; overflow:hidden; }}
.row {{ display:grid; grid-template-columns:64px minmax(0,1fr) auto; gap:4px 18px; align-items:center; padding:18px 20px; border-top:1px solid var(--line); }}
.row:first-child {{ border-top:0; }}
.mid {{ min-width:0; }}
.code {{ font-family:var(--serif); font-weight:700; font-size:1.3rem; letter-spacing:.04em; color:var(--gold-ink); }}
.city {{ font-weight:700; font-size:1.1rem; }}
.dates {{ color:var(--ink-2); font-size:.92rem; }}
.right {{ text-align:right; display:grid; justify-items:end; gap:4px; }}
.price {{ font-family:var(--serif); font-weight:700; font-size:1.8rem; line-height:1; font-variant-numeric:tabular-nums; }}
.now {{ font-size:.84rem; color:var(--muted); font-variant-numeric:tabular-nums; white-space:nowrap; }}
.now b {{ color:var(--good); }}
.check {{ grid-column:2/4; font-size:.88rem; font-weight:500; color:var(--ink-2); text-decoration:underline; text-decoration-color:var(--line); text-underline-offset:3px; justify-self:start; }}
.check:hover {{ text-decoration-color:var(--gold); }}
@media (max-width:520px) {{ .row {{ grid-template-columns:48px minmax(0,1fr) auto; padding:16px; gap:4px 12px; }}
  .code {{ font-size:1.05rem; }} .price {{ font-size:1.45rem; }} .now {{ white-space:normal; }} }}
.note {{ color:var(--muted); font-size:.88rem; margin:12px 0 0; max-width:60em; }}
.pp {{ font-size:.84rem; color:var(--ink-2); font-variant-numeric:tabular-nums; white-space:nowrap; }}
.chart {{ margin-top:8px; }}
.spark {{ display:block; max-width:100%; height:auto; overflow:visible; }}
.spark path {{ fill:none; stroke:var(--ink-2); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }}
.spark .end {{ fill:var(--gold); stroke:var(--surface); stroke-width:2; }}
.spark .hit rect {{ fill:transparent; }}
.spark .hit circle {{ fill:var(--ink); stroke:var(--surface); stroke-width:2; opacity:0; }}
.spark .hit:hover circle {{ opacity:1; }}
.code small {{ display:block; font-size:.7rem; letter-spacing:.02em; color:var(--muted); }}
.ojh {{ font-family:var(--serif); font-size:1.05rem; margin:22px 0 0; }}
.grid {{ grid-column:1/-1; margin-top:6px; }}
.grid summary {{ cursor:pointer; font-size:.88rem; font-weight:500; color:var(--ink-2); }}
.cal {{ margin-top:10px; max-width:560px; }}
.wk, .days {{ display:grid; grid-template-columns:repeat(7,minmax(0,1fr)); gap:2px; }}
.wk span {{ font-size:.72rem; color:var(--muted); text-align:center; padding-bottom:2px; }}
.cell {{ border-radius:4px; padding:4px 2px; text-align:center; font-size:.68rem; line-height:1.2; color:#14233a; min-height:38px; }}
.cell b {{ display:block; font-size:.78rem; font-variant-numeric:tabular-nums; }}
.cell.pad {{ background:transparent; }}
.cell.none {{ background:var(--line); color:var(--muted); }}
.s0 {{ background:#e9f5ee; }} .s1 {{ background:#c6e7d3; }} .s2 {{ background:#8fcdaa; }}
.s3 {{ background:#4ea77a; color:#fff; }} .s4 {{ background:#1f7a4d; color:#fff; }}
@media (prefers-color-scheme: dark) {{ .s0 {{ background:#1c3a2c; color:#eef1f5; }} .s1 {{ background:#21503a; color:#eef1f5; }}
  .s2 {{ background:#2a6b4b; color:#eef1f5; }} .s3 {{ background:#3c8d63; color:#0f1828; }} .s4 {{ background:#5fc38f; color:#0f1828; }} }}
.gnote {{ font-size:.78rem; color:var(--muted); margin:8px 0 0; }}
.legend {{ white-space:nowrap; margin-left:6px; }}
.legend i {{ display:inline-block; width:14px; height:10px; border-radius:2px; vertical-align:-1px; margin:0 1px; }}
.trend {{ font-size:.8rem; color:var(--muted); font-variant-numeric:tabular-nums; margin-top:2px; }}
.stale {{ background:#fff4e0; color:#6b3d00; border:1px solid #f0c27a; border-radius:10px; padding:12px 16px; font-weight:500; }}
@media (prefers-color-scheme: dark) {{ .stale {{ background:#3a2a10; color:#f5d9a8; border-color:#7a5a20; }} }}
footer {{ border-top:1px solid var(--line); }}
footer .wrap {{ padding-block:20px 28px; color:var(--muted); font-size:.84rem; }}
</style></head>
<body>
<header class="band"><div class="wrap">
  <div class="logo"><svg viewBox="0 0 32 32" width="26" height="26" aria-hidden="true"><path d="M2 24 L11 11 L16 18 L21 9 L30 24 Z" fill="#e9a23b"/><path d="M21 9 L24 14 L19 14 Z" fill="#faf6ef"/></svg>Wasatch Fares</div>
  <div>
    <p class="eyebrow">Spring 2027 trip watch</p>
    <h1>{stay} days away, <em>somewhere far</em>, this May or June.</h1>
    <p class="lede">Round-trip fares from Salt Lake City and from Washington, DC, for {adults} travelers, checked {hours} ({stay}-night trips; 9, 11 and 12 nights once a day). This page shows today's cheapest fare for each city, next to the lowest ever found, and updates after every check.</p>
    <div class="facts"><span class="fact">SLC or DCA/IAD departures</span><span class="fact">{stay} nights</span>
      <span class="fact">Leave {start} – {end}</span><span class="fact">Home by {home_by}</span></div>
  </div>
</div></header>
<main><div class="wrap">
  <div id="stale" class="stale" role="status" hidden></div>
  <div class="head"><h2>Current prices</h2><span class="stamp">Last checked {stamp}</span></div>
  {sections}
  <p class="note">Each big number is the cheapest {stay}-night round trip for that city, per person, with {adults} seats on the same flights: economy, taxes included. The line under each city is its cheapest fare each day; hover it for that day's price. For Washington it's the cheapest date from Reagan (DCA) or Dulles (IAD), never BWI, checked with a full fare search. Below it is the lowest fare seen since tracking started, with its departure date and the day it was found.</p>
</div></main>
<footer><div class="wrap">Prices are what Ignav reported at the time of each check. Confirm on the booking site before you buy.</div></footer>
<script>(function(){{var h=(Date.now()-{updated_ms})/36e5;if(h>{stale_hours}){{var e=document.getElementById("stale");
e.textContent="Heads up: these prices are "+Math.floor(h)+" hours old. The last few checks may have failed, so prices could be out of date.";e.hidden=false;}}}})();</script>
</body></html>
"""


# ---------------------------------------------------------------- main
def find_new_lows(c, current, skip, names):
    """Cities whose price now beats their all-time low by NEW_LOW_MIN per person.
    Waits for NEW_LOW_MIN_DAYS of checks so early runs don't email a 'new low' every time."""
    lows = {r[0]: r[1] for r in c.execute("SELECT dest, price FROM lows")}
    out = []
    for key, (dep, ret, price, origin) in current.items():
        prev = lows.get(key)
        days = c.execute("SELECT COUNT(DISTINCT date(seen)) FROM snapshots WHERE dest=?", (key,)).fetchone()[0]
        if key in skip or prev is None or days < NEW_LOW_MIN_DAYS or price > prev - NEW_LOW_MIN:
            continue
        name, code = names[key]
        log(f"new all-time low: {name} ${price:.0f} pp (was ${prev:.0f})")
        out.append(dict(name=name, price=price, prev=prev, depart=dep, ret=ret, origin=origin,
                        link=TRIP_LINKS.get(key) or gflights(origin, code, dep, ret)))
    return out


def main():
    if not MOCK and not API_KEY:
        sys.exit("Set IGNAV_API_KEY (or MOCK=1 to test).")
    if not MOCK and not price_guard.allowed(DB.parent):
        log("Ignav price check failed, so no fares were checked this run (see price guard line above)")
        return
    c = db()
    found, errors, current = [], 0, {}
    start, end = departure_window(STAY_DAYS)
    if start > end:
        log(f"travel window {TRIP_START} to {TRIP_END} has passed; nothing to check")
        return
    today_mt = mountain_now().date().isoformat()
    cleaned = not MOCK and not TEST_DIGEST and drop_agency_history(c)
    flex = cleaned or meta_get(c, "flex_day") != today_mt   # first run of the day: all trip lengths
    run_stays = STAYS if flex else [STAY_DAYS]
    log(f"{'/'.join(map(str, run_stays))}-night trips{' (daily all-lengths check)' if flex else ''}, "
        f"window {pretty(TRIP_START.isoformat())} to {pretty(TRIP_END.isoformat())}, {stops_label()}")
    routes = [] if CITIES_PAUSED else [(g, d) for g in GROUPS for d in g["dests"]]
    names = {rkey(g, d[0]): (d[1] if g["key"] == HOME else f"{d[1]} from DC", d[0]) for g, d in routes}
    cal = fetch_all([((rkey(g, code), stay), cheapest_dates, (g, code, seed, stay))
                     for g, (code, city, seed) in routes for stay in run_stays
                     if departure_window(stay)[0] <= departure_window(stay)[1]])
    for g, (code, city, seed) in routes:
        key = rkey(g, code)
        name = names[key][0]
        fresh, failed = [], 0
        for stay in run_stays:
            if (key, stay) not in cal:
                continue
            rows, err = cal[(key, stay)]
            if err:
                log(f"{g['short']}-{code} {stay}n: failed: {err}")
                failed += 1
                continue
            save_calendar(c, key, stay, rows)
            fresh += rows
        if failed == len(run_stays):
            errors += 1
            continue
        c.executemany("INSERT INTO prices(origin, dest, depart, ret, price) VALUES (?,?,?,?,?)",
                      [(g["key"], code, d, r, p) for d, r, p, _ in fresh])
        c.commit()
        dates = calendar_rows(c, key)        # this run's prices + today's other trip lengths
        if not dates:
            log(f"{g['short']}-{code}: no prices returned")
            continue
        best_it = None
        if g.get("exclude"):
            try:
                v, best_it = verify(g, code, dates)
            except Exception as e:
                log(f"{g['short']}-{code}: repricing failed: {e}")
                errors += 1
                continue
            if v is None:
                log(f"{g['short']}-{code}: only {'/'.join(g['exclude'])} fares on the cheapest date, skipping")
                continue
            dates = [v]
        cheapest = min(dates, key=lambda x: x[2])
        book_url = None
        if not MOCK and cheapest[2] <= seed * AIRLINE_CHECK_RATIO:
            try:
                ok = airline_round_trip(g, code, dates)
            except Exception as e:
                log(f"{g['short']}-{code}: airline check failed: {e}")
                errors += 1
                continue
            if ok is None:
                log(f"{g['short']}-{code}: ${cheapest[2]:.0f} pp is only sold by agencies; no airline fare "
                    f"on the {AIRLINE_CHECK_DATES} cheapest dates, so no price this run")
                continue
            row, best_it, book_url, seller = ok
            if row[2] > cheapest[2] + 1:
                log(f"{g['short']}-{code}: ${cheapest[2]:.0f} pp was agency-sold; {seller} sells "
                    f"{pretty(row[0])} for ${row[2]:.0f} pp")
            cheapest = row
            dates = [d for d in dates if d[2] >= row[2]] + [row]   # cheaper dates were agency-only
        current[key] = cheapest
        if g.get("fixed_normal"):
            dep, ret, price, origin = current[key]
            ratio, normal, trusted = price / seed, seed, True
        else:
            ratio, dep, ret, price, origin, normal, trusted = best_deal(c, g["key"], code, seed, dates)
        tier = "Scorching deal" if ratio <= SCORCHING else "Great deal" if ratio <= g.get("great", GREAT) else None
        log(f"{origin}-{code} {city:13} {pretty(dep):10} {nights(dep, ret):>2}n ${price:>5.0f}  normal ~${normal:>5.0f}{'' if trusted else '*'} "
            f"{round(100 * (1 - ratio)):>3}% off  {tier or ''}")
        if not tier:
            continue
        prev = c.execute("SELECT MIN(price) FROM alerts WHERE dest=? AND sent >= datetime('now', ?)",
                         (key, f"-{REALERT_DAYS} days")).fetchone()[0]
        if prev is not None and price > prev * 0.9:
            log(f"  already alerted at ${prev:.0f} recently, skipping")
            continue
        airline, stops, link = flight_details(g, origin, code, dep, ret, best_it, book_url)
        others = sorted([x for x in dates if x[2] <= price * 1.08 and x[0] != dep])[:8]
        found.append(dict(key=key, dest=code, origin=origin, name=name, price=price, normal=round(normal),
                          tier=tier, pct=round(100 * (1 - ratio)), depart=dep, ret=ret, airline=airline,
                          stops=stops, link=link, others=others, trusted=trusted))

    for t in TRIPS:
        key = t["key"]
        try:
            res = check_trip(c, t)
        except Exception as e:            # bonus feature; never block the rest
            log(f"{t['name']}: failed: {e}")
            continue
        if not res:
            log(f"{t['name']}: no price this time")
            continue
        dep, ret, price, origin, main_p, hop_p, hop_date = res
        current[key] = (dep, ret, price, origin)
        names[key] = (t["name"], t["code"])
        TRIP_LINKS[key] = link = TRIP_LINKS.get((key, dep)) or trip_link(t, origin, dep, hop_date, ret)
        ratio = price / t["usual"]
        tier = "Scorching deal" if ratio <= SCORCHING else "Great deal" if ratio <= GREAT_TRIP else None
        how = f"(ticket ${main_p:.0f} + hop ${hop_p:.0f} on {hop_date})" if hop_p else f"{nights(dep, ret)}n round trip"
        dest_label = f"{t['code']}+{t['code2']}" if t["code2"] else t["code"]
        log(f"{origin}-{dest_label} {pretty(dep):10} ${price:>5.0f} pp {how}  normal ~${t['usual']}  "
            f"{round(100 * (1 - ratio)):>3}% off  {tier or ''}")
        if not tier:
            continue
        prev = c.execute("SELECT MIN(price) FROM alerts WHERE dest=? AND sent >= datetime('now', ?)",
                         (key, f"-{REALERT_DAYS} days")).fetchone()[0]
        if prev is not None and price > prev * 0.9:
            log(f"  already alerted at ${prev:.0f} recently, skipping")
            continue
        found.append(dict(key=key, dest=dest_label, origin=origin, name=t["name"], price=price,
                          normal=t["usual"], tier=tier, pct=round(100 * (1 - ratio)), depart=dep, ret=ret,
                          airline=None, stops=None, link=link, others=[], trusted=True))

    c.executemany("INSERT INTO snapshots(dest, price, depart, origin) VALUES (?,?,?,?)",
                  [(k, v[2], v[0], v[3]) for k, v in current.items()])
    c.commit()
    if flex and not CITIES_PAUSED:
        try:
            check_open_jaws(c, current)
        except Exception as e:            # bonus feature; never block the rest
            log(f"two-city check failed: {e}")
        meta_set(c, "flex_day", today_mt)
        c.commit()
    if TEST_DIGEST:
        log(f"TEST_DIGEST: skipping {len(found)} deal email(s) and new-low checks; sending the summary only")
        if not send_digest(c, current):
            log("no prices, so no summary")
        c.close()
        return
    new_lows = find_new_lows(c, current, {d["key"] for d in found}, names)
    climbs = find_climbs(c, current, names)

    try:
        build_site(c, current)
        if PAGE_MARKUP:                   # rebuild the page from a marked-up copy (real db untouched)
            m, shown = marked_up_copy(c, current)
            build_site(m, shown)
            m.close()
    except Exception as e:            # the page is a bonus; never block alerts
        log(f"page build failed: {e}")

    if found:
        found.sort(key=lambda d: -d["pct"])
        if send_email(found):
            c.executemany("INSERT INTO alerts(dest, price) VALUES (?,?)", [(d["key"], d["price"]) for d in found])
    else:
        log("no new deals")
    if new_lows:
        try:
            send_new_lows(new_lows)
        except Exception as e:
            log(f"new-low email failed: {e}")
    if climbs:
        try:
            send_climbs(c, climbs)
        except Exception as e:
            log(f"climbing email failed: {e}")
    maybe_digest(c, current)
    c.execute("DELETE FROM prices WHERE seen < datetime('now', ?)", (f"-{HISTORY_DAYS} days",))
    c.commit()
    c.close()
    if routes and errors == len(routes):
        sys.exit("every route failed")


if __name__ == "__main__":
    main()
