#!/usr/bin/env python3
"""Performance benchmarks for ev_route.py.

Stdlib only (time.perf_counter). Network-free: the DP runs against a synthetic
corridor so numbers are comparable run to run.

Run:  python3 tests/bench_ev_route.py
      ... --json            machine-readable
      ... --repeat 5        best-of-N per benchmark
"""

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import ev_route as E  # noqa: E402

USABLE = E.R2["usable_kwh"]


def _station(name, price=0.40, ports=8, kw=250):
    return {
        "name": name,
        "network": "ChargePoint",
        "lat": 39.1,
        "lon": -84.4,
        "max_kw": kw,
        "dc_ports": ports,
        "hours": "24 hours daily",
        "price_per_kwh": price,
        "member_price": None,
        "open_to_non_tesla": True,
        "last_confirmed": "2026-12-01",
        "time_of_day": [],
    }


def _corridor(n_stops=40, total_mi=900.0):
    """Synthetic corridor with n_stops evenly spaced stations."""
    stops = []
    for i in range(n_stops):
        mile = total_mi * (i + 1) / (n_stops + 1)
        stops.append((mile, 0.0, _station("S%d" % i, price=0.35 + 0.005 * (i % 10))))

    def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None):
        return [(-84.4, 39.1), (-84.4, 39.1)], total_mi, stops

    return ctx


def _timeit(fn, repeat):
    best = float("inf")
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def bench(repeat=3):
    saved = E._route_ctx
    out = []
    try:
        # --- pure functions ------------------------------------------------
        out.append(
            (
                "kwh_per_100mi x10000",
                _timeit(lambda: [E.kwh_per_100mi(v) for _ in range(200) for v in range(40, 90)], repeat),
            )
        )
        out.append(
            (
                "hav x100000",
                _timeit(lambda: [E.hav((39.1, -84.4), (39.2, -84.3)) for _ in range(100_000)], repeat),
            )
        )
        out.append(("hhmm x100000", _timeit(lambda: [E.hhmm("07:30") for _ in range(100_000)], repeat)))
        out.append(
            (
                "effective_rate x100000",
                _timeit(
                    lambda: [E.effective_rate(_station("S"), 720, {"walmart"}) for _ in range(100_000)],
                    repeat,
                ),
            )
        )

        # --- DP ------------------------------------------------------------
        E._route_ctx = _corridor(40, 900.0)
        out.append(("solve_plan 900mi/40stops", _timeit(lambda: E.solve_plan("A", "B", soc=95), repeat)))
        E._route_ctx = _corridor(120, 2000.0)
        out.append(("solve_plan 2000mi/120stops", _timeit(lambda: E.solve_plan("A", "B", soc=95), repeat)))

        # --- projection (the hot path that used to be O(n*m)) ---------------
        geom = [(-84.4 + i * 0.0005, 39.1 + i * 0.0002) for i in range(4000)]
        cum = [i * 0.04 for i in range(4000)]
        pts = [(39.1 + i * 0.0003, -84.4 + i * 0.0002) for i in range(200)]
        out.append(("project_many 200pts/4000geom", _timeit(lambda: E.project_many(geom, cum, pts), repeat)))
        out.append(("project linear 1pt/4000geom", _timeit(lambda: E.project(geom, cum, pts[0]), repeat)))
    finally:
        E._route_ctx = saved
    return out


def main():
    repeat = 3
    as_json = "--json" in sys.argv
    if "--repeat" in sys.argv:
        repeat = int(sys.argv[sys.argv.index("--repeat") + 1])
    rows = bench(repeat)
    if as_json:
        print(json.dumps([{"name": n, "seconds": round(s, 6)} for n, s in rows], indent=1))
        return
    print("ev_route benchmarks (best of %d, synthetic corridor, no network)" % repeat)
    print("%-34s %10s" % ("benchmark", "seconds"))
    for name, secs in rows:
        print("%-34s %10.4f" % (name, secs))


if __name__ == "__main__":
    main()
