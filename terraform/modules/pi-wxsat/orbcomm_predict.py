#!/usr/bin/env python3
"""Seed ORBCOMM OG2 TLEs into SatDump's TLE file and predict OG2 passes over the
QTH. TLEs from tle.ivanstanojevic.me (celestrak is IP-banned here). OG1 is
retired — OG2 only (FM103-FM119 = NORAD 40086-40091, 41179-41189).

Run standalone: seeds ~/.config/satdump/satdump_tles.txt (preserving non-ORBCOMM
blocks) + writes /run/wxsat/orbcomm_passes.json + prints the upcoming schedule.
"""
import json, os, sys
from datetime import datetime, timedelta, timezone
import requests
from pyorbital.orbital import Orbital

LAT = float(os.environ.get("LAT", "37.31"))
LON = float(os.environ.get("LON", "-89.55"))
ALT = float(os.environ.get("ALT_KM", "0.12"))
MIN_ELEV = float(os.environ.get("ORBCOMM_MIN_ELEV", "25"))
HOURS = int(os.environ.get("ORBCOMM_HOURS", "24"))
SDTLE = os.path.expanduser("~/.config/satdump/satdump_tles.txt")
PASSES = os.environ.get("ORBCOMM_PASSES_PATH", os.path.expanduser("~/orbcomm_passes.json"))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) satdump-tle/1.0"}
CDT = timezone(timedelta(hours=-5))

def is_og2(nid):
    return 40086 <= nid <= 40091 or 41179 <= nid <= 41189

def fetch_og2():
    s = requests.Session(); s.headers.update(UA)
    r = s.get("https://tle.ivanstanojevic.me/api/tle/",
              params={"search": "orbcomm", "page-size": 100}, timeout=25)
    out = []
    for m in r.json().get("member", []):
        nid = int(m["satelliteId"])
        if is_og2(nid) and m.get("line1") and m.get("line2"):
            out.append({"norad": nid, "name": m["name"].strip(),
                        "line1": m["line1"].strip(), "line2": m["line2"].strip()})
    return sorted(out, key=lambda x: x["norad"])

def seed_satdump(og2):
    blocks = []
    if os.path.exists(SDTLE):
        L = [x.rstrip("\n") for x in open(SDTLE)]
        i = 0
        while i + 2 < len(L) + 1 and i < len(L):
            name = L[i]
            if i + 2 < len(L) and not name.upper().startswith("ORBCOMM"):
                blocks.append((name, L[i+1], L[i+2]))
            i += 3
    for m in og2:
        blocks.append((m["name"], m["line1"], m["line2"]))
    os.makedirs(os.path.dirname(SDTLE), exist_ok=True)
    with open(SDTLE, "w") as f:
        for n, a, b in blocks:
            f.write(f"{n}\n{a}\n{b}\n")
    return len(blocks)

def predict(og2):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    passes = []
    for m in og2:
        try:
            orb = Orbital(m["name"], line1=m["line1"], line2=m["line2"])
            for rise, fall, maxt in orb.get_next_passes(now, HOURS, LON, LAT, ALT, horizon=0):
                el = orb.get_observer_look(maxt, LON, LAT, ALT)[1]
                if el < MIN_ELEV:
                    continue
                passes.append({"sat": m["name"], "norad": m["norad"],
                               "aos_iso": rise.replace(tzinfo=timezone.utc).isoformat(),
                               "los_iso": fall.replace(tzinfo=timezone.utc).isoformat(),
                               "tca_iso": maxt.replace(tzinfo=timezone.utc).isoformat(),
                               "aos_unix": int(rise.replace(tzinfo=timezone.utc).timestamp()),
                               "max_elev": round(float(el), 1),
                               "duration_min": round((fall - rise).total_seconds()/60, 1)})
        except Exception:
            continue
    passes.sort(key=lambda p: p["aos_unix"])
    return passes

def main():
    og2 = fetch_og2()
    n = seed_satdump(og2)
    passes = predict(og2)
    try:
        os.makedirs(os.path.dirname(PASSES), exist_ok=True)
        json.dump({"generated": datetime.now(timezone.utc).isoformat(),
                   "qth": [LAT, LON], "min_elev": MIN_ELEV, "hours": HOURS,
                   "og2_count": len(og2), "passes": passes}, open(PASSES, "w"))
    except Exception as e:
        print("WARN passes write:", e)
    print(f"OG2 birds with TLEs: {len(og2)}  | seeded satdump_tles.txt ({n} blocks)")
    print(f"upcoming OG2 passes >= {MIN_ELEV} deg over {LAT},{LON} (next {HOURS} h): {len(passes)}")
    print(f"{'sat':14s} {'AOS (CDT)':17s} {'max_el':>6s} {'dur':>5s}")
    for p in passes:
        aos = datetime.fromisoformat(p["aos_iso"]).astimezone(CDT).strftime("%m-%d %H:%M:%S")
        star = "  <== high" if p["max_elev"] >= 45 else ""
        print(f"{p['sat']:14s} {aos:17s} {p['max_elev']:6.1f} {p['duration_min']:5.1f}{star}")

if __name__ == "__main__":
    main()
