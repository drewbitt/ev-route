# ev-route

Cheapest DC fast charging along a drive. Stdlib-only Python, no API keys.

Built for agents: every subcommand takes `--json`, every answer is deterministic,
and the whole thing is one file with no dependencies.

## Features

- **plan** - cheapest charge plan for a trip: picks stops by price at the hour you
  arrive, and values your time, so a cheaper-but-slower stop does not win by default.
- **trip** - should you buy a membership for *this* trip? Prices the round trip
  with and without each plan and nets out the monthly fee.
- **near** / **rank** - stations near a place, or within `--max-off` of a route,
  priced at your arrival hour.
- **worth** - membership break-even in kWh/month and miles/month.
- **compare** - price several corridors between the same endpoints.
- **speed** - which cruising speed is cheapest all-in, drive time included.
- Time-of-day pricing, session fees, dealer-site exclusion, cold-weather derate.
- Vehicle presets with real highway range, not just the EPA number.
- JSON always carries `lat`/`lon` and Google/Apple Maps links per stop.

## Use

```bash
python3 ev_route.py fetch --states ALL      # cache the free US price feed
python3 ev_route.py plan --from "Cincinnati, OH" --to "Atlanta, GA"
python3 ev_route.py trip --from "Cincinnati, OH" --to "Atlanta, GA" --member tesla,ea
python3 ev_route.py plan --from "A" --to "B" --json
```

Defaults describe a Rivian R2. `--vehicle` switches the whole model:

```bash
python3 ev_route.py plan --from "Cincinnati, OH" --to "Atlanta, GA" --vehicle model-y
# r2 (default), model-y, ioniq-5, ev6, mach-e, equinox
```

Each preset carries usable kWh, EPA range, peak DC kW, and a **measured**
highway range (Car and Driver's 75-mph test, not the EPA figure) - the R2 is a
box, so it does 260 mi at 75 mph against a 330 mi EPA rating. Consumption is
`A + B*v^2`, anchored on the EPA highway cycle and the measured highway range,
so `--speed` moves energy as well as the clock. Override any single value with
`--usable`, `--range-mi`, `--max-soc`.
Data: `$EV_ROUTE_CACHE/feed.json` (default `.cache/`), merged with
`ev_overrides.json`. `NREL_API_KEY` is optional - it adds the DOE AFDC registry.

## Tests

```bash
python3 -m unittest discover -s tests
```
