#!/usr/bin/env python3
"""ev_route.py - cheapest DC fast charging along a drive.

Subcommands:

  fetch   Download the free US DC-fast price feed (mjyousse/ev-price-feed,
          daily, no key), merge the hand-entered TOU/access overrides, cache.
            ev_route.py fetch --states OH,KY,IN
  near    DC fast stations near a place, priced at a given hour, ranked.
            ev_route.py near --at "Cincinnati, OH" --hour 7
  rank    Stations within --max-off of an OSRM route, priced at the hour you
          would arrive, plus detour cost; ranked by cost to add --kwh.
            ev_route.py rank --from "..." --to "..." --depart 06:30
  plan    Cheapest charge plan for the vehicle: shortest path over (station,
          SoC) states, priced at the hour you would arrive, with charge time
          valued.
            ev_route.py plan --from "..." --to "..." --depart 06:30
  worth   Membership break-even: kWh/month and miles/month from the
          public-vs-member delta at the stations near you.
            ev_route.py worth --at "..." --plan tesla
  trip    Should you buy a membership for THIS trip? Plans the round trip
          with and without each candidate membership and compares the bill
          to the fee (they overlap, so only one usually pays).
            ev_route.py trip --from "..." --to "..." --depart 07:00
  speed   Which cruising speed is cheapest all-in? Sweeps mph and adds the
          drive time at --vot to the charging bill.
            ev_route.py speed --from "..." --to "..." --speeds 60,68,75
  compare Price several corridors between the same endpoints and rank them.
            ev_route.py compare --from "..." --to "..." \\
                --corridors direct --corridors "Lexington, KY"

  Any subcommand takes --via PLACE (repeatable) to force a corridor; OSRM
  returns only one route, so a second option has to be named.
  near/rank/plan take --links: a Google Maps URL per station (plus a
  waypointed directions URL for the whole plan). JSON always carries
  links.google / links.apple and lat/lon on every stop.

Data: $EV_ROUTE_CACHE/feed.json (default .cache/ beside this file), merged
with ev_overrides.json (edit that, not this file).

Stdlib only. Needs: network (OSRM, Nominatim/Photon, GitHub Pages).
"""

import argparse
import datetime as dt
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OVERRIDES_PATH = os.path.join(BASE_DIR, "ev_overrides.json")


def _default_cache_dir():
    """$EV_ROUTE_CACHE, else .cache/ beside the script in a source checkout.

    A wheel (uvx / pip) ships no data files and unpacks to an ephemeral
    archive, so the cache goes to the XDG cache dir there. `ev_overrides.json`
    beside the script is the tell: only a checkout has it.
    """
    env = os.environ.get("EV_ROUTE_CACHE")
    if env:
        return env
    if os.path.exists(OVERRIDES_PATH) and os.access(BASE_DIR, os.W_OK):
        return os.path.join(BASE_DIR, ".cache")
    xdg = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(xdg, "ev-route")


CACHE_DIR = _default_cache_dir()
FEED_PATH = os.path.join(CACHE_DIR, "feed.json")
GEO_CACHE = os.path.join(CACHE_DIR, "geocode.json")
FEED_BASE = "https://mjyousse.github.io/ev-price-feed"

UA = {"User-Agent": "ev-route/1.0"}

# R2 Performance, 21" wheels: 87.9 kWh usable, 330 mi EPA, 217 kW peak.
# EPA combined 105 MPGe = 26.6 kWh/100mi battery-side (32 at the wall, billed).
# hw_mi is the MEASURED steady-state highway range, not an EPA figure: Car and
# Driver's 75-mph test ran 260 mi (79% of EPA) and MotorTrend saw 253-263 at 70.
# The R2 is a tall box (Cd ~0.29, big frontal area) so it loses more range at
# speed than a sedan: 330 EPA but ~260 at 75 mph.
R2 = {
    "usable_kwh": 87.9,
    "range_mi": 330.0,
    "billed_kwh_per_100mi": 32.0,
    "peak_kw": 217.0,
    "hw_mi": 260.0,
    "hw_mph": 75.0,
    "hw_mpge": 96.0,
    "avg_kw": 152.0,
    "label": "Rivian R2 Performance, 21\" all-season",
}

# Presets, so `--vehicle` covers the common road-trip EVs. Every row needs:
#   usable_kwh  battery-side usable capacity
#   range_mi    EPA combined range
#   hw_mi       MEASURED steady-state highway range (Car and Driver 75 mph test
#               where published; else the best independent figure)
#   hw_mph      the speed hw_mi was measured at
#   hw_mpge     EPA highway MPGe (wall-side; the curve divides out charging loss)
#   peak_kw     peak DC charge rate (the charge-time model caps at this)
#   billed_kwh_per_100mi  EPA combined kWh/100mi AT THE WALL (includes losses)
# hw_mi is the important one: EPA range overstates a highway trip by 15-30%, and
# a boxy SUV (R2, Cd ~0.29) loses more than a sedan (Model Y, Cd ~0.22).
VEHICLES = {
    "r2": R2,
    "model-y": {
        "usable_kwh": 74.0, "range_mi": 357.0, "billed_kwh_per_100mi": 25.1,
        "peak_kw": 250.0, "hw_mi": 270.0, "hw_mph": 75.0, "hw_mpge": 117.0, "avg_kw": 128.0,
        "label": "Tesla Model Y Premium RWD (Long Range)",
    },
    "ioniq-5": {
        "usable_kwh": 80.0, "range_mi": 318.0, "billed_kwh_per_100mi": 26.5,
        "peak_kw": 263.0, "hw_mi": 260.0, "hw_mph": 75.0, "hw_mpge": 110.0, "avg_kw": 207.0,
        "label": "Hyundai Ioniq 5 RWD, 84 kWh",
    },
    "ev6": {
        "usable_kwh": 84.0, "range_mi": 319.0, "billed_kwh_per_100mi": 25.4,
        "peak_kw": 260.0, "hw_mi": 236.0, "hw_mph": 75.0, "hw_mpge": 101.0, "avg_kw": 218.0,
        "label": "Kia EV6 Long Range RWD",
    },
    "mach-e": {
        "usable_kwh": 91.0, "range_mi": 320.0, "billed_kwh_per_100mi": 28.0,
        "peak_kw": 150.0, "hw_mi": 265.0, "hw_mph": 70.0, "hw_mpge": 100.0, "avg_kw": 112.0,
        "label": "Ford Mustang Mach-E Extended Range RWD",
    },
    "equinox": {
        "usable_kwh": 85.0, "range_mi": 319.0, "billed_kwh_per_100mi": 27.9,
        "peak_kw": 150.0, "hw_mi": 262.0, "hw_mph": 70.0, "hw_mpge": 101.0, "avg_kw": 104.0,
        "label": "Chevrolet Equinox EV FWD",
    },
}

# Speed -> consumption: k100(v) = A + B*v^2 (rolling + aero drag).
# Two anchors, both BATTERY-side:
#   A  from the EPA HIGHWAY cycle (48 mph, MPGe 96 -> 29.25 kWh/100mi). The EPA
#      MPGe figures are wall-side (they include ~20% charging loss), so divide
#      by 1.2 before using them; 330 mi at 105 MPGe only reconciles this way.
#   B  solved so the curve passes through the MEASURED 75 mph range (260 mi,
#      Car and Driver). That is the number that matters on a road trip: 330 EPA
#      but 260 at 75 - the R2 is a tall box (Cd ~0.29, big frontal area).
DEFAULT_MAX_SOC = 80.0
EPA_HWY_MPGE = 96.0
CHARGING_LOSS = 1.2
EPA_REF_MPH = 48.0


def speed_curve(usable_kwh, hw_mi, hw_mph=75.0, hwy_mpge=EPA_HWY_MPGE):
    """(a, b) for k100(v) = a + b*v^2: EPA highway cycle anchor, measured
    highway-range anchor. hw_mi is the steady-state measured range."""
    y48 = 3370.0 / float(hwy_mpge) / CHARGING_LOSS
    y75 = usable_kwh / float(hw_mi) * 100.0
    # solve a + b*48^2 = y48 and a + b*hw_mph^2 = y75
    b = (y75 - y48) / (hw_mph * hw_mph - EPA_REF_MPH * EPA_REF_MPH)
    a = y48 - b * EPA_REF_MPH * EPA_REF_MPH
    return {"a": a, "b": max(b, 0.0)}


SPEED_CURVE = speed_curve(R2["usable_kwh"], R2["hw_mi"], R2["hw_mph"])


def vehicle(name=None):
    """Resolve --vehicle to a preset dict. Unknown name lists the options."""
    if not name:
        return R2
    key = name.strip().lower()
    if key in VEHICLES:
        return VEHICLES[key]
    raise SystemExit(
        "unknown vehicle %r - pick one of: %s" % (name, ", ".join(sorted(VEHICLES)))
    )


def kwh_per_100mi(speed, highway_factor=1.0, curve=None):
    """Battery-side kWh/100mi at a cruising speed, plus a multiplier."""
    v = max(30.0, min(90.0, float(speed)))
    c = curve or SPEED_CURVE
    return (c["a"] + c["b"] * v * v) * highway_factor


# --- temperature -----------------------------------------------------------
# Cold is the biggest real-world range factor: a pack at 0 C loses ~18% of its
# range to cabin heat, battery heating and denser air. Curve mirrors
# ev-planner-web's: 1.2% per degree below 15 C capped at 35%; above 30 C a
# smaller cooling penalty capped at 15%.
TEMP_REF_C = 15.0
TEMP_SLOPE = 0.012
TEMP_MAX = 0.35
TEMP_HOT_SLOPE = 0.010
TEMP_HOT_MAX = 0.15
WEATHER_CACHE = os.path.join(CACHE_DIR, "weather.json")


def temperature_factor(temp_c):
    """Multiplier on consumption for ambient temperature (1.0 = mild)."""
    if temp_c is None:
        return 1.0
    t = float(temp_c)
    if t < TEMP_REF_C:
        return 1.0 + min(TEMP_MAX, TEMP_SLOPE * (TEMP_REF_C - t))
    if t > 30.0:
        return 1.0 + min(TEMP_HOT_MAX, TEMP_HOT_SLOPE * (t - 30.0))
    return 1.0


def _load_json_cache(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_json_cache(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(obj, fh)
    except OSError:
        pass


def ambient_temp_c(lat, lon, when=None):
    """Forecast air temperature at a point, cached per (lat, lon, date).

    Open-Meteo, keyless. Returns None when offline so the model degrades to
    1.0 rather than guessing.
    """
    day = (when or dt.date.today()).isoformat()
    key = "%.2f,%.2f,%s" % (lat, lon, day)
    cache = _load_json_cache(WEATHER_CACHE)
    if key in cache:
        return cache[key]
    val = None
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast?latitude=%.3f&longitude=%.3f"
            "&hourly=temperature_2m&forecast_days=1&timezone=auto" % (lat, lon)
        )
        d = http_json(url, timeout=20)
        temps = (d.get("hourly") or {}).get("temperature_2m") or []
        if temps:
            val = round(sum(temps) / len(temps), 1)
    except Exception:
        val = None
    cache[key] = val
    _save_json_cache(WEATHER_CACHE, cache)
    return val


# Membership overlays. `pct` is the discount on the public rate; `fee` is the
# monthly subscription; `session_fee` is the per-session fee an account pays
# instead of the guest fee (ChargePoint only).
MEMBERSHIPS = {
    "tesla": {
        "label": "Tesla Supercharging Membership",
        "fee": 12.99,
        "note": "member track at Tesla sites; start the session in the Tesla app",
    },
    "ea": {
        "label": "Electrify America Pass+",
        "fee": 7.00,
        "pct": 0.25,
        "note": "~25% off; Pass+ pricing does not carry over Plug & Charge",
    },
    "evgo": {
        "label": "EVgo Plus",
        "fee": 6.99,
        "pct": 0.15,
        "note": "up to 15% off, no session fee",
    },
    "evgoplusmax": {
        "label": "EVgo PlusMax",
        "fee": 12.99,
        "pct": 0.30,
        "note": "up to 30% off, no session fee",
    },
    "walmart": {
        "label": "Walmart+",
        "fee": 0.0,
        "pct": 0.10,
        "note": "10% off when started and paid in the Walmart app; no idle fee",
    },
    # free account, no subscription. The real benefit is the session fee:
    # ChargePoint's standardised service fee is $0.49 (DC) for account holders
    # vs $0.99 for guests, and the feed's session_fee is the guest figure.
    "chargepoint": {
        "label": "ChargePoint account (free)",
        "fee": 0.0,
        "pct": 0.0,
        "session_fee": 0.49,
        "note": "free account: $0.49 DC service fee instead of the $0.99 guest fee",
    },
    # Rivian's Adventure Network price applies to Rivian vehicles automatically
    # - no membership, no fee. Modelled so RAN prices are not the public ones.
    "rivian": {
        "label": "Rivian Adventure Network (automatic)",
        "fee": 0.0,
        "pct": 0.0,
        "note": "Rivian vehicles pay the RAN member rate automatically",
    },
}


def http_json(url, data=None, headers=None, timeout=30):
    """GET (or POST) JSON. A network failure exits with the host and reason
    instead of a traceback - agents parse the message, not a stack."""
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    host = urllib.parse.urlsplit(url).netloc
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read()
    except Exception as e:  # URLError, HTTPError, timeout
        raise SystemExit("request to %s failed: %s" % (host, e)) from e
    try:
        return json.loads(raw)
    except ValueError as e:
        raise SystemExit("%s returned non-JSON (%d bytes)" % (host, len(raw))) from e


# ------------------------------------------------------------------ cache ----


def load_geo():
    try:
        with open(GEO_CACHE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_geo(cache):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(GEO_CACHE, "w") as f:
        json.dump(cache, f)


def geocode(q, cache=None):
    if cache is None:
        cache = load_geo()
    key = q.lower()
    if cache.get(key):
        return cache[key]
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "json", "limit": 1, "addressdetails": 1}
    )
    val = None
    try:
        r = http_json(url, timeout=20)
        if r:
            cc = ((r[0].get("address") or {}).get("country_code") or "").lower()
            if cc and cc != "us":
                # the feed is US-only; a non-US place must fail loudly rather
                # than silently resolve to a same-named US town
                raise SystemExit(
                    "%r is in %s - ev-route covers the United States only (the price feed is US-only)"
                    % (q, (r[0].get("address") or {}).get("country") or cc.upper())
                )
            val = [float(r[0]["lat"]), float(r[0]["lon"])]
    except SystemExit:
        raise
    except Exception:
        pass
    time.sleep(1.1)
    if not val:
        try:
            u = "https://photon.komoot.io/api/?" + urllib.parse.urlencode({"q": q, "limit": 1, "lang": "en"})
            feats = (http_json(u, timeout=20) or {}).get("features") or []
            if feats:
                c = feats[0]["geometry"]["coordinates"]
                val = [float(c[1]), float(c[0])]
        except Exception:
            pass
    cache[key] = val
    save_geo(cache)
    return val


