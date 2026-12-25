# ev-route

Cheapest DC fast charging along a drive, and around a point.

One stdlib Python file, no API key required. It picks the charging stops, prices them
at the hour you arrive, and answers whether a membership is worth buying for
that particular trip.

United States only: the price feed is US stations, and a place outside it fails
with a message instead of guessing.

## Run it

Clone and run the file directly:

```bash
python3 ev_route.py fetch --states ALL
python3 ev_route.py plan --from "Cincinnati, OH" --to "Atlanta, GA"
python3 ev_route.py trip --from "Cincinnati, OH" --to "Atlanta, GA" --member tesla,ea
python3 ev_route.py near --at "Chicago, IL" --radius 5 --hour 9
```

Or without cloning, straight from the repo:

```bash
uvx --from git+https://github.com/drewbitt/ev-route.git ev-route fetch --states ALL
uvx --from git+https://github.com/drewbitt/ev-route.git ev-route plan --from "Cincinnati, OH" --to "Atlanta, GA"
```

`uvx --from . ev-route ...` also works inside a checkout, but uv caches the built
package, so pass `--no-cache` after editing or pulling.

Run `fetch` once and the rest reads the cache. Python 3.12 or newer. A checkout
caches in `.cache/` and reads `ev_overrides.json` beside the script; an installed
wheel caches in `$XDG_CACHE_HOME/ev-route` (or `~/.cache/ev-route`) and ships no
overrides, so its time-of-day prices are the raw feed.

## Commands

`plan` is the main one. It solves a shortest path over (station, state of
charge) states, prices every stop at the hour you would arrive, and charges you
for the minutes the stop costs. A cheaper but slower stop does not win by
default.

`trip` answers the membership question for one trip: it prices the round trip
with and without each plan, then nets out the monthly fee.

- `near`: stations near a point, no route needed. City, address, or `lat,lon`.
- `rank`: stations within `--max-off` of a route.
- `worth`: membership break-even in kWh/month and miles/month.
- `compare`: several corridors between the same endpoints.
- `speed`: which cruising speed is cheapest all-in, drive time included.
- `fetch`: cache the free US price feed.

Every flag, every default and the JSON shapes are in
[docs/cli.md](docs/cli.md). `python3 ev_route.py <cmd> --help` lists the flags at
the terminal.

## For agents

- `--json` on every subcommand. An infeasible plan still returns JSON, with
  `feasible: false` and a `reason`.
- One file with no dependencies and nothing to configure before the first run.
- Each stop carries `lat`, `lon`, and Google and Apple Maps links.
- A plan prints its own objective (money, valued time, quality), so you can
  re-rank or explain the pick without recomputing it.
- Bad input exits 1 with one line on stderr.

`plan --json` returns `objective` = `total_cost + time_cost + quality_penalty`,
the number the solver minimises. Re-rank on `total_cost` alone, or pass
`--vot 0` to optimise money only.

## How it prices

Time-of-day windows come from each station's own schedule. Session fees count
once per stop. Dealer lots are skipped unless you ask for them.

Cold weather derates range. Consumption follows `A + B*v^2`, anchored on the EPA
highway cycle and a measured highway range, so `--speed` moves energy as well as
the clock.

`--vehicle` swaps the whole model: usable kWh, range, peak DC power and a
highway range from a 75 mph test rather than the EPA number. Override any single
value with `--usable`, `--range-mi`, `--max-soc`.

Data lives in `$EV_ROUTE_CACHE/feed.json`, or `.cache/` beside the script in a
checkout and `~/.cache/ev-route` when installed as a wheel. `NREL_API_KEY` is
optional and adds the DOE AFDC registry.

## Layering a decision model

The arithmetic gives you the cheapest option. It cannot tell you which option a
driver would prefer.

The plan keeps money, time and quality as separate fields, so a decision model
can score the trade-off instead of re-deriving it: hand it the stops and their
costs, then ask which one fits. Whether a 4-minute top-up beats one long stop
depends on the driver.

## Tests

```bash
python3 -m unittest discover -s tests
```
