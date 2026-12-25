# CLI reference

Every subcommand takes `--json`. Output is stable for the same input.

## Subcommands

### fetch

```
ev_route.py fetch [--states OH,KY,IN | --states ALL]
```

Downloads the free US price feed into `$EV_ROUTE_CACHE/feed.json` and merges
`ev_overrides.json`. Run once before anything else. `--states ALL` is the
national file (~17k stations); a state list replaces the cache, so long routes
then die at the border.

### near

```
ev_route.py near --at PLACE [--hour 12] [--radius 8] [--min-kw 50] [--kwh 60]
```

Stations around a point, no route needed. `--at` takes a city, an address, or
`lat,lon`. `--hour` is local time, `HH` or `HH:MM`. `--kwh` is the fill size the
`$fill` column prices.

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
| `--soc` | 90 | starting state of charge, % |
| `--max-soc` | 80 | ceiling at a stop, % |
| `--arrive-pct` | 15 | required charge on arrival, % |
| `--reserve-pct` | 10 | floor never to drop below, % |
| `--speed` | 68 | cruising mph |
| `--vot` | 25 | value of time, $/hour |
| `--stop-overhead` | 4 | fixed minutes per stop |
| `--min-stop-kwh` | 5 | drop stops smaller than this |
| `--temp` | none | ambient °C (or `--auto-weather`) |
| `--highway-factor` | 1.0 | multiplier on the consumption curve |
| `--vehicle` | built-in default | preset: usable kWh, range, peak kW, highway range |
| `--usable`, `--range-mi`, `--avg-kw` | from preset | override one value |

### trip

```
ev_route.py trip --from A --to B [--depart 12:00] [--return 17:00] [--one-way]
                 [--member tesla,ea]
```

Prices the round trip with and without each membership and nets the monthly fee.
`--member` is what you already have. `--one-way` plans the outbound leg only.

### worth

```
ev_route.py worth --at PLACE [--plan tesla] [--hour 12] [--radius 20]
```

Membership break-even in kWh/month and miles/month from the public-vs-member
delta at stations near a point. `--plan` is one of `tesla`, `ea`, `evgo`,
`evgoplusmax`, `walmart`.

### compare

```
ev_route.py compare --from A --to B --corridors direct --corridors "Lexington, KY"
```

Prices several corridors between the same endpoints. `--corridors` takes
waypoints joined by `>`, or `direct`; repeat it for more.

### speed

```
ev_route.py speed --from A --to B [--speeds 55,60,68,75]
```

Sweeps cruising speed and adds drive time at `--vot` to the charging bill.
Default sweep: `55,60,65,68,70,72,75,78,80`.

## Flags shared by most subcommands

| flag | meaning |
|---|---|
| `--member` | comma list: `tesla,ea,evgo,evgoplusmax,walmart,chargepoint,rivian` |
| `--via PLACE` | force a corridor, repeatable (OSRM returns one route) |
| `--include-tesla-only` | keep Tesla-only sites |
| `--strict-hours` | skip stations with unparseable hours (default: treat as open) |
| `--include-dealers` | keep dealership sites (default: skip) |
| `--include-restricted` | keep fleet/employee/customer-only sites (default: skip) |
| `--links` | print a Google Maps link per station |
| `--json` | machine-readable output |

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

`objective` is the number the solver minimises: `total_cost + time_cost +
quality_penalty`. Re-rank on `total_cost` alone, or set `--vot 0` to optimise
money only.

`trip --json` returns `base_cost`, `one_way`, `rows[]` (`plan`, `label`, `fee`,
`cost`, `save`, `net`, `worth`, `kwh`, `stops`), `combo`, `base_stops`.

`near --json`, `rank --json` and `worth --json` return a flat array of rows.

## Errors

Bad input exits 1 with one line on stderr, for example:

```
unknown vehicle 'bogus' - pick one of: equinox, ev6, ioniq-5, mach-e, model-y, r2
'Toronto, ON' is in Canada - ev-route covers the United States only
```

## Files

- `$EV_ROUTE_CACHE/feed.json` (default `.cache/`) - cached feed + overrides
- `ev_overrides.json` - hand-entered time-of-day and access corrections
- `NREL_API_KEY` (optional, env or `.env`) - adds the DOE AFDC registry
