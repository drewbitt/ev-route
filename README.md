# ev-route

Cheapest DC fast charging along a drive, and around a point.

It is one stdlib Python file with no API keys. It picks the charging stops,
prices them at the hour you arrive, and answers whether a membership is worth
buying for that particular trip.

United States only: the price feed is US stations, and a place outside it fails
with a message instead of guessing.

## For agents

- Every subcommand takes `--json`, and the same input gives the same output.
- One file, no dependencies. `python3 ev_route.py --help` is the whole surface.
- Each stop carries `lat`, `lon`, and Google and Apple Maps links.
- A plan prints its own objective (money, valued time, quality), so a model can
  re-rank or explain the pick without recomputing anything.
- A bad vehicle or plan name exits non-zero with a one-line message.

## What it does

`plan` is the main one. It solves a shortest path over (station, state of
charge) states, prices every stop at the hour you would arrive, and charges you
for the minutes the stop costs. A cheaper but slower stop does not win by
default.

`trip` answers the membership question for one trip: it prices the round trip
with and without each plan, then nets out the monthly fee. Plans discount the
same stops, so it searches subsets and reports the single best.

The rest:

- `near`: stations near a point, no route needed. Works from a city, an address
  or a `lat,lon` pair.
- `rank`: stations within `--max-off` of a route.
- `worth`: membership break-even in kWh per month and miles per month.
- `compare`: several corridors between the same endpoints.
- `speed`: which cruising speed is cheapest all-in, drive time included.
- `fetch`: cache the free US price feed.

## Use

```bash
python3 ev_route.py fetch --states ALL
python3 ev_route.py plan --from "Cincinnati, OH" --to "Atlanta, GA"
python3 ev_route.py trip --from "Cincinnati, OH" --to "Atlanta, GA" --member tesla,ea
python3 ev_route.py near --at "Chicago, IL" --radius 5 --hour 9
python3 ev_route.py near --at "39.1075,-84.3952" --radius 5
python3 ev_route.py plan --from "A" --to "B" --json
```

## How it prices

Time-of-day windows come from each station's own schedule. Session fees count
once per stop. Dealer lots are skipped unless you ask for them.

Cold weather derates range. Consumption follows `A + B*v^2`, anchored on the EPA
highway cycle and a measured highway range, so `--speed` moves energy as well as
the clock.

`--vehicle` swaps the whole model: usable kWh, range, peak DC power and a
highway range from a 75 mph test rather than the EPA number. Override any single
value with `--usable`, `--range-mi`, `--max-soc`.

Data lives in `$EV_ROUTE_CACHE/feed.json` (default `.cache/`), merged with
`ev_overrides.json`. `NREL_API_KEY` is optional and adds the DOE AFDC registry.

## Layering a decision model

The arithmetic gives you the cheapest option. It cannot tell you which option a
driver would prefer.

The plan keeps money, time and quality as separate fields, so a decision model
can score the trade-off instead of re-deriving it: hand it the stops and their
costs, ask which one fits. Whether a 4-minute top-up beats one long stop is a
preference call, not a price call.

## Tests

```bash
python3 -m unittest discover -s tests
```