def parse_place(s, cache):
    s = s.strip()
    parts = s.split(",")
    if len(parts) == 2:
        try:
            return (float(parts[0]), float(parts[1]))
        except ValueError:
            pass
    c = geocode(s, cache)
    if not c:
        raise SystemExit("could not geocode: %s" % s)
    return (c[0], c[1])


def hav(a, b):
    R = 3958.8
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def osrm_route(a, b, via=None):
    """Route through an optional list of waypoints. `via` lets an agent price a
    different corridor (e.g. Columbus->Nashville via Lexington) instead of
    being stuck with OSRM's single default."""
    pts = [a, *(via or []), b]
    coords = ";".join("%f,%f" % (p[1], p[0]) for p in pts)
    url = "https://router.project-osrm.org/route/v1/driving/%s?overview=full&geometries=geojson" % coords
    r = http_json(url, timeout=60)
    route = r["routes"][0]
    return route["geometry"]["coordinates"], route["distance"] / 1609.344, route["duration"] / 3600.0


def project(geom, cum, pt):
    """Nearest route point to `pt`. Linear scan - fine for one point."""
    best = (9e9, 0.0)
    for i, (lon, lat) in enumerate(geom):
        d = hav(pt, (lat, lon))
        if d < best[0]:
            best = (d, cum[i])
    return best


