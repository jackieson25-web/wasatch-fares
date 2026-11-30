"""Look inside one fare: the actual flights and every seller's price (Jack, 11-30).

Manual only (Actions > Inspect a trip). 1 search + up to 3 booking-link lookups (~$0.01).
Example legs: "SLC-WAW-2027-05-09,DUB-SLC-2027-05-20"  (one leg = round trip leg pair not needed)
"""
import os
import sys
import tempfile

import price_guard
from watch import ADULTS, api, per_person

legs = []
for part in os.environ["LEGS"].split(","):
    o, d, *ymd = part.strip().split("-")
    legs.append({"origin": o, "destination": d, "departure_date": "-".join(ymd),
                 "max_stops": int(os.environ.get("STOPS") or 1)})
if not price_guard.allowed(tempfile.mkdtemp(), notify=False):
    sys.exit("Ignav price check failed; nothing looked up")

data = api("/api/fares/search", {"market": "US", "adults": ADULTS, "legs": legs})
its = sorted(data.get("itineraries", []), key=lambda i: i["price"]["amount"])
print(f"{len(its)} itineraries for {ADULTS} adults; cheapest first\n")
for n, it in enumerate(its[:5], 1):
    print(f"#{n}  ${per_person(it['price']['amount']):.0f} pp  (${it['price']['amount']:.0f} total, {it['price'].get('status')})")
    for leg in it.get("legs", []):
        for s in leg.get("segments", []):
            print(f"     {s.get('marketing_carrier_code')}{s.get('flight_number')}  {s.get('departure_airport')} "
                  f"{s.get('departure_time_local', '')[:16]} -> {s.get('arrival_airport')} "
                  f"{s.get('arrival_time_local', '')[:16]}  {s.get('operating_carrier_name') or ''}")
    if n <= 3 and it.get("ignav_id"):
        try:
            bl = api("/api/fares/booking-links", {"ignav_id": it["ignav_id"]})
        except RuntimeError as e:
            print(f"     booking links: {e}")
            continue
        for opt in bl.get("booking_options", []):
            print(f"     sold for legs {opt.get('leg_indexes', opt.get('legs'))}:")
            for l in opt.get("links", []):
                p = (l.get("price") or {})
                print(f"       {l.get('provider_type') or '?':11} {l.get('provider_name'):22} "
                      f"${p.get('amount', 0):.0f} ({p.get('status', '')})  {l.get('fare_name') or ''}  "
                      f"{(l.get('url') or '')[:60]}")
    print()
