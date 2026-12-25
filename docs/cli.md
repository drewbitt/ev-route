# CLI reference

Every subcommand takes `--json`, except `fetch` where it suppresses the
progress lines. Output is stable for the same input and the same cached feed.

## Subcommands

### fetch

```
ev_route.py fetch [--states OH,KY,IN] [--json]
```

Downloads the free US price feed into `$EV_ROUTE_CACHE/feed.json`. Run once
before anything else. `--states ALL` is the national file (~17k stations). A
state list replaces the cache, so long routes then die at the border.

The default is `--states OH,KY,IN`, not the national file. Pass `--states ALL`
for trips outside the Midwest.

### near

```
ev_route.py near --at PLACE [--hour 12] [--radius 8] [--min-kw 50] [--kwh 60]
```

Stations around a point, no route needed. `--at` takes a city, an address, or
`lat,lon`. `--hour` is local time, `HH` or `HH:MM`. `--kwh` is the fill size the
`$fill` column prices. `--via` is accepted but ignored here.

### rank

```
ev_route.py rank --from A --to B [--depart 12:00] [--speed 68] [--max-off 3]
                 [--top 15] [--kwh 60]
```

Stations within `--max-off` miles of an OSRM route, priced at the hour you would
arrive, plus detour cost. Ranked by the cost to add `--kwh`.

### plan

```
ev_route.py plan --from A --to B [--depart 12:00] [--soc 90] [--max-soc 80]
                 [--arrive-pct 15] [--reserve-pct 10] [--speed 68]
                 [--vehicle NAME] [--vot 25]
```

The charge plan: a shortest path over (station, state of charge) states. Picks
stops by price at the arrival hour and charges for the minutes each stop costs.

| flag | default | meaning |
|---|---|---|
| `--depart` | 12:00 | local departure time |
| `--soc` | 90 | starting state of charge, % |
| `--max-soc` | 80 | ceiling at a stop, % |
| `--arrive-pct` | 15 | required charge on arrival, % |
| `--reserve-pct` | 10 | floor never to drop below, % |
| `--speed` | 68 | cruising mph |
| `--max-off` | 3.0 | corridor half-width, miles |
| `--min-kw` | 50 | skip slower chargers |
| `--vot` | 25 | value of time, $/hour |
| `--stop-overhead` | 4 | fixed minutes per stop |
| `--min-stop-kwh` | 5 | drop stops smaller than this |
| `--plan-kwh` | 55 | typical kWh per stop, amortises detour cost |
| `--temp` | none | ambient °C (or `--auto-weather`) |
| `--auto-weather` | off | forecast temp at the route midpoint |
| `--highway-factor` | 1.0 | multiplier on the consumption curve |
| `--vehicle` | `r2` | preset: usable kWh, range, peak kW, highway range |
| `--usable` | from preset | override usable kWh |
| `--range-mi` | none | calibrate consumption to this range (default: the speed curve) |
| `--avg-kw` | from preset | average DC power |

### trip

```
ev_route.py trip --from A --to B [--depart 12:00] [--return 17:00] [--one-way]
                 [--member tesla,ea] [--show-plan]
```

Prices the round trip with and without each membership and nets the monthly fee.
`--member` is what you already have. `--one-way` plans the outbound leg only.
`--show-plan` prints the base plan's stops.

`trip` accepts the same `--soc`, `--max-soc`, `--speed`, `--max-off`, `--min-kw`,
`--vehicle`, `--vot`, `--stop-overhead`, `--min-stop-kwh`, `--highway-factor`,
`--temp`, `--auto-weather`, `--via` and `--member` flags as `plan`.

### worth

```
ev_route.py worth --at PLACE [--plan tesla] [--hour 12] [--radius 20]
```

Membership break-even in kWh/month and miles/month from the public-vs-member
delta at stations near a point. `--plan` takes any of the seven membership keys:
`tesla`, `ea`, `evgo`, `evgoplusmax`, `walmart`, `chargepoint`, `rivian`.
`chargepoint` and `rivian` have no per-kWh discount, so `worth` explains that
instead of printing a break-even.

### compare

```
ev_route.py compare --from A --to B --corridors direct --corridors "Lexington, KY"
```

Prices several corridors between the same endpoints. `--corridors` takes
waypoints joined by `>`, or `direct`; repeat it for more.

### speed

```
ev_route.py speed --from A --to B [--speeds 55,60,65,68,70,72,75,78,80]
```

Sweeps cruising speed and adds drive time at `--vot` to the charging bill.

## Flags shared by most subcommands

| flag | where | meaning |
|---|---|---|
| `--member` | near, rank, plan, trip, speed, compare | comma list: `tesla,ea,evgo,evgoplusmax,walmart,chargepoint,rivian` |
| `--via PLACE` | rank, plan, trip, speed | force a corridor, repeatable (OSRM returns one route) |
| `--include-tesla-only` | near, rank, plan, trip, speed, compare, worth | keep Tesla-only sites |
| `--strict-hours` | near, rank, plan, trip, speed, compare | skip stations with unparseable hours (default: treat as open) |
| `--include-dealers` | near, rank, plan, trip, speed, compare | keep dealership sites (default: skip) |
| `--include-restricted` | near, rank, plan, trip, speed, compare | keep fleet/employee/customer-only sites (default: skip) |
| `--links` | near, rank, plan | print a Google Maps link per station |
| `--json` | all eight | machine-readable output |

## JSON

`plan --json` returns:

```
feasible, route_mi, stops[], soc_arrive, cost, detour_cost, session_fees,
total_cost, time_cost, quality_penalty, objective, charge_min, kwh_added,
temp_c, temp_factor
```

Each stop:

```
mile, off, name, network, rate, track, soc_in, soc_out, kwh, cost,
detour_cost, time_cost, session_fee, charge_min, stop_min, notes,
lat, lon, address, links{google,apple}
```

An infeasible plan still returns JSON, with `feasible: false` and a `reason`:

```
{"feasible": false, "route_mi": 449.0, "stops": [], "soc_arrive": null, ...}
```

`objective` is the number the solver minimises: `total_cost + time_cost +
quality_penalty`. Re-rank on `total_cost` alone, or set `--vot 0` to optimise
money only.

`trip --json` returns `base_cost`, `one_way`, `rows[]` (`plan`, `label`, `fee`,
`cost`, `save`, `net`, `worth`, `kwh`, `stops`), `combo`, `base_stops`. An
infeasible trip returns `{"feasible": false, "reason": ...}`.

`rank --json` returns `{"route_mi": ..., "rows": [...]}`.

`speed --json` returns `{"rows": [...], "best_speed": ...}`.

`compare --json` returns `{"rows": [...], "best": ...}`.

`near --json` and `worth --json` return a flat array of rows.

## Errors

Bad input exits 1 with one line on stderr, for example:

```
unknown vehicle 'bogus' - pick one of: equinox, ev6, ioniq-5, mach-e, model-y, r2
'Toronto, ON' is in Canada - ev-route covers the United States only (the price feed is US-only)
bad time 'abc' - use HH or HH:MM (e.g. 7 or 07:30)
unknown membership 'bogus' - pick from: chargepoint, ea, evgo, evgoplusmax, rivian, tesla, walmart
```

Missing a required flag is argparse's own exit 2 with its usage message.

## Files

- `$EV_ROUTE_CACHE/feed.json` (default `.cache/`) - the cached feed, raw
- `ev_overrides.json` - hand-entered time-of-day and access corrections, merged
  in memory per run; a wheel install ships no overrides
- `NREL_API_KEY` (optional, env or `.env`) - adds the DOE AFDC registry