def project_many(geom, cum, pts, cell=0.05):
    """Nearest route point for many stations at once, via a lat/lon grid.

    The linear scan is O(stations x route_points): 214 x 7,975 = 1.7M haversine
    calls and 3.8s of the 4.5s Atlanta plan. Bucketing the polyline into ~5 km
    cells makes it ~34x faster with identical results.

    The search expands ring by ring and stops once the ring's minimum possible
    distance exceeds the best found so far - a fixed +-1 cell window silently
    returned "no match" for a station 2 cells off the route.
    """
    from collections import defaultdict

    grid = defaultdict(list)
    for i, (lon, lat) in enumerate(geom):
        grid[(int(lat // cell), int(lon // cell))].append(i)
    out = []
    # one cell is `cell` degrees of latitude ~= 69*cell miles; longitude is
    # narrower by cos(lat), so use the latitude figure as a conservative bound
    cell_mi = 69.0 * cell
    for lat, lon in pts:
        best = (9e9, 0.0)
        cy, cx = int(lat // cell), int(lon // cell)
        ring = 0
        while ring * cell_mi <= best[0]:
            if ring == 0:
                cells = [(cy, cx)]
            else:
                cells = [(cy + dy, cx + dx)
                         for dy in range(-ring, ring + 1)
                         for dx in range(-ring, ring + 1)
                         if max(abs(dy), abs(dx)) == ring]
            for cyi, cxi in cells:
                for i in grid.get((cyi, cxi), ()):
                    d = hav((lat, lon), (geom[i][1], geom[i][0]))
                    if d < best[0]:
                        best = (d, cum[i])
            ring += 1
            if ring > 400:
                break
        out.append(best)
    return out


# ------------------------------------------------------------------- feed ----


def load_overrides():
    """Overrides beside the script, else an empty set when installed as a
    package (a wheel has no data files)."""
    try:
        with open(OVERRIDES_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"stations": {}}


def nrel_key():
    """AFDC key: NREL_API_KEY in the environment, else a .env beside the script."""
    key = os.environ.get("NREL_API_KEY")
    if key:
        return key
    try:
        with open(os.path.join(BASE_DIR, ".env")) as fh:
            for line in fh:
                if line.startswith("NREL_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


_AFDC_PRICE = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s*(?:per\s*kwh|/\s*kwh|per\s*kw\s*h)", re.I)


def afdc_price(text):
    """Parse AFDC's free-text ev_pricing for a $/kWh number. Returns
    (price, off_peak) - the text often reads '$0.49 Peak / $0.27 Off-Peak'."""
    if not text:
        return None, None
    t = str(text)
    peak = None
    off = None
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)[^$]*?peak", t, re.I)
    if m:
        peak = float(m.group(1))
    m2 = re.search(r"\$\s*(\d+(?:\.\d+)?)[^$]*?off[- ]?peak", t, re.I)
    if m2:
        off = float(m2.group(1))
    if peak is None and off is None:
        m3 = _AFDC_PRICE.search(t)
        if m3:
            peak = float(m3.group(1))
    if peak is None:
        peak = off
    return peak, off


_AFDC_NET = {
    "WALMART": "Walmart",
    "ELECTRIFY_AMERICA": "Electrify America",
    "TESLA": "Tesla",
    "EVGO_NETWORK": "EVgo",
    "BLINK_NETWORK": "Blink",
    "CHARGEPOINT_NETWORK": "ChargePoint",
    "NON-NETWORKED": "Non-networked",
    "FORD_CHARGE": "Ford Charge",
    "EV_CONNECT": "EV Connect",
    "RED_E": "Red E",
    "EVOLV_CHARGING": "EVolve",
    "SHELL_RECHARGE": "Shell Recharge",
    "MERCEDES_BENZ": "Mercedes-Benz",
    "HYPERFUEL": "Hyperfuel",
    "OPCONNECT": "OpConnect",
    "VIALYNK": "Vialynk",
    "POWERPUMP": "PowerPump",
    "SWTCH": "SWTCH",
    "WATT_EV": "Watt EV",
    "CHARGELAB": "Chargelab",
    "ZEFNET": "Zefnet",
    "EVRANGE": "EVrange",
    "NAYAX_ENERGY": "Nayax Energy",
    "LOOP": "Loop",
    "FLO": "FLO",
    "AMPUP": "AmpUp",
    "CHARGEPOINT": "ChargePoint",
    "EVGO": "EVgo",
    "BLINK": "Blink",
}


def _afdc_network(net):
    """AFDC's ev_network is a loose enum ('ChargePoint Network', 'RED_E'). Map it
    onto the feed's network names so pricing rules and display stay consistent."""
    if not net:
        return ""
    up = str(net).upper().replace(" ", "_")
    if up in _AFDC_NET:
        return _AFDC_NET[up]
    return str(net).replace(" Network", "").strip()


def _afdc_tod(pair):
    """If AFDC gave a peak/off-peak pair, express it as a TOU window using the
    Walmart network's published schedule (off-peak 23:00-08:00). Returns [] when
    there is only one rate, so flat sites stay flat."""
    peak, off = pair
    if off is None or peak is None or off >= peak:
        return []
    return [{"label": "Off-Peak", "start": "23:00", "end": "08:00", "price_per_kwh": off}]


def afdc_power(s):
    """Max kW across ev_charging_units connectors."""
    best = None
    for u in s.get("ev_charging_units") or []:
        for c in (u.get("connectors") or {}).values():
            p = c.get("power_kw")
            if p and (best is None or p > best):
                best = p
    return best


def afdc_dc_sites(states):
    """DOE AFDC registry, DC-fast only. Returns stations in our schema.

    The price feed is lossy on some networks (Walmart: 83 of ~178 sites), so
    this is the second opinion. AFDC has no per-kWh for most sites, so these
    land unpriced and rank below priced ones - the point is that they exist.
    """
    key = nrel_key()
    if not key:
        print("  afdc: no NREL_API_KEY - skipping")
        return []
    url = (
        "https://developer.nlr.gov/api/alt-fuel-stations/v1.json?api_key=%s"
        "&fuel_type=ELEC&state=%s&limit=all" % (key, ",".join(states))
    )
    d = http_json(url, timeout=120)
    out = []
    for s in d.get("fuel_stations", []):
        if (s.get("ev_dc_fast_num") or 0) <= 0:
            continue
        conn = []
        for t in s.get("ev_connector_types") or []:
            if t == "J1772COMBO":
                conn.append("CCS")
            elif t == "TESLA":
                conn.append("NACS")
            elif t == "CHADEMO":
                conn.append("CHAdeMO")
            elif t == "J1772":
                conn.append("J1772")
        net = (s.get("ev_network") or "").upper()
        p, off_p = afdc_price(s.get("ev_pricing"))
        out.append(
            {
                "network": _afdc_network(net),
                "network_raw": net,
                "station_ref": "nrel:%s" % s.get("id"),
                "nrel_id": s.get("id"),
                "name": s.get("station_name"),
                "address": s.get("street_address"),
                "city": s.get("city"),
                "state": s.get("state"),
                "zip": s.get("zip"),
                "lat": s.get("latitude"),
                "lon": s.get("longitude"),
                "dc_ports": s.get("ev_dc_fast_num"),
                "connectors": conn or None,
                "max_kw": afdc_power(s),
                "open_to_non_tesla": (net != "TESLA"),
                "hours": s.get("access_days_time"),
                "facility_type": None,
                "open_date": None,
                "last_confirmed": s.get("date_last_confirmed"),
                "pricing_text": s.get("ev_pricing"),
                "price_per_kwh": p,
                "off_peak_price": off_p,
                "member_price": None,
                "price_note": "AFDC registry price" if p else "AFDC registry - no price",
                "price_source": "afdc",
                "time_of_day": _afdc_tod((p, off_p)),
            }
        )
    return out


def fetch_feed(states, quiet=False):
    """Download the free feed. `states` is a list of state codes, or ["ALL"]
    for the whole national file (~13 MB, one request)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    if states == ["ALL"]:
        d = http_json("%s/prices.json" % FEED_BASE, timeout=180)
        stations = d.get("stations", [])
        if not quiet:
            print("  ALL: %d stations" % len(stations))
        codes = sorted({s.get("state") for s in stations if s.get("state")})
    else:
        stations = []
        for st in states:
            url = "%s/states/%s.json" % (FEED_BASE, st.upper())
            d = http_json(url, timeout=60)
            stations.extend(d.get("stations", []))
            if not quiet:
                print("  %s: %d stations" % (st.upper(), len(d.get("stations", []))))
        codes = [s.upper() for s in states]
    # second pass: DOE AFDC fills what the price feed misses
    try:
        extra = afdc_dc_sites(
            codes if states != ["ALL"] else sorted({s.get("state") for s in stations if s.get("state")})
        )
    except Exception as e:
        if not quiet:
            print("  afdc: skipped (%s)" % e)
        extra = []
    have = {s.get("nrel_id") for s in stations if s.get("nrel_id")}
    added = [s for s in extra if s.get("nrel_id") and s["nrel_id"] not in have]
    stations.extend(added)
    if not quiet:
        print("  afdc: +%d DC sites not in the feed" % len(added))
    out = {
        "fetched_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": FEED_BASE,
        "states": codes,
        "stations": stations,
    }
    with open(FEED_PATH, "w") as f:
        json.dump(out, f)
    return out


def load_feed():
    if not os.path.exists(FEED_PATH):
        raise SystemExit(
            "no cached feed - run: ev-route fetch --states ALL (or: python3 ev_route.py fetch --states ALL)"
        )
    with open(FEED_PATH) as f:
        return json.load(f)


_STATIONS_CACHE = None


def merged_stations():
    """Feed stations with overrides applied (tracks, access, price_range).

    Memoised per process: this is a 17k-station JSON parse (~0.16s) and
    `trip`/`speed`/`compare` call it once per membership variant.
    """
    global _STATIONS_CACHE
    if _STATIONS_CACHE is not None:
        return _STATIONS_CACHE
    feed = load_feed()
    ov = load_overrides().get("stations", {})
    out = []
    for s in feed["stations"]:
        o = ov.get(s.get("station_ref")) or {}
        st = dict(s)
        if o:
            st["_ov"] = o
            if o.get("access"):
                st["_access"] = o["access"]
            if o.get("tracks"):
                st["_tracks"] = o["tracks"]
            if o.get("price_range"):
                st["_price_range"] = o["price_range"]
        out.append(st)
    _STATIONS_CACHE = out
    return out


def clear_caches():
    """Drop process caches (tests that swap the feed or overrides call this)."""
    global _STATIONS_CACHE
    _STATIONS_CACHE = None
    _ROUTE_CTX.clear()


# Free-text phrases that mean the site is NOT open to the general public.
# Sourced from a decision-model classification of all 81 distinct "unknown"
# hours strings in the feed; these are the ones a plain keyword list missed
# ("customers only", "service center use only", "Nissan Leaf use only").
_RESTRICTED = re.compile(
    r"(fleet|employee|staff|resident|members? only|private|keypad|"
    r"guest use only|visitor use only|city vehicle use only|service center use only|"
    r"client use|clients only|for customer use|customer use only|customers only|"
    r"to customers only|for dealership use|dealership use only|priority given to customers|"
    r"leaf use only|leafs only|for volt use|service and customer use|"
    r"for guest use|for employee|for fleet)",
    re.I,
)


def access_of(st):
    """open | tesla_only | restricted | unknown. Override wins, then the feed."""
    if st.get("_access"):
        return st["_access"]
    h = st.get("hours") or ""
    low = h.lower()
    # the hours text beats the feed's generic open_to_non_tesla flag: a site
    # whose own hours say "fleet use only" is not public whatever the flag says
    if _RESTRICTED.search(h):
        return "restricted"
    if "teslas only" in low:
        return "tesla_only"
    if st.get("open_to_non_tesla") is False:
        return "tesla_only"
    if st.get("open_to_non_tesla") is True:
        return "open"
    if "nacs partner" in low or "open to all" in low:
        return "open"
    return "unknown"


# ------------------------------------------------------------------ hours ----

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# "always open" phrasings a network prints instead of a schedule
_ALWAYS_OPEN = (
    "24 hours", "24 hours daily", "24/7", "open 24", "always open",
    "open to all ev drivers", "open to all",
)
# day shorthand in daily schedules: "9am-5pm M-F"
_DAY_SETS = {
    "m-f": [0, 1, 2, 3, 4], "mon-fri": [0, 1, 2, 3, 4], "weekdays": [0, 1, 2, 3, 4],
    "s-s": [5, 6], "weekends": [5, 6], "sat-sun": [5, 6],
    "daily": [0, 1, 2, 3, 4, 5, 6], "all days": [0, 1, 2, 3, 4, 5, 6],
}
_WIN_RE = re.compile(
    r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$"
)


def _parse_window(seg):
    m = _WIN_RE.match(seg.strip().lower())
    if not m:
        return None
    h1, m1, ap1, h2, m2, ap2 = m.groups()
    a = _to_min(h1, m1, ap1)
    b = _to_min(h2, m2, ap2)
    if a is None or b is None:
        return None
    return (a, b if b > a else 1440)


def _day_set(label):
    """Days a shorthand label covers, or None."""
    key = label.strip().lower().rstrip(".").strip()
    if key in _DAY_SETS:
        return list(_DAY_SETS[key])
    # "Mon-Fri" / "Tue-Thu" / "Mon-Sun": a day-name range
    m = re.match(r"^([a-z]{3,9})\s*(?:-|to|through|thru)\s*([a-z]{3,9})$", key)
    if m:
        a, b = m.group(1)[:3], m.group(2)[:3]
        if a in DAY_KEYS and b in DAY_KEYS:
            i, j = DAY_KEYS.index(a), DAY_KEYS.index(b)
            if i <= j:
                return list(range(i, j + 1))
            return list(range(i, 7)) + list(range(0, j + 1))
    return None


def parse_hours(text):
    """Return (windows_by_day, kind).

    kind: "24h" when always open; "unknown" when the text is too vague to
    trust (e.g. "Dealership business hours"); "timed" when per-day windows
    parsed. windows_by_day maps weekday 0..6 -> [(start_min, end_min), ...].

    Handles the shapes networks actually publish:
      "Mon: 8:00am-7:00pm; Tue: ..."   (feed's per-day shape)
      "6:00am-12:00am daily"           (one window, all days)
      "9am-5pm M-F"                    (one window, weekday set)
      "12:00am-2:00am, 8:00am-12:00am daily"  (multiple windows)
    """
    t = (text or "").strip()
    if not t:
        return None, "unknown"
    low = t.lower()
    if any(p in low for p in _ALWAYS_OPEN):
        return None, "24h"
    if "business hours" in low or "see front desk" in low or "call" in low:
        return None, "unknown"
    if "fleet use only" in low or "vehicle use only" in low:
        return None, "unknown"

    # "HH:MM am-HH:MM pm [daily|M-F|weekdays]" - one schedule for a day set
    m = re.match(
        r"^((?:[0-9: ]+\s*(?:am|pm)?\s*-\s*[0-9: ]+\s*(?:am|pm)?)(?:\s*,\s*[0-9: ]+\s*(?:am|pm)?\s*-\s*[0-9: ]+\s*(?:am|pm)?)*)\s*(.*)$",
        low,
    )
    if m:
        win_text, rest = m.group(1).strip(), m.group(2).strip()
        days = _day_set(rest) or _day_set(rest.split(".")[0]) or None
        if days:
            wins = [w for seg in win_text.split(",") if (w := _parse_window(seg))]
            if wins:
                return {d: wins for d in days}, "timed"
    # "Mon-Fri 9am-5pm" / "Weekdays 9am-5pm": day spec first, window second
    m2 = re.match(r"^([a-z]{3,9}(?:\s*(?:-|to|through|thru)\s*[a-z]{3,9})?)\s+(.+)$", low)
    if m2:
        days = _day_set(m2.group(1))
        if days:
            wins = [w for seg in m2.group(2).split(";")[0].split(",")
                    if (w := _parse_window(seg.split(".")[0]))]
            if wins:
                return {d: wins for d in days}, "timed"
    # "Mon: 8:00am-7:00pm; Tue: ..." (the feed's timed shape)
    parts = [p.strip() for p in t.split(";") if p.strip()]
    out = {}
    ok = False
    for p in parts:
        if ":" not in p:
            continue
        label, _, rng = p.partition(":")
        days = _day_set(label) or ([DAY_KEYS.index(label.strip().lower()[:3])]
                                   if label.strip().lower()[:3] in DAY_KEYS else None)
        if not days:
            continue
        windows = []
        for seg in rng.split(","):
            seg = seg.strip().lower()
            m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", seg)
            if not m:
                continue
            h1, m1, ap1, h2, m2, ap2 = m.groups()
            a = _to_min(h1, m1, ap1)
            b = _to_min(h2, m2, ap2)
            if a is None or b is None:
                continue
            windows.append((a, b if b > a else 1440))
        if windows:
            for d in days:
                out[d] = windows
            ok = True
    if ok:
        return out, "timed"
    return None, "unknown"


def _to_min(h, m, ap):
    h = int(h)
    m = int(m or 0)
    if ap == "pm" and h != 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not (0 <= h <= 24):
        return None
    return h * 60 + m


def open_at(st, minute, day):
    """True / False / None (unknown) for the station at local minute+weekday."""
    wins, kind = parse_hours(st.get("hours"))
    if kind == "24h":
        return True
    if kind == "unknown":
        return None
    if day is None:
        day = 0
    return any(a <= minute < b for a, b in wins.get(day, []))


def arrival_clock(depart_hhmm, miles, speed, base_date=None):
    """(weekday 0..6, minute-of-day) at `miles` from the start."""
    base = base_date or dt.date.today()
    mins = hhmm(depart_hhmm) + (miles / speed) * 60.0
    day_off = int(mins // 1440)
    return (base.weekday() + day_off) % 7, int(mins % 1440)


# ---------------------------------------------------------------- pricing ----


def hhmm(s):
    """'7' or '07:30' -> minutes past midnight. Bad input exits with a message."""
    s = str(s).strip()
    try:
        if ":" not in s:
            return int(s) * 60
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        raise SystemExit("bad time %r - use HH or HH:MM (e.g. 7 or 07:30)" % s) from None


def window_rate(schedule, minute):
    """Rate for a local-time minute (0..1439) in a schedule of {from,to,rate}."""
    for w in schedule:
        a, b = hhmm(w["from"]), hhmm(w["to"])
        if a <= b:
            if a <= minute < b:
                return w["rate"]
        else:  # wraps midnight
            if minute >= a or minute < b:
                return w["rate"]
    return None


def base_rate(st, minute, memberships):
    """Return (rate, track_label, notes). Applies tracks -> TOU -> flat."""
    notes = []
    # 1) explicit tracks from overrides
    tracks = st.get("_tracks")
    if tracks:
        if "member" in tracks and "tesla" in memberships:
            r = window_rate(tracks["member"].get("schedule") or [], minute)
            if r is not None:
                return r, "member", notes
        tr = tracks.get("public") or tracks.get("single")
        if tr:
            r = window_rate(tr.get("schedule") or [], minute)
            if r is not None:
                return r, tr.get("type", "single"), notes
    # 2) feed time-of-day (local windows, may wrap midnight)
    tod = st.get("time_of_day") or []
    if tod:
        for w in tod:
            a, b = hhmm(w["start"]), hhmm(w["end"])
            hit = a <= minute < b if a <= b else (minute >= a or minute < b)
            if hit:
                return w["price_per_kwh"], (w.get("label") or "TOU"), notes
    # 3) member_price: Tesla needs the paid membership; RAN's applies to any
    # Rivian vehicle automatically (no subscription), so it is always on.
    if st.get("member_price") is not None and (
        ("tesla" in memberships and st.get("network") == "Tesla")
        or "Rivian" in (st.get("network") or "")
    ):
        return st["member_price"], "member", notes
    # 4) flat
    if st.get("price_per_kwh") is not None:
        return st["price_per_kwh"], "flat", notes
    return None, "none", notes


def effective_rate(st, minute, memberships):
    """Final $/kWh after membership overlays. Returns (rate, label, notes)."""
    rate, track, notes = base_rate(st, minute, memberships)
    if rate is None:
        return None, track, notes
    net = (st.get("network") or "").lower()
    if "electrify" in net and "ea" in memberships:
        rate *= 1 - MEMBERSHIPS["ea"]["pct"]
        notes.append("EA Pass+ 25% off")
    if net == "evgo":
        plan = "evgoplusmax" if "evgoplusmax" in memberships else ("evgo" if "evgo" in memberships else None)
        if plan:
            rate *= 1 - MEMBERSHIPS[plan]["pct"]
            notes.append("%s %d%% off" % (MEMBERSHIPS[plan]["label"], round(MEMBERSHIPS[plan]["pct"] * 100)))
    if net == "walmart" and "walmart" in memberships:
        rate *= 1 - MEMBERSHIPS["walmart"]["pct"]
        notes.append("Walmart+ 10% off (app start)")
    return round(rate, 4), track, notes


def billed_kwh_per_100mi(veh, speed, highway_factor=1.0, temp_factor=1.0):
    """Wall-side kWh/100mi at a cruising speed: the speed curve / charging loss.

    detour cost and the displayed $/100mi must use the SAME consumption the
    plan used, or they drift when --speed / --temp / --range-mi move it.
    """
    curve = speed_curve(veh["usable_kwh"], veh["hw_mi"], veh.get("hw_mph", 75.0), veh.get("hw_mpge", 96.0))
    return kwh_per_100mi(speed, highway_factor, curve) * temp_factor / 0.90


def rate_over(st, minute, minutes, memberships, samples=4):
    """Average $/kWh over a charge of `minutes` starting at `minute`.

    A charge that starts 2 minutes before a peak window is not billed at the
    cheap rate for its whole duration. Sample the schedule across the window
    and blend. Only stations with a TOU schedule or member track can change
    mid-charge, so everything else short-circuits to a single lookup.
    """
    if minutes <= 0 or not (st.get("time_of_day") or st.get("_tracks")):
        return effective_rate(st, minute, memberships)
    tot = 0.0
    seen = 0
    for i in range(samples):
        m = int(minute + minutes * (i + 0.5) / samples) % 1440
        r, _t, _n = effective_rate(st, m, memberships)
        if r is not None:
            tot += r
            seen += 1
    if not seen:
        return effective_rate(st, minute, memberships)
    _rate, track, notes = effective_rate(st, minute, memberships)
    return round(tot / seen, 4), track, notes


# ------------------------------------------------------------------ output ----


def maps_links(st):
    """Deep links for a station: Apple Maps and Google Maps. Coordinates beat
    a text address for a charger in a parking lot, so both use lat/lon."""
    lat, lon = st.get("lat"), st.get("lon")
    if lat is None or lon is None:
        return {}
    q = "%s,%s" % (lat, lon)
    return {
        "google": "https://www.google.com/maps/search/?api=1&query=" + q,
        "apple": "https://maps.apple.com/?ll=" + q + "&q=" + (st.get("name") or "").replace(" ", "+"),
    }


def route_link(src, dst, stops, via=None):
    """One Google Maps directions URL for the whole drive, with the charging
    stops as waypoints. Google's URL API caps waypoints at 9."""
    wps = ["%s,%s" % (s["lat"], s["lon"]) for s in stops if s.get("lat")]
    if len(wps) > 9:
        return None
    q = urllib.parse.quote
    out = (
        "https://www.google.com/maps/dir/?api=1&origin="
        + q(str(src))
        + "&destination="
        + q(str(dst))
        + "&travelmode=driving"
    )
    if wps:
        out += "&waypoints=" + "|".join(wps)
    return out.replace("https://www.google.com", "https://www.google.com")


def fmt_row(r):
    return "%-20s %-38s %6.1f %5.1f %7s %7s %7s %6s" % (
        (r["network"] or "")[:20],
        (r["name"] or "")[:38],
        r["mile"],
        r["off"],
        ("%.3f" % r["rate"]) if r["rate"] is not None else "-",
        ("%.2f" % r["per100"]) if r["per100"] is not None else "-",
        ("%.2f" % r["total"]) if r["total"] is not None else "-",
        r["track"],
    )


# full brand names plus the abbreviations dealers use in station names
# ("KERRY HYUN FLOR", "M-B HUDSON MBOC" for Mercedes-Benz).
_BRANDS = re.compile(
    r"\b(ford|hyundai|hyun|chevrolet|chevy|nissan|toyota|honda|kia|dodge|"
    r"chrysler|jeep|buick|gmc|cadillac|lexus|acura|subaru|mazda|"
    r"volkswagen|bmw|porsche|infiniti|mitsubishi|volvo|"
    r"jaguar|genesis|audi|mercedes|mboc|vw)\b",
    re.I,
)
_NETBRAND = (
    "supercharger",
    "electrify america",
    "evgo",
    "ionna",
    "chargepoint",
    "blink",
    "walmart",
    "love's",
    "pilot",
    "flying j",
    "circle k",
    "sheetz",
    "wawa",
    "target",
    "kroger",
    "meijer",
    "costco",
    "rivian adventure",
    "ev connect",
    "francis energy",
    "red e",
    "evgateway",
    "envirospark",
    "loop",
    "flipturn",
)


def charge_minutes(soc_from, soc_to, usable, kw, avg_kw):
    """Minutes to charge soc_from -> soc_to, taper-aware.

    avg_kw is the MEASURED average power from 10-80% (the preset carries it),
    so the taper below 80% is already baked in. Above 80% the pack tapers to
    ~40% of that average. The single source of truth for both the DP edge cost
    and the post-pass polish (they drifted apart once)."""
    eff = max(min(kw, avg_kw), 20)
    lo = max(0.0, min(soc_to, 80) - soc_from)
    hi = max(0.0, soc_to - max(soc_from, 80))
    return (lo * usable / 100.0 / 0.90 / eff * 60.0) + (hi * usable / 100.0 / 0.90 / (eff * 0.4) * 60.0)


def session_fee_of(st, memberships=()):
    """Session fee after membership: a ChargePoint account halves the DC fee
    ($0.49 vs the $0.99 guest fee the feed carries)."""
    fee = st.get("session_fee") or 0.0
    if fee and "chargepoint" in memberships and (st.get("network") or "").lower() == "chargepoint":
        return MEMBERSHIPS["chargepoint"]["session_fee"]
    return fee


def site_penalty(st, today=None):
    """Quality penalty in $, from data we actually have: one stall is a queue
    risk, and a site nobody has confirmed in a year may be dead. Mirrors the
    heuristics WattWay scores on (single-plug, unverified)."""
    pen = 0.0
    ports = st.get("dc_ports")
    if ports == 1:
        pen += 1.5
    elif ports == 2:
        pen += 0.4
    lc = st.get("last_confirmed")
    if lc:
        try:
            y, m, d = (int(x) for x in lc.split("-")[:3])
            age_days = ((today or dt.date.today()) - dt.date(y, m, d)).days
            if age_days > 365:
                pen += 1.0
            elif age_days > 180:
                pen += 0.3
        except Exception:
            pass
    return pen


# A brand word followed by one of these is a street name, not a dealership
# ("Kia Pkwy"). Matched as a whole word so "st" cannot match "STATION".
_STREET_SUFFIX = frozenset({
    "pkwy", "parkway", "blvd", "boulevard", "rd", "road", "st", "street",
    "ave", "avenue", "hwy", "highway", "dr", "drive", "ln", "lane", "way",
    "ct", "court", "pl", "place", "cir", "circle", "ter", "terrace",
})


def is_dealer(st):
    """Dealership site: facility_type CAR_DEALER, hours that say dealership /
    customer-use, or a car-brand name on a site that is not a charging network.
    Brand-name matching is word-bounded and network-gated - a naive substring
    match flags 2,800 sites including IONNA-at-Wawa and Target."""
    # a Tesla Supercharger that happens to sit on a dealer lot is still a
    # Tesla site (325 kW, Tesla uptime) - the dealer is the host, not the
    # operator, so it is not a dealer charger
    if st.get("network") == "Tesla" and "supercharger" in (st.get("name") or "").lower():
        return False
    if st.get("facility_type") == "CAR_DEALER":
        return True
    h = (st.get("hours") or "").lower()
    if "dealership" in h or "for customer use" in h:
        return True
    n = (st.get("name") or "").lower()
    if any(k in n for k in _NETBRAND):
        return False
    m = _BRANDS.search(n)
    if not m:
        return False
    # A brand word in a street name ("Kia Pkwy") is a location, not a dealer.
    # Only trust that when the site is a big first-party highway charger: a
    # 12-port IONNA on Kia Parkway is obviously not a dealership lot, while
    # "KRAUSE FORD PL 1" (1 port) really is one.
    tail = n[m.end():].lstrip()
    word = tail.split()[0].strip(".,") if tail.split() else ""
    return not (word in _STREET_SUFFIX and (st.get("dc_ports") or 0) >= 6)


def corridor_candidates(geom, max_off, min_kw, include_tesla_only, include_dealers=False,
                        include_restricted=False):
    """Stations near the polyline: bbox prefilter (cheap) then projection."""
    lats = [p[1] for p in geom]
    lons = [p[0] for p in geom]
    pad = max(0.05, max_off / 60.0)
    # a degree of longitude is narrower than a degree of latitude by cos(lat),
    # so an east/west station within max_off can sit outside a pad sized for
    # latitude. Widen the longitude pad by 1/cos of the highest |lat| in play.
    worst = max(abs(min(lats)), abs(max(lats)), 1.0)
    lon_pad = pad / max(0.2, math.cos(math.radians(worst)))
    lat0, lat1 = min(lats) - pad, max(lats) + pad
    lon0, lon1 = min(lons) - lon_pad, max(lons) + lon_pad
    cum = [0.0]
    for i in range(1, len(geom)):
        cum.append(cum[-1] + hav((geom[i - 1][1], geom[i - 1][0]), (geom[i][1], geom[i][0])))
    out = []
    shortlist = []
    for st in merged_stations():
        lat, lon = st.get("lat"), st.get("lon")
        if lat is None or lon is None:
            continue
        if not (lat0 <= lat <= lat1 and lon0 <= lon <= lon1):
            continue
        if access_of(st) == "tesla_only" and not include_tesla_only:
            continue
        if access_of(st) == "restricted" and not include_restricted:
            continue
        kw = st.get("max_kw")
        if kw is not None and kw < min_kw:
            continue
        # dealerships are mostly 50-62 kW, frequently gated to customers or
        # business hours, and a bad bet mid-trip; excluded unless asked for.
        # facility_type is null for many of them, so fall back to the name.
        if is_dealer(st) and not include_dealers:
            continue
        shortlist.append(st)
    # project the survivors in one batch: the grid index makes this ~34x
    # faster than a per-station linear scan of the polyline
    proj = project_many(geom, cum, [(s["lat"], s["lon"]) for s in shortlist])
    for st, (off, mark) in zip(shortlist, proj, strict=True):
        if off > max_off:
            continue
        out.append((mark, off, st))
    out.sort(key=lambda x: (x[0], x[1], x[2].get("station_ref") or ""))
    return out, cum


# -------------------------------------------------------------------- near ----


def cmd_near(args):
    cache = load_geo()
    veh = vehicle(getattr(args, "vehicle", None))
    pt = parse_place(args.at, cache)
    memberships = set(x.strip().lower() for x in (args.member or "").split(",") if x.strip())
    minute = hhmm(args.hour)
    # speed-scaled consumption so $/100mi matches what `plan` would use
    billed100 = billed_kwh_per_100mi(veh, getattr(args, "speed", 68.0) or 68.0)
    rows = []
    for st in merged_stations():
        if not st.get("lat"):
            continue
        if access_of(st) == "tesla_only" and not args.include_tesla_only:
            continue
        if access_of(st) == "restricted" and not getattr(args, "include_restricted", False):
            continue
        if st.get("max_kw") is not None and st["max_kw"] < args.min_kw:
            continue
        if is_dealer(st) and not args.include_dealers:
            continue
        d = hav(pt, (st["lat"], st["lon"]))
        if d > args.radius:
            continue
        oa = open_at(st, minute, dt.date.today().weekday())
        if oa is False:
            continue
        if oa is None and args.strict_hours:
            continue
        rate, track, notes = effective_rate(st, minute, memberships)
        rows.append(
            {
                "network": st.get("network"),
                "name": st.get("name"),
                "city": st.get("city"),
                "mile": round(d, 1),
                "off": 0.0,
                "rate": rate,
                "track": track,
                "per100": round(rate * billed100, 2) if rate else None,
                "total": round(rate * args.kwh, 2) if rate else None,
                "kw": st.get("max_kw"),
                "access": access_of(st),
                "notes": "; ".join(notes),
                "ref": st.get("station_ref"),
                "price_note": st.get("price_note"),
                "address": ", ".join(x for x in (st.get("address"), st.get("city"), st.get("state")) if x),
                "links": maps_links(st),
            }
        )
    rows.sort(key=lambda r: (r["rate"] is None, r["rate"] or 9, r["mile"]))
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    print(
        "near %s | %.1f mi | local %02d:%02d | memberships: %s | %d kWh fill"
        % (args.at, args.radius, minute // 60, minute % 60, ",".join(sorted(memberships)) or "none", args.kwh)
    )
    print(
        "%-20s %-38s %6s %5s %7s %7s %7s %6s"
        % ("network", "name", "mi", "off", "$/kWh", "$/100mi", "$fill", "track")
    )
    for r in rows:
        print(fmt_row(r))
        if r["notes"]:
            print("    %s" % r["notes"])
        if args.links and r.get("links"):
            print("    %s" % r["links"].get("google", ""))


# -------------------------------------------------------------------- rank ----


def route_rows(args):
    cache = load_geo()
    veh = vehicle(getattr(args, "vehicle", None))
    a = parse_place(args.src, cache)
    b = parse_place(args.dst, cache)
    geom, total_mi, _ = osrm_route(a, b, [parse_place(v, cache) for v in (args.via or [])] or None)
    cum = [0.0]
    for i in range(1, len(geom)):
        cum.append(cum[-1] + hav((geom[i - 1][1], geom[i - 1][0]), (geom[i][1], geom[i][0])))
    memberships = set(x.strip().lower() for x in (args.member or "").split(",") if x.strip())
    dep = hhmm(args.depart)
    # speed-scaled consumption, so $/100mi and detour match what `plan` uses
    billed100 = billed_kwh_per_100mi(veh, args.speed)
    cands, cum = corridor_candidates(
        geom,
        args.max_off,
        args.min_kw,
        args.include_tesla_only,
        args.include_dealers,
        getattr(args, "include_restricted", False),
    )
    rows = []
    for mark, off, st in cands:
        # arrival time: depart + miles at --speed
        minute = int(dep + (mark / args.speed) * 60.0) % 1440
        day, _m = arrival_clock(args.depart, mark, args.speed)
        oa = open_at(st, _m, day)
        if oa is False:
            continue
        if oa is None and args.strict_hours:
            continue
        rate, track, notes = effective_rate(st, minute, memberships)
        detour_mi = 2 * off
        detour_kwh = detour_mi * billed100 / 100.0
        total = None
        if rate is not None:
            total = rate * (args.kwh + detour_kwh)
        rows.append(
            {
                "network": st.get("network"),
                "name": st.get("name"),
                "mile": round(mark, 1),
                "off": round(off, 2),
                "rate": rate,
                "track": track,
                "per100": round(rate * billed100, 2) if rate else None,
                "total": round(total, 2) if total else None,
                "arrive": "%02d:%02d" % (minute // 60, minute % 60),
                "kw": st.get("max_kw"),
                "access": access_of(st),
                "notes": "; ".join(notes),
                "ref": st.get("station_ref"),
                "links": maps_links(st),
            }
        )
    rows.sort(key=lambda r: (r["total"] is None, r["total"] or 9e9))
    return rows, total_mi, dep


def cmd_rank(args):
    rows, total_mi, dep = route_rows(args)
    if args.json:
        print(json.dumps({"route_mi": round(total_mi, 1), "rows": rows}, indent=1))
        return
    print(
        "route %.1f mi | depart %02d:%02d | %.0f mph | %.0f kWh fill | memberships: %s"
        % (
            total_mi,
            dep // 60,
            dep % 60,
            args.speed,
            args.kwh,
            ",".join(sorted(set(x.strip().lower() for x in (args.member or "").split(",") if x.strip())))
            or "none",
        )
    )
    print(
        "%-20s %-38s %6s %5s %7s %7s %7s %6s"
        % ("network", "name", "mile", "off", "$/kWh", "$/100mi", "$total", "track")
    )
    for r in rows[: args.top]:
        print(fmt_row(r))
        if r["notes"]:
            print("    %s" % r["notes"])
        if args.links and r.get("links"):
            print("    %s" % r["links"].get("google", ""))


# -------------------------------------------------------------------- plan ----

_ROUTE_CTX = {}


def _route_ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None,
               include_restricted=False):
    """OSRM geometry + corridor projection, memoised per process.

    `trip` solves the same route once per membership variant (up to 20x); the
    geometry and the station projection do not depend on the membership, so
    pay for them once.
    """
    key = (
        src,
        dst,
        round(max_off, 3),
        round(min_kw, 1),
        bool(include_tesla_only),
        bool(include_dealers),
        tuple(via or ()),
    )
    hit = _ROUTE_CTX.get(key)
    if hit:
        return hit
    a = parse_place(src, cache)
    b = parse_place(dst, cache)
    vpts = [parse_place(v, cache) for v in (via or ())]
    geom, total_mi, _ = osrm_route(a, b, vpts or None)
    cands, _cum = corridor_candidates(
        geom, max_off, min_kw, include_tesla_only, include_dealers, include_restricted
    )
    val = (geom, total_mi, cands)
    _ROUTE_CTX[key] = val
    return val


def solve_plan(
    src,
    dst,
    depart="12:00",
    soc=90.0,
    memberships=(),
    speed=68.0,
    max_off=3.0,
    min_kw=50.0,
    reserve_pct=10.0,
    arrive_pct=15.0,
    max_soc=DEFAULT_MAX_SOC,
    usable=None,
    range_mi=None,
    veh=None,
    avg_kw=None,
    highway_factor=1.0,
    vot=25.0,
    stop_overhead=4.0,
    min_stop_kwh=5.0,
    via=None,
    temp_c=None,
    auto_weather=False,
    include_tesla_only=False,
    strict_hours=False,
    include_dealers=False,
    include_restricted=False,
    cache=None,
):
    """Shortest path over (station, SoC) states. Returns a dict, never prints.

    Nodes: start, every usable station along the corridor, destination.
    Edges: drive to a later node within range (cost 0) or charge at a station
    (cost = energy x rate + the value of the time). SoC buckets at 5%.
    Prices are evaluated at the hour you would arrive, so TOU windows count.
    """
    memberships = set(memberships or ())
    veh = veh or R2
    if usable is None:
        usable = veh["usable_kwh"]
    if avg_kw is None:
        avg_kw = veh.get("avg_kw", 110.0)
    cache = cache or load_geo()
    _geom, total_mi, cands = _route_ctx(
        src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=via,
        include_restricted=include_restricted,
    )

    # ambient temperature: explicit --temp wins, else optionally look it up
    # at the route midpoint. Cold is worth ~18% at 0 C, so it changes stops.
    t_c = temp_c
    if t_c is None and auto_weather and _geom:
        mid = _geom[len(_geom) // 2]
        t_c = ambient_temp_c(mid[1], mid[0])
    t_factor = temperature_factor(t_c)

    curve = speed_curve(veh["usable_kwh"], veh["hw_mi"], veh.get("hw_mph", 75.0), veh.get("hw_mpge", 96.0))
    k100 = kwh_per_100mi(speed, highway_factor, curve) * t_factor
    # --range-mi calibrates the speed curve: the curve's consumption at the
    # EPA-combined reference speed is rescaled so that a full pack covers the
    # stated range. Default R2 numbers come out within 0.2% of the curve, so
    # this only bites when someone passes a different vehicle.
    if range_mi:
        ref_k100 = kwh_per_100mi(48.0, curve=curve)
        implied = usable / float(range_mi) * 100.0
        if ref_k100 > 0:
            k100 *= implied / ref_k100
    # k100 is kWh per 100 mi, so % of pack per mile is k100/usable
    pct_per_mile = k100 / usable
    # the same consumption the plan drives with, at the wall (billed). Detour
    # cost and the printed $/100mi must use THIS, not the static EPA constant,
    # or they drift whenever --speed/--temp/--range-mi move the curve.
    billed100 = k100 / 0.90

    nodes = [{"mile": 0.0, "off": 0.0, "st": None, "rate": None, "track": None, "notes": ""}]
    for mark, off, st in cands:
        day, minute = arrival_clock(depart, mark, speed)
        oa = open_at(st, minute, day)
        if oa is False:
            continue
        # unknown hours are treated as OPEN: nearly every US DC site is 24/7 or
        # has long hours, and `hours: null` is common (1.8k stations). Excluding
        # them costs coverage for no safety. --strict-hours restores the old
        # skip-unknown behaviour for callers who want it.
        if oa is None and strict_hours:
            continue
        rate, track, notes = effective_rate(st, minute, memberships)
        notes = list(notes)
        if oa is None:
            notes.append("hours unknown")
        nodes.append(
            {
                "mile": mark,
                "off": off,
                "st": st,
                "rate": rate,
                "track": track,
                "notes": "; ".join(notes),
                "minute": minute,
            }
        )
    nodes.append({"mile": total_mi, "off": 0.0, "st": None, "rate": None, "track": None, "notes": ""})
    N = len(nodes)
    DEST = N - 1

    STEP = 5
    SOCS = list(range(0, 101, STEP))

    def bucket(s):
        # floor, never round up: rounding up would invent energy
        return max(0, min(100, int(s // STEP) * STEP))

    import heapq

    INF = float("inf")
    dist = {(0, bucket(soc)): 0.0}
    prev = {}
    pq = [(0.0, 0, bucket(soc))]
    best_goal = None
    while pq:
        cost, i, s = heapq.heappop(pq)
        if cost > dist.get((i, s), INF) + 1e-9:
            continue
        if i == DEST:
            best_goal = (cost, i, s)
            break
        node = nodes[i]
        if node["rate"] is not None:
            for s2 in SOCS:
                if s2 <= s or s2 > max_soc:
                    continue
                kwh = (s2 - s) * usable / 100.0
                billed = kwh / 0.90
                kw = min((node["st"].get("max_kw") or 60), veh["peak_kw"])
                charge_min = charge_minutes(s, s2, usable, kw, avg_kw)
                # a charge that straddles a price change is billed at a blend,
                # not at the arrival-minute rate for its whole duration
                e_rate = rate_over(node["st"], node["minute"], charge_min, memberships)[0]
                if e_rate is None:
                    e_rate = node["rate"]
                energy_cost = billed * e_rate
                # the detour out and back costs energy too; charge it at the
                # same rate, otherwise a cheap station 3 mi off-corridor looks
                # free and wins on sticker price alone.
                detour_kwh = 2.0 * node["off"] * billed100 / 100.0
                detour_cost = detour_kwh * node["rate"]
                # every stop costs fixed time: pull in, plug in, authenticate,
                # walk back. Without it the optimizer takes 3-minute top-ups
                # that no one would actually make.
                # per-session fee: a $0.99 ChargePoint session fee on a 5 kWh
                # top-up is +50% on the bill. Charged once per stop, like the
                # stop overhead, so it pushes toward fewer/larger stops.
                session_fee = session_fee_of(node["st"], memberships)
                c = (
                    energy_cost
                    + detour_cost
                    + session_fee
                    + (charge_min + stop_overhead) * vot / 60.0
                    + site_penalty(node["st"])
                )
                nc = cost + c
                key = (i, s2)
                if nc < dist.get(key, INF) - 1e-9:
                    dist[key] = nc
                    prev[key] = (i, s, "charge", c, charge_min, kwh, energy_cost)
                    heapq.heappush(pq, (nc, i, s2))
        reach_mi = (s - reserve_pct) / pct_per_mile
        for j in range(i + 1, N):
            d_mi = nodes[j]["mile"] - node["mile"]
            if d_mi > reach_mi + 1e-9:
                break
            if d_mi <= 0 and j != DEST:
                continue
            # the detour to an off-corridor station costs energy as well as
            # money: off miles out and off miles back. Deduct it here (once,
            # on arrival) or the arrival SoC is optimistic by the detour.
            extra_mi = 2.0 * nodes[j]["off"]
            sj = s - (d_mi + extra_mi) * pct_per_mile
            if sj < 0:
                continue
            if j == DEST and sj < arrive_pct:
                continue
            bj = bucket(sj)
            key = (j, bj)
            if cost < dist.get(key, INF) - 1e-9:
                dist[key] = cost
                prev[key] = (i, s, "drive", 0.0, 0.0, 0.0, 0.0)
                heapq.heappush(pq, (cost, j, bj))

    if best_goal is None and max_soc == DEFAULT_MAX_SOC:
        # charging-desert fix (WattWay): if the DEFAULT 80% ceiling makes the
        # trip impossible, try again charging to 95%. Only when the ceiling is
        # the default - an explicit --max-soc 50 is the user's constraint, not
        # something to silently override.
        r2 = solve_plan(
            src,
            dst,
            depart=depart,
            soc=soc,
            memberships=memberships,
            speed=speed,
            max_off=max_off,
            min_kw=min_kw,
            reserve_pct=reserve_pct,
            arrive_pct=arrive_pct,
            max_soc=95.0,
            usable=usable,
            range_mi=range_mi,
            veh=veh,
            avg_kw=avg_kw,
            highway_factor=highway_factor,
            vot=vot,
            stop_overhead=stop_overhead,
            min_stop_kwh=min_stop_kwh,
            via=via,
            temp_c=temp_c,
            auto_weather=auto_weather,
            include_tesla_only=include_tesla_only,
            strict_hours=strict_hours,
            include_dealers=include_dealers,
            include_restricted=include_restricted,
            cache=cache,
        )
        if r2.get("feasible"):
            r2["relaxed_max_soc"] = 95.0
            return r2

    if best_goal is None:
        # diagnose: where does the chain break? A max gap larger than one
        # full-pack hop (start 100% -> reserve) is the usual reason.
        gap_at, gap_mi = None, 0.0
        prev_m = 0.0
        for nd in nodes[1:]:
            if nd["mile"] - prev_m > gap_mi:
                gap_mi, gap_at = nd["mile"] - prev_m, nd["mile"]
            prev_m = nd["mile"]
        gap_mi = max(gap_mi, total_mi - prev_m)
        hop_mi = (100.0 - reserve_pct) / pct_per_mile
        why = (
            "no station within %.0f mi reach between mile %.0f and %.0f "
            "(one full pack is %.0f mi)" % (gap_mi, gap_at - gap_mi, gap_at, hop_mi)
            if gap_mi > hop_mi
            else "reachable, but the SoC floor (reserve %.0f%%, arrive %.0f%%) "
            "blocks every chain" % (reserve_pct, arrive_pct)
        )
        return {
            "feasible": False,
            "route_mi": round(total_mi, 1),
            "stops": [],
            "soc_arrive": None,
            "cost": None,
            "charge_min": None,
            "reason": why,
            "gap_mi": round(gap_mi, 1),
            "hop_mi": round(hop_mi, 1),
        }

    path = []
    cur = (best_goal[1], best_goal[2])
    while cur in prev:
        pi, psoc, action, c, cmin, kwh, ecost = prev[cur]
        path.append((pi, psoc, cur[0], cur[1], action, c, cmin, kwh, ecost))
        cur = (pi, psoc)
    path.reverse()

    # --- polish: the DP floors SoC into 5% buckets, so it can think it needs
    # 13 kWh when the real arrival is 38.3% and 1.4 kWh does it. Walk the
    # chosen stops and recompute each charge amount continuously.
    charge_idx = [k for k, e in enumerate(path) if e[4] == "charge"]
    real_soc = float(soc)
    real_prev_mile = 0.0
    for k, ci in enumerate(charge_idx):
        node = nodes[path[ci][2]]
        real_soc -= (node["mile"] - real_prev_mile) * pct_per_mile
        # the detour out-and-back burns pack too (the DP edge counts it; the
        # continuous recompute must agree or the two disagree at the end)
        real_soc -= 2.0 * node["off"] * pct_per_mile
        nxt_mile = nodes[path[charge_idx[k + 1]][2]]["mile"] if k + 1 < len(charge_idx) else total_mi
        need_after = arrive_pct if k + 1 == len(charge_idx) else reserve_pct
        target = need_after + (nxt_mile - node["mile"]) * pct_per_mile
        target = min(max_soc, max(real_soc, target))
        pi, psoc, ni, nsoc, action, c, cmin, kwh, ecost = path[ci]
        psoc = round(real_soc)  # the DP bucket is stale after the recompute
        kwh = (target - real_soc) * usable / 100.0
        billed = kwh / 0.90
        kw = min((node["st"].get("max_kw") or 60), veh["peak_kw"])
        cmin = charge_minutes(real_soc, target, usable, kw, avg_kw)
        e_rate = rate_over(node["st"], node.get("minute", 0), cmin, memberships)[0]
        if e_rate is None:
            e_rate = node["rate"]
        ecost = billed * e_rate
        detour = 2.0 * node["off"] * billed100 / 100.0 * node["rate"]
        c = (
            ecost
            + detour
            + session_fee_of(node["st"], memberships)
            + (cmin + stop_overhead) * vot / 60.0
            + site_penalty(node["st"])
        )
        path[ci] = (pi, psoc, ni, round(target), action, c, cmin, kwh, ecost)
        real_soc = target
        real_prev_mile = node["mile"]

    # drop stops that are smaller than a real top-up; the DP only wanted them
    # because it floored SoC into 5% buckets. Only drop when the trip still
    # lands above arrive_pct - otherwise the plan would contradict its own floor.
    if min_stop_kwh > 0:
        kept, soc_now, prev_m = [], float(soc), 0.0
        for pos, ci in enumerate(charge_idx):
            node = nodes[path[ci][2]]
            soc_now -= (node["mile"] - prev_m) * pct_per_mile
            kwh_i = path[ci][7]
            if kwh_i < min_stop_kwh:
                # Can we skip it? Only the leg to the NEXT checkpoint matters -
                # that stop refills. Checking the whole remaining distance here
                # kept 0-kWh "phantom" stops whose only job was to reset the
                # reserve floor for the DP's 5% buckets.
                nxt = charge_idx[pos + 1] if pos + 1 < len(charge_idx) else None
                nxt_mile = nodes[path[nxt][2]]["mile"] if nxt is not None else total_mi
                floor = reserve_pct if nxt is not None else arrive_pct
                if soc_now - (nxt_mile - node["mile"]) * pct_per_mile >= floor - 1e-9:
                    continue
            kept.append(ci)
            soc_now += kwh_i / usable * 100.0
            prev_m = node["mile"]
        charge_idx = kept

    stops = []
    total_cost = 0.0
    total_detour = 0.0
    total_fees = 0.0
    total_time = 0.0
    total_pen = 0.0
    total_charge = 0.0
    for ci, (_pi, psoc, ni, nsoc, action, _c, cmin, kwh, ecost) in enumerate(path):
        if action != "charge" or (min_stop_kwh > 0 and ci not in charge_idx):
            continue
        node = nodes[ni]
        stops.append(
            {
                "mile": round(node["mile"], 1),
                "off": round(node["off"], 2),
                "name": node["st"].get("name"),
                "network": node["st"].get("network"),
                "rate": node["rate"],
                "track": node["track"],
                "soc_in": psoc,
                "soc_out": nsoc,
                "kwh": round(kwh, 1),
                "cost": round(ecost, 2),
                "detour_cost": round(2.0 * node["off"] * billed100 / 100.0 * node["rate"], 2),
                "time_cost": round((cmin + stop_overhead) * vot / 60.0, 2),
                "session_fee": round(session_fee_of(node["st"], memberships), 2),
                "charge_min": round(cmin, 0),
                "stop_min": round(cmin + stop_overhead, 0),
                "notes": node["notes"],
                "lat": node["st"].get("lat"),
                "lon": node["st"].get("lon"),
                "address": ", ".join(
                    x
                    for x in (node["st"].get("address"), node["st"].get("city"), node["st"].get("state"))
                    if x
                ),
                "links": maps_links(node["st"]),
            }
        )
        total_cost += ecost
        total_detour += 2.0 * node["off"] * billed100 / 100.0 * node["rate"]
        total_fees += session_fee_of(node["st"], memberships)
        total_time += (cmin + stop_overhead) * vot / 60.0
        total_pen += site_penalty(node["st"])
        total_charge += cmin

    detour_mi_total = sum(2.0 * s["off"] for s in stops)
    soc_arr = (
        soc
        - (total_mi + detour_mi_total) * pct_per_mile
        + sum(s["kwh"] for s in stops) / usable * 100.0
    )
    return {
        "feasible": True,
        "route_mi": round(total_mi, 1),
        "stops": stops,
        "soc_arrive": round(soc_arr, 1),
        "cost": round(total_cost, 2),
        "detour_cost": round(total_detour, 2),
        "session_fees": round(total_fees, 2),
        "total_cost": round(total_cost + total_detour + total_fees, 2),
        "time_cost": round(total_time, 2),
        "quality_penalty": round(total_pen, 2),
        "objective": round(total_cost + total_detour + total_fees + total_time + total_pen, 2),
        "charge_min": round(total_charge, 0),
        "kwh_added": round(sum(s["kwh"] for s in stops), 1),
        "temp_c": t_c,
        "temp_factor": round(t_factor, 3),
    }


def cmd_plan(args):
    r = solve_plan(
        args.src,
        args.dst,
        depart=args.depart,
        soc=args.soc,
        memberships=args.member.split(","),
        speed=args.speed,
        max_off=args.max_off,
        min_kw=args.min_kw,
        reserve_pct=args.reserve_pct,
        arrive_pct=args.arrive_pct,
        max_soc=args.max_soc,
        usable=args.usable,
        range_mi=args.range_mi,
        veh=vehicle(args.vehicle),
        avg_kw=args.avg_kw,
        highway_factor=args.highway_factor,
        vot=args.vot,
        stop_overhead=args.stop_overhead,
        min_stop_kwh=args.min_stop_kwh,
        via=args.via,
        temp_c=args.temp,
        auto_weather=args.auto_weather,
        include_tesla_only=args.include_tesla_only,
        strict_hours=args.strict_hours,
        include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
    )
    if not r["feasible"]:
        if args.json:
            print(json.dumps(r, indent=1))
            return
        print("no feasible plan: %s" % r.get("reason", "unknown"))
        print(
            "  try --max-off %.0f, --min-kw 25, or a fuller feed"
            % max(3.0, args.max_off * 2)
        )
        return
    if args.json:
        print(json.dumps(r, indent=1))
        return
    print(
        "route %.1f mi | depart %s | %.0f mph | start SoC %d%% | reserve %.0f%% | arrive >= %.0f%%"
        % (r["route_mi"], args.depart, args.speed, args.soc, args.reserve_pct, args.arrive_pct)
    )
    if r.get("temp_factor", 1.0) != 1.0:
        print(
            "weather: %.0f C -> consumption x%.2f%s"
            % (
                r["temp_c"] if r.get("temp_c") is not None else float("nan"),
                r["temp_factor"],
                " (--temp)" if args.temp is not None else " (forecast)",
            )
        )
    if r.get("relaxed_max_soc"):
        print(
            "note: the %.0f%% ceiling made this route impossible - raised to %.0f%%"
            % (args.max_soc, r["relaxed_max_soc"])
        )
    if not r["stops"]:
        print("no charging needed - arrive at %.1f%%" % r["soc_arrive"])
        return
    for i, s in enumerate(r["stops"], 1):
        print(
            "%d. mile %5.1f  %-30s %-18s  %5.3f $/kWh  in %3d%% -> out %3d%%  %5.1f kWh  $%5.2f  ~%.0f min  (%.1f mi off)"
            % (
                i,
                s["mile"],
                (s["name"] or "")[:30],
                (s["network"] or "")[:18],
                s["rate"],
                s["soc_in"],
                s["soc_out"],
                s["kwh"],
                s["cost"],
                s["charge_min"],
                s["off"],
            )
        )
        if s["notes"]:
            print("     %s" % s["notes"])
        if args.links:
            print("     %s" % s.get("address", ""))
            print("     %s" % s["links"].get("google", ""))
    stop_min = sum(s.get("stop_min", s["charge_min"]) for s in r["stops"])
    fee_txt = " + $%.2f session fees" % r["session_fees"] if r.get("session_fees") else ""
    print(
        "arrive %.1f%% | charge $%.2f + $%.2f detour%s = $%.2f | ~%.0f min charging, ~%.0f min with stop overhead"
        % (
            r["soc_arrive"],
            r["cost"],
            r.get("detour_cost", 0),
            fee_txt,
            r.get("total_cost", r["cost"]),
            r["charge_min"],
            stop_min,
        )
    )
    if args.links and r.get("stops"):
        print("route: %s" % route_link(args.src, args.dst, r["stops"]))
    if r.get("time_cost"):
        pen = r.get("quality_penalty") or 0
        print(
            "picked on: $%.2f money + $%.2f time (at $%.0f/hr)%s = $%.2f  [--vot 0 to optimise money alone]"
            % (
                r.get("total_cost", r["cost"]),
                r["time_cost"],
                args.vot,
                (" + $%.2f quality" % pen) if pen else "",
                r["objective"],
            )
        )


# -------------------------------------------------------------------- trip ----

# plans `trip` will price. chargepoint is free (worth checking); rivian is
# automatic for a Rivian vehicle and modelled always-on, so neither is a
# "should I buy" candidate - they are in MEMBERSHIPS for --member only.
CANDIDATE_PLANS = ["tesla", "ea", "evgo", "evgoplusmax", "walmart", "chargepoint"]


def _legs(args, memberships, cache):
    """Solve outbound (+ return) for one membership set. Returns dict."""
    out = solve_plan(
        args.src,
        args.dst,
        depart=args.depart,
        soc=args.soc,
        memberships=memberships,
        speed=args.speed,
        max_off=args.max_off,
        min_kw=args.min_kw,
        reserve_pct=args.reserve_pct,
        arrive_pct=args.arrive_pct,
        max_soc=args.max_soc,
        usable=args.usable,
        range_mi=args.range_mi,
        veh=vehicle(args.vehicle),
        avg_kw=args.avg_kw,
        highway_factor=args.highway_factor,
        vot=args.vot,
        stop_overhead=args.stop_overhead,
        min_stop_kwh=args.min_stop_kwh,
        via=args.via,
        temp_c=args.temp,
        auto_weather=args.auto_weather,
        include_tesla_only=args.include_tesla_only,
        strict_hours=args.strict_hours,
        include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
        cache=cache,
    )
    res = {"out": out, "back": None, "cost": out.get("total_cost"), "stops": out.get("stops", [])}
    if not args.one_way and out.get("feasible") and out.get("soc_arrive", 0) < args.reserve_pct + 15:
        # landing on the arrival floor leaves too little to reach the first
        # charger on the way home; ask for a bigger buffer and re-solve
        for bump in (25.0, 35.0, 45.0):
            bumped = solve_plan(
                args.src,
                args.dst,
                depart=args.depart,
                soc=args.soc,
                memberships=memberships,
                speed=args.speed,
                max_off=args.max_off,
                min_kw=args.min_kw,
                reserve_pct=args.reserve_pct,
                arrive_pct=max(args.arrive_pct, bump),
                max_soc=args.max_soc,
                usable=args.usable,
                range_mi=args.range_mi,
                veh=vehicle(args.vehicle),
                avg_kw=args.avg_kw,
                highway_factor=args.highway_factor,
                vot=args.vot,
                stop_overhead=args.stop_overhead,
                min_stop_kwh=args.min_stop_kwh,
                via=args.via,
                temp_c=args.temp,
                auto_weather=args.auto_weather,
                include_tesla_only=args.include_tesla_only,
                strict_hours=args.strict_hours,
                include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
                cache=cache,
            )
            if not bumped.get("feasible"):
                # keep the previous feasible `out`: an infeasible bump must not
                # overwrite it (that skipped the return leg and reported the
                # outbound-only cost as the trip cost)
                break
            out = bumped
            res["out"] = out
            res["cost"] = out.get("total_cost")
            res["stops"] = out.get("stops", [])
            if out.get("soc_arrive", 0) >= args.reserve_pct + 15:
                break
    if not args.one_way and out.get("feasible"):
        # return leg starts on whatever SoC the outbound arrived with
        back = solve_plan(
            args.dst,
            args.src,
            depart=args.return_time,
            soc=out["soc_arrive"],
            memberships=memberships,
            speed=args.speed,
            max_off=args.max_off,
            min_kw=args.min_kw,
            reserve_pct=args.reserve_pct,
            arrive_pct=args.arrive_pct,
            max_soc=args.max_soc,
            usable=args.usable,
            range_mi=args.range_mi,
            veh=vehicle(args.vehicle),
            avg_kw=args.avg_kw,
            highway_factor=args.highway_factor,
            vot=args.vot,
            stop_overhead=args.stop_overhead,
            min_stop_kwh=args.min_stop_kwh,
            via=list(reversed(args.via or [])),
            temp_c=args.temp,
            auto_weather=args.auto_weather,
            include_tesla_only=args.include_tesla_only,
            strict_hours=args.strict_hours,
            include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
            cache=cache,
        )
        res["back"] = back
        if back.get("feasible") and out.get("total_cost") is not None:
            res["cost"] = round(out["total_cost"] + back["total_cost"], 2)
            res["stops"] = out.get("stops", []) + back.get("stops", [])
        else:
            res["cost"] = None
    return res


def cmd_trip(args):
    """Should you buy a membership for THIS trip? Plans the trip with and
    without each candidate membership and compares the bill to the fee."""
    cache = load_geo()
    have = set(x.strip().lower() for x in (args.member or "").split(",") if x.strip())
    # existing memberships stay in the baseline: they are sunk cost, so the
    # question is "does adding X pay", not "does X beat having nothing"
    base_m = set(have)

    base = _legs(args, base_m, cache)
    if not base["out"].get("feasible"):
        if args.json:
            print(json.dumps({"feasible": False, "reason": base["out"].get("reason", "check the route/params")}))
            return
        print("no feasible plan: %s" % base["out"].get("reason", "check the route/params"))
        return
    if base["cost"] is None:
        if args.json:
            print(json.dumps({"feasible": False, "reason": "return leg unreachable from the arrival SoC"}))
            return
        print(
            "outbound is fine but the return leg is not reachable from the "
            "arrival SoC - try --arrive-pct 25 (charge more before you stop) "
            "or --one-way"
        )
        return
    base_cost = base["cost"]

    rows = []
    for plan in CANDIDATE_PLANS:
        if plan in have:
            continue
        got = _legs(args, base_m | {plan}, cache)
        if got["cost"] is None:
            continue
        fee = MEMBERSHIPS[plan]["fee"]
        save = round(base_cost - got["cost"], 2)
        rows.append(
            {
                "plan": plan,
                "label": MEMBERSHIPS[plan]["label"],
                "fee": fee,
                "cost": got["cost"],
                "save": save,
                "net": round(save - fee, 2),
                "worth": save > fee,
                "kwh": round(
                    got["out"].get("kwh_added", 0)
                    + (got["back"].get("kwh_added", 0) if got.get("back") else 0),
                    1,
                ),
                "stops": len(got["stops"]),
            }
        )
    rows.sort(key=lambda r: -r["net"])

    # best COMBINATION: plans are not additive (they all discount the same
    # stops), so test every subset of the paying plans and keep the best net.
    pay = [r["plan"] for r in rows if r["worth"]]
    combo = None
    if len(pay) > 1:
        import itertools

        for k in range(2, len(pay) + 1):
            for sub in itertools.combinations(pay, k):
                got = _legs(args, base_m | set(sub), cache)
                if got["cost"] is None:
                    continue
                fees = sum(MEMBERSHIPS[p]["fee"] for p in sub)
                net = round(base_cost - got["cost"] - fees, 2)
                if combo is None or net > combo["net"]:
                    combo = {
                        "plans": list(sub),
                        "cost": got["cost"],
                        "save": round(base_cost - got["cost"], 2),
                        "fees": fees,
                        "net": net,
                    }

    if args.json:
        print(
            json.dumps(
                {
                    "base_cost": base_cost,
                    "one_way": args.one_way,
                    "rows": rows,
                    "combo": combo,
                    "base_stops": base["stops"],
                },
                indent=1,
            )
        )
        return

    print(
        "%s%s | depart %s%s | start SoC %d%% | %s: $%.2f (%d stops)"
        % (
            args.src,
            " <-> " + args.dst if not args.one_way else " -> " + args.dst,
            args.depart,
            "" if args.one_way else ", back " + args.return_time,
            args.soc,
            ("with " + ",".join(sorted(base_m))) if base_m else "no memberships",
            base_cost,
            len(base["stops"]),
        )
    )
    print("%-34s %7s %9s %9s %9s %6s" % ("membership", "fee/mo", "trip cost", "saves", "net", "worth"))
    for r in rows:
        print(
            "%-34s %7.2f %9.2f %9.2f %9.2f %6s"
            % (r["label"], r["fee"], r["cost"], r["save"], r["net"], "YES" if r["worth"] else "no")
        )
    best_single = max([r["net"] for r in rows], default=0)
    if combo and combo["net"] > best_single + 0.01:
        print(
            "\nbest combo %s: $%.2f trip, saves $%.2f, fees $%.2f, net $%.2f"
            % ("+".join(combo["plans"]), combo["cost"], combo["save"], combo["fees"], combo["net"])
        )
    winners = [r for r in rows if r["worth"]]
    if combo and combo["net"] > best_single + 0.01:
        print("\nbest: %s together, net +$%.2f vs no membership" % ("+".join(combo["plans"]), combo["net"]))
        print("subscribe for one month, cancel after - the fee is monthly, not per trip")
    elif winners:
        top = winners[0]
        print(
            "\nbest: %s alone, net +$%.2f (trip $%.2f vs $%.2f without)"
            % (top["label"], top["net"], top["cost"], base_cost)
        )
        print("the others overlap - they discount the same stops, so only one pays")
        if top["fee"] > 0:
            print("subscribe for one month, cancel after - the fee is monthly, not per trip")
        else:
            print("free to open - no subscription, so it pays from the first session")
    else:
        print("\nno membership pays for itself on this trip - charge at the cheapest stops as-is")
    if args.show_plan:
        for leg, name in ((base["out"], "out"), (base.get("back"), "back")):
            if not leg or not leg.get("stops"):
                continue
            print("\n%s (no membership):" % name)
            for s in leg["stops"]:
                print(
                    "  mile %5.1f  %-32s %5.3f $/kWh  %5.1f kWh  $%5.2f"
                    % (s["mile"], (s["name"] or "")[:32], s["rate"], s["kwh"], s["cost"])
                )


# ------------------------------------------------------------------- worth ----


def cmd_worth(args):
    """Does a membership pay for itself? Break-even kWh/month and miles/month
    from the public-vs-member delta at the stations near you."""
    cache = load_geo()
    pt = parse_place(args.at, cache)
    plan = args.plan.lower()
    if plan not in MEMBERSHIPS:
        raise SystemExit("unknown plan %r - pick one of: %s" % (plan, ", ".join(sorted(MEMBERSHIPS))))
    m = MEMBERSHIPS[plan]
    fee = m["fee"]
    pct = m.get("pct") or 0.0
    want_net = {"tesla": "tesla", "rivian": "rivian"}.get(plan)
    minute = hhmm(args.hour)
    rows = []
    for st in merged_stations():
        if not st.get("lat"):
            continue
        if access_of(st) == "tesla_only" and not args.include_tesla_only:
            continue
        if access_of(st) == "restricted" and not getattr(args, "include_restricted", False):
            continue
        d = hav(pt, (st["lat"], st["lon"]))
        if d > args.radius:
            continue
        pub = None
        mem = None
        night_pub = night_mem = None
        if want_net:
            # Tesla/RAN: the plan discounts the whole bill, so use the
            # public-vs-member pair straight off the station (or the tracks)
            if want_net == "tesla" and st.get("network") != "Tesla":
                continue
            if want_net == "rivian" and "Rivian" not in (st.get("network") or ""):
                continue
            tracks = st.get("_tracks") or {}
            if "member" in tracks and "public" in tracks:
                pub = window_rate(tracks["public"].get("schedule") or [], minute)
                mem = window_rate(tracks["member"].get("schedule") or [], minute)
                night_pub = window_rate(tracks["public"].get("schedule") or [], 180)
                night_mem = window_rate(tracks["member"].get("schedule") or [], 180)
            elif st.get("member_price") is not None:
                pub, mem = st.get("price_per_kwh"), st.get("member_price")
                night_pub, night_mem = pub, mem
            else:
                continue
        elif pct:
            # percentage plans (EA Pass+, EVgo Plus/PlusMax, Walmart+): the
            # discount applies to whatever the station charges at that hour
            if plan == "ea" and "electrify" not in (st.get("network") or "").lower():
                continue
            if plan in ("evgo", "evgoplusmax") and (st.get("network") or "").lower() != "evgo":
                continue
            if plan == "walmart" and (st.get("network") or "").lower() != "walmart":
                continue
            rate, _track, _notes = base_rate(st, minute, set())
            if rate is None:
                continue
            pub = rate
            mem = rate * (1 - pct)
            night = base_rate(st, 180, set())[0]
            if night is not None:
                night_pub, night_mem = night, night * (1 - pct)
        if pub is None or mem is None:
            continue
        delta = pub - mem
        if delta <= 0:
            continue
        kwh_be = fee / delta if fee else 0
        rows.append(
            {
                "name": st.get("name"),
                "network": st.get("network"),
                "mi": round(d, 1),
                "public": round(pub, 3),
                "member": round(mem, 3),
                "delta": round(delta, 3),
                "kwh_breakeven": round(kwh_be, 1),
                "miles_breakeven": round(kwh_be / (R2["billed_kwh_per_100mi"] / 100.0), 0),
                "night_public": round(night_pub, 3) if night_pub else None,
                "night_member": round(night_mem, 3) if night_mem else None,
                "night_delta": round(night_pub - night_mem, 3) if night_pub and night_mem else None,
            }
        )
    rows.sort(key=lambda r: r["kwh_breakeven"])
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    print("%s: $%.2f/mo | near %s (%.0f mi) | hour %s" % (m["label"], fee, args.at, args.radius, args.hour))
    if not rows:
        if plan == "chargepoint":
            print(
                "ChargePoint's account is free and its benefit is the session fee "
                "($0.49 for account holders vs $0.99 for guests), not a per-kWh "
                "discount - there is no kWh break-even to compute. Use `plan` or "
                "`trip` with --member chargepoint to see the saving."
            )
            return
        if not pct and not want_net:
            print("%s has no per-kWh discount to break even on" % m["label"])
            return
        print(
            "no %s stations within %.0f mi - nothing to compute a break-even from" % (m["label"], args.radius)
        )
        return
    print(
        "%-40s %5s %7s %7s %7s %9s %9s"
        % ("station", "mi", "public", "member", "delta", "kWh/mo BE", "mi/mo BE")
    )
    for r in rows:
        print(
            "%-40s %5.1f %7.3f %7.3f %7.3f %9.1f %9.0f"
            % (
                (r["name"] or "")[:40],
                r["mi"],
                r["public"],
                r["member"],
                r["delta"],
                r["kwh_breakeven"],
                r["miles_breakeven"],
            )
        )
        if r["night_delta"]:
            print(
                "      overnight: public %.3f member %.3f (delta %.3f)"
                % (r["night_public"], r["night_member"], r["night_delta"])
            )


# ------------------------------------------------------------------- speed ----


def cmd_speed(args):
    """Which cruising speed is cheapest all-in? Sweeps --speed and adds the
    driving time (at --vot) to the charging bill, because going slower saves
    energy but costs hours. Without the drive-time term every speed looks
    worse than the last."""
    rows = []
    try:
        speeds = [int(x) for x in args.speeds.split(",") if x.strip()]
    except ValueError:
        raise SystemExit("bad --speeds %r - comma-separated mph, e.g. 60,68,75" % args.speeds) from None
    for v in speeds:
        r = solve_plan(
            args.src,
            args.dst,
            depart=args.depart,
            soc=args.soc,
            memberships=args.member.split(","),
            speed=v,
            max_off=args.max_off,
            min_kw=args.min_kw,
            reserve_pct=args.reserve_pct,
            arrive_pct=args.arrive_pct,
            max_soc=args.max_soc,
            usable=args.usable,
            range_mi=args.range_mi,
            veh=vehicle(args.vehicle),
            avg_kw=args.avg_kw,
            highway_factor=args.highway_factor,
            vot=args.vot,
            stop_overhead=args.stop_overhead,
            min_stop_kwh=args.min_stop_kwh,
            via=args.via,
            temp_c=args.temp,
            auto_weather=args.auto_weather,
            include_tesla_only=args.include_tesla_only,
            strict_hours=args.strict_hours,
            include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
        )
        if not r["feasible"]:
            rows.append({"speed": v, "feasible": False})
            continue
        drive_h = r["route_mi"] / v
        charge_h = (r.get("charge_min", 0) + args.stop_overhead * len(r["stops"])) / 60.0
        money = r.get("total_cost", r["cost"])
        rows.append(
            {
                "speed": v,
                "feasible": True,
                "money": money,
                "stops": len(r["stops"]),
                "kwh": r["kwh_added"],
                "charge_min": r["charge_min"],
                "drive_h": round(drive_h, 2),
                "total_h": round(drive_h + charge_h, 2),
                "all_in": round(money + (drive_h + charge_h) * args.vot, 2),
            }
        )
    ok = [r for r in rows if r.get("feasible")]
    best = min(ok, key=lambda r: r["all_in"]) if ok else None
    if args.json:
        print(json.dumps({"rows": rows, "best_speed": best["speed"] if best else None}, indent=1))
        return
    print(
        "%s -> %s | depart %s | $%.0f/hr | arrive >= %.0f%%"
        % (args.src, args.dst, args.depart, args.vot, args.arrive_pct)
    )
    print(
        "%6s %8s %6s %9s %8s %8s %9s"
        % ("mph", "charge$", "stops", "drive h", "chg min", "total h", "all-in $")
    )
    for r in rows:
        if not r.get("feasible"):
            print("%6d   no feasible plan" % r["speed"])
            continue
        mark = "  <- best" if best and r["speed"] == best["speed"] else ""
        print(
            "%6d %8.2f %6d %9.2f %8.0f %8.2f %9.2f%s"
            % (
                r["speed"],
                r["money"],
                r["stops"],
                r["drive_h"],
                r["charge_min"],
                r["total_h"],
                r["all_in"],
                mark,
            )
        )
    if best:
        print(
            "\nbest all-in: %d mph (%.2f h door to door, $%.2f)"
            % (best["speed"], best["total_h"], best["all_in"])
        )


# ----------------------------------------------------------------- compare ----


def cmd_compare(args):
    """Price several corridors between the same endpoints and rank them.

    Each entry is a waypoint string; "direct" means no waypoint. Answers
    "is the Lexington detour cheaper than the direct route once charging and
    time are counted" without hand-running `plan` twice.
    """
    opts = args.corridors or ["direct"]
    rows = []
    for c in opts:
        via = None if c.lower() in ("direct", "-", "") else [x.strip() for x in c.split(">") if x.strip()]
        r = solve_plan(
            args.src,
            args.dst,
            depart=args.depart,
            soc=args.soc,
            memberships=args.member.split(","),
            speed=args.speed,
            max_off=args.max_off,
            min_kw=args.min_kw,
            reserve_pct=args.reserve_pct,
            arrive_pct=args.arrive_pct,
            max_soc=args.max_soc,
            usable=args.usable,
            range_mi=args.range_mi,
            veh=vehicle(args.vehicle),
            avg_kw=args.avg_kw,
            highway_factor=args.highway_factor,
            vot=args.vot,
            stop_overhead=args.stop_overhead,
            min_stop_kwh=args.min_stop_kwh,
            via=via,
            temp_c=args.temp,
            auto_weather=args.auto_weather,
            include_tesla_only=args.include_tesla_only,
            strict_hours=args.strict_hours,
            include_dealers=args.include_dealers,
        include_restricted=getattr(args, "include_restricted", False),
        )
        if not r["feasible"]:
            rows.append({"corridor": c, "feasible": False, "reason": r.get("reason")})
            continue
        drive_h = r["route_mi"] / args.speed
        charge_h = (r.get("charge_min", 0) + args.stop_overhead * len(r["stops"])) / 60.0
        rows.append(
            {
                "corridor": c,
                "feasible": True,
                "route_mi": r["route_mi"],
                "stops": len(r["stops"]),
                "money": r.get("total_cost", r["cost"]),
                "charge_min": r["charge_min"],
                "drive_h": round(drive_h, 2),
                "total_h": round(drive_h + charge_h, 2),
                "all_in": round(r.get("total_cost", r["cost"]) + (drive_h + charge_h) * args.vot, 2),
                "stop_names": [s["name"] for s in r["stops"]],
            }
        )
    ok = [r for r in rows if r.get("feasible")]
    best = min(ok, key=lambda r: r["all_in"]) if ok else None
    if args.json:
        print(json.dumps({"rows": rows, "best": best["corridor"] if best else None}, indent=1))
        return
    print(
        "%s -> %s | depart %s | $%.0f/hr | memberships: %s"
        % (args.src, args.dst, args.depart, args.vot, args.member or "none")
    )
    print(
        "%-26s %7s %6s %8s %8s %8s %9s"
        % ("corridor", "mi", "stops", "charge$", "drive h", "total h", "all-in $")
    )
    for r in rows:
        if not r.get("feasible"):
            print("%-26s   infeasible: %s" % (r["corridor"][:26], r.get("reason", "")[:60]))
            continue
        mark = "  <- best" if best and r["corridor"] == best["corridor"] else ""
        print(
            "%-26s %7.1f %6d %8.2f %8.2f %8.2f %9.2f%s"
            % (
                r["corridor"][:26],
                r["route_mi"],
                r["stops"],
                r["money"],
                r["drive_h"],
                r["total_h"],
                r["all_in"],
                mark,
            )
        )
    if best:
        print(
            "\nbest: %s (%d stops, %.2f h door to door, $%.2f all-in)"
            % (best["corridor"], best["stops"], best["total_h"], best["all_in"])
        )
        for n in best["stop_names"]:
            print("   - %s" % n)


# -------------------------------------------------------------------- main ----


def cmd_fetch(args):
    states = [s.strip() for s in args.states.split(",") if s.strip()]
    if states and states[0].upper() in ("ALL", "US"):
        states = ["ALL"]
    # a state-scoped fetch REPLACES the cache: long routes then die on the
    # state border. Warn and say how to restore the national file.
    if states != ["ALL"]:
        try:
            old = load_feed()
            old_states = set(old.get("states") or [])
            if (
                old_states
                and not set(s.upper() for s in states) >= old_states
                and not getattr(args, "json", False)
            ):
                print(
                    "note: replacing %d states with %s - long trips outside these "
                    "states will be infeasible (use --states ALL to restore)"
                    % (len(old_states), ",".join(states))
                )
        except SystemExit:
            pass
    if not getattr(args, "json", False):
        print("fetching %s" % ",".join(states))
    out = fetch_feed(states, quiet=getattr(args, "json", False))
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "path": FEED_PATH,
                    "states": out["states"],
                    "stations": len(out["stations"]),
                    "fetched_at": out["fetched_at"],
                },
                indent=1,
            )
        )
        return
    print("wrote %s (%d stations, %s)" % (FEED_PATH, len(out["stations"]), out["fetched_at"]))


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("fetch")
    p.add_argument("--states", default="OH,KY,IN", help="state codes, or ALL for the national file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("near")
    p.add_argument("--at", required=True)
    p.add_argument("--hour", default="12", help="local hour HH or HH:MM")
    p.add_argument("--radius", type=float, default=8)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--kwh", type=float, default=60)
    p.add_argument("--member", default="", help="comma list: tesla,ea,evgo,evgoplusmax,walmart,chargepoint,rivian")
    p.add_argument("--via", action="append", metavar="PLACE", help="waypoint to force a corridor, repeatable")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--links", action="store_true", help="print a Google Maps link per station")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_near)

    p = sub.add_parser("rank")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst", required=True)
    p.add_argument("--depart", default="12:00")
    p.add_argument("--speed", type=float, default=68)
    p.add_argument("--max-off", type=float, default=3.0)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--kwh", type=float, default=60)
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--member", default="")
    p.add_argument("--via", action="append", metavar="PLACE", help="waypoint to force a corridor, repeatable")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--links", action="store_true", help="print a Google Maps link per station")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_rank)

    p = sub.add_parser("plan")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst", required=True)
    p.add_argument("--depart", default="12:00")
    p.add_argument("--speed", type=float, default=68)
    p.add_argument("--max-off", type=float, default=3.0)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--soc", type=float, default=90)
    p.add_argument("--reserve-pct", type=float, default=10)
    p.add_argument("--arrive-pct", type=float, default=15)
    p.add_argument("--max-soc", type=float, default=DEFAULT_MAX_SOC)
    p.add_argument("--vehicle", default=None, help="preset: r2, model-y, ioniq-5, ev6, mach-e, equinox")
    p.add_argument("--usable", type=float, default=None)
    p.add_argument("--range-mi", type=float, default=None, help="calibrate consumption to this range (default: the speed curve)")
    p.add_argument("--avg-kw", type=float, default=None, help="average DC power (default: the vehicle preset)")
    p.add_argument("--min-stop-kwh", type=float, default=5, help="drop stops smaller than this (bucket-floor artifacts)")
    p.add_argument("--vot", type=float, default=25, help="value of time, $/hour, used to weigh charge time against cost")
    p.add_argument("--stop-overhead", type=float, default=4, help="fixed minutes per stop (pull in, plug in, authenticate)")
    p.add_argument("--highway-factor", type=float, default=1.0, help="extra multiplier on the speed curve (1.0 = curve is the truth)")
    p.add_argument("--temp", type=float, default=None, help="ambient air temp in C (overrides --auto-weather)")
    p.add_argument("--auto-weather", action="store_true", help="look up forecast temp at the route midpoint (Open-Meteo, keyless)")
    p.add_argument("--plan-kwh", type=float, default=55, help="typical kWh per stop, used to amortize detour cost")
    p.add_argument("--member", default="")
    p.add_argument("--via", action="append", metavar="PLACE", help="waypoint to force a corridor, repeatable")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--links", action="store_true", help="print a Google Maps link per stop")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("worth")
    p.add_argument("--at", required=True)
    p.add_argument("--plan", default="tesla", help="tesla|ea|evgo|evgoplusmax|walmart")
    p.add_argument("--hour", default="12:00")
    p.add_argument("--radius", type=float, default=20)
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_worth)

    p = sub.add_parser("trip")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst", required=True)
    p.add_argument("--depart", default="12:00")
    p.add_argument("--return", dest="return_time", default="17:00", help="return-leg departure time")
    p.add_argument("--one-way", action="store_true", help="plan only the outbound leg")
    p.add_argument("--soc", type=float, default=90)
    p.add_argument("--speed", type=float, default=68)
    p.add_argument("--max-off", type=float, default=3.0)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--reserve-pct", type=float, default=10)
    p.add_argument("--arrive-pct", type=float, default=15)
    p.add_argument("--max-soc", type=float, default=DEFAULT_MAX_SOC)
    p.add_argument("--vehicle", default=None, help="preset: r2, model-y, ioniq-5, ev6, mach-e, equinox")
    p.add_argument("--usable", type=float, default=None)
    p.add_argument("--range-mi", type=float, default=None, help="calibrate consumption to this range (default: the speed curve)")
    p.add_argument("--avg-kw", type=float, default=None, help="average DC power (default: the vehicle preset)")
    p.add_argument("--vot", type=float, default=25)
    p.add_argument("--stop-overhead", type=float, default=4, help="fixed minutes per stop")
    p.add_argument("--min-stop-kwh", type=float, default=5, help="drop stops smaller than this")
    p.add_argument("--highway-factor", type=float, default=1.0)
    p.add_argument("--temp", type=float, default=None, help="ambient air temp in C (overrides --auto-weather)")
    p.add_argument("--auto-weather", action="store_true", help="look up forecast temp at the route midpoint (Open-Meteo, keyless)")
    p.add_argument("--member", default="", help="memberships you already have")
    p.add_argument("--via", action="append", metavar="PLACE", help="waypoint to force a corridor, repeatable")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--show-plan", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_trip)

    p = sub.add_parser("speed")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst", required=True)
    p.add_argument("--speeds", default="55,60,65,68,70,72,75,78,80")
    p.add_argument("--depart", default="12:00")
    p.add_argument("--soc", type=float, default=90)
    p.add_argument("--max-off", type=float, default=3.0)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--reserve-pct", type=float, default=10)
    p.add_argument("--arrive-pct", type=float, default=15)
    p.add_argument("--max-soc", type=float, default=DEFAULT_MAX_SOC)
    p.add_argument("--vehicle", default=None, help="preset: r2, model-y, ioniq-5, ev6, mach-e, equinox")
    p.add_argument("--usable", type=float, default=None)
    p.add_argument("--range-mi", type=float, default=None, help="calibrate consumption to this range (default: the speed curve)")
    p.add_argument("--avg-kw", type=float, default=None, help="average DC power (default: the vehicle preset)")
    p.add_argument("--vot", type=float, default=25)
    p.add_argument("--stop-overhead", type=float, default=4)
    p.add_argument("--min-stop-kwh", type=float, default=5)
    p.add_argument("--highway-factor", type=float, default=1.0)
    p.add_argument("--temp", type=float, default=None, help="ambient air temp in C (overrides --auto-weather)")
    p.add_argument("--auto-weather", action="store_true", help="look up forecast temp at the route midpoint (Open-Meteo, keyless)")
    p.add_argument("--member", default="")
    p.add_argument("--via", action="append", metavar="PLACE", help="waypoint to force a corridor, repeatable")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_speed)

    p = sub.add_parser("compare")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst", required=True)
    p.add_argument("--corridors", action="append", metavar="[A>B|direct]",
                   help="waypoints separated by >, or 'direct'; repeatable")
    p.add_argument("--depart", default="12:00")
    p.add_argument("--soc", type=float, default=90)
    p.add_argument("--speed", type=float, default=68)
    p.add_argument("--max-off", type=float, default=3.0)
    p.add_argument("--min-kw", type=float, default=50)
    p.add_argument("--reserve-pct", type=float, default=10)
    p.add_argument("--arrive-pct", type=float, default=15)
    p.add_argument("--max-soc", type=float, default=DEFAULT_MAX_SOC)
    p.add_argument("--vehicle", default=None, help="preset: r2, model-y, ioniq-5, ev6, mach-e, equinox")
    p.add_argument("--usable", type=float, default=None)
    p.add_argument("--range-mi", type=float, default=None, help="calibrate consumption to this range (default: the speed curve)")
    p.add_argument("--avg-kw", type=float, default=None, help="average DC power (default: the vehicle preset)")
    p.add_argument("--vot", type=float, default=25)
    p.add_argument("--stop-overhead", type=float, default=4)
    p.add_argument("--min-stop-kwh", type=float, default=5)
    p.add_argument("--highway-factor", type=float, default=1.0)
    p.add_argument("--temp", type=float, default=None, help="ambient air temp in C (overrides --auto-weather)")
    p.add_argument("--auto-weather", action="store_true", help="look up forecast temp at the route midpoint (Open-Meteo, keyless)")
    p.add_argument("--member", default="")
    p.add_argument("--include-tesla-only", action="store_true")
    p.add_argument("--strict-hours", action="store_true", help="skip stations with unparseable hours (default: treat them as open)")
    p.add_argument("--include-dealers", action="store_true")
    p.add_argument("--include-restricted", action="store_true", help="keep sites whose hours say fleet/employee/customer-only (default: skip)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_compare)

    args = ap.parse_args()
    # validate --member up front: an unknown plan name used to be ignored
    # silently, which made a typo look like "no membership discount"
    member = getattr(args, "member", None)
    if member:
        known = set(MEMBERSHIPS)
        bad = [m.strip() for m in member.split(",") if m.strip() and m.strip().lower() not in known]
        if bad:
            raise SystemExit(
                "unknown membership %r - pick from: %s" % (",".join(bad), ", ".join(sorted(known)))
            )
    args.func(args)


if __name__ == "__main__":
    main()
