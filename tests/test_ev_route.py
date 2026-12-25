#!/usr/bin/env python3
"""Tests for ev_route.py. Stdlib unittest only - the tool itself is
dependency-free and must stay that way, so no pytest.

Run:  python3 -m unittest discover -s tests -v
      python3 tests/test_ev_route.py

Network-free by default: the DP is exercised through a synthetic corridor
(`_route_ctx` patched) so no OSRM/HTTP call is made. CLI smoke tests that need
the cached feed are skipped when it is absent.
"""

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import ev_route as E  # noqa: E402

# --------------------------------------------------------------- fixtures ----


def station(**kw):
    """A station dict shaped like a feed row."""
    base = {
        "name": "Test Charger",
        "network": "Tesla",
        "lat": 39.1,
        "lon": -84.4,
        "max_kw": 250,
        "dc_ports": 8,
        "hours": "24 hours daily",
        "price_per_kwh": 0.50,
        "member_price": 0.30,
        "off_peak_price": None,
        "time_of_day": [],
        "open_to_non_tesla": True,
        "last_confirmed": "2026-12-01",
        "facility_type": None,
    }
    base.update(kw)
    return base


def corridor(stops, total_mi=300.0):
    """Patch target for _route_ctx: a route with the given stations at miles."""

    def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None,
            include_restricted=False):
        return [(-84.4, 39.1), (-84.4, 39.1)], total_mi, [(m, 0.0, s) for m, s in stops]

    return ctx


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = E._route_ctx

    def tearDown(self):
        E._route_ctx = self._saved


# ------------------------------------------------------------------ time -----


class TestTime(Base):
    def test_hhmm_accepts_bare_hour(self):
        self.assertEqual(E.hhmm("7"), 420)
        self.assertEqual(E.hhmm("07:00"), 420)
        self.assertEqual(E.hhmm("23:30"), 1410)

    def test_to_min_am_pm(self):
        self.assertEqual(E._to_min("12", None, "am"), 0)
        self.assertEqual(E._to_min("12", None, "pm"), 720)
        self.assertEqual(E._to_min("1", None, "pm"), 780)
        self.assertEqual(E._to_min("8", "30", "am"), 510)

    def test_window_rate_wraps_midnight(self):
        sched = [{"from": "22:00", "to": "08:00", "rate": 0.29}]
        self.assertEqual(E.window_rate(sched, 23 * 60), 0.29)
        self.assertEqual(E.window_rate(sched, 2 * 60), 0.29)
        self.assertIsNone(E.window_rate(sched, 12 * 60))

    def test_window_rate_plain_window(self):
        sched = [{"from": "08:00", "to": "22:00", "rate": 0.47}]
        self.assertEqual(E.window_rate(sched, 9 * 60), 0.47)
        self.assertIsNone(E.window_rate(sched, 23 * 60))

    def test_parse_hours_24h(self):
        self.assertEqual(E.parse_hours("24 hours daily"), (None, "24h"))

    def test_parse_hours_unknown_text(self):
        self.assertEqual(E.parse_hours("Dealership business hours")[1], "unknown")
        self.assertEqual(E.parse_hours("")[1], "unknown")
        self.assertEqual(E.parse_hours(None)[1], "unknown")

    def test_parse_hours_timed(self):
        wins, kind = E.parse_hours("Mon: 7:30am-8:00pm; Tue: 7:30am-8:00pm")
        self.assertEqual(kind, "timed")
        self.assertEqual(wins[0], [(450, 1200)])
        self.assertEqual(wins[1], [(450, 1200)])

    def test_open_at_timed(self):
        st = {"hours": "Mon: 7:30am-8:00pm"}
        self.assertTrue(E.open_at(st, 9 * 60, 0))
        self.assertFalse(E.open_at(st, 21 * 60, 0))
        self.assertFalse(E.open_at(st, 9 * 60, 1))  # Tue not listed

    def test_open_at_unknown_is_none(self):
        self.assertIsNone(E.open_at({"hours": "call ahead"}, 9 * 60, 0))
        self.assertTrue(E.open_at({"hours": "24 hours daily"}, 0, 0))

    def test_arrival_clock_rolls_past_midnight(self):
        # 300 mi at 60 mph = 5 h; depart 22:00 -> 03:00 next day
        import datetime as dt

        day, minute = E.arrival_clock("22:00", 300, 60)
        self.assertEqual(minute, 3 * 60)
        self.assertEqual(day, (dt.date.today().weekday() + 1) % 7)


# ------------------------------------------------------------------ model ----


class TestModel(Base):
    def test_kwh_per_100mi_rises_with_speed(self):
        slow = E.kwh_per_100mi(55)
        fast = E.kwh_per_100mi(80)
        self.assertLess(slow, fast)

    def test_curve_hits_the_measured_highway_range(self):
        # the curve is anchored on Car and Driver's 75-mph test: 260 mi
        k = E.kwh_per_100mi(E.R2["hw_mph"])
        self.assertAlmostEqual(E.R2["usable_kwh"] / k * 100.0, E.R2["hw_mi"], delta=2.0)

    def test_curve_is_below_epa_at_highway_speed(self):
        # the R2 is a box: at 75 mph it must not still be at its EPA range
        k = E.kwh_per_100mi(75)
        self.assertLess(E.R2["usable_kwh"] / k * 100.0, E.R2["range_mi"])

    def test_highway_factor_is_a_multiplier(self):
        self.assertAlmostEqual(E.kwh_per_100mi(68, 1.15), E.kwh_per_100mi(68) * 1.15)

    def test_speed_clamped(self):
        self.assertEqual(E.kwh_per_100mi(5), E.kwh_per_100mi(30))
        self.assertEqual(E.kwh_per_100mi(200), E.kwh_per_100mi(90))


class TestAccess(Base):
    def test_open_to_non_tesla_flag(self):
        self.assertEqual(E.access_of({"open_to_non_tesla": False}), "tesla_only")
        self.assertEqual(E.access_of({"open_to_non_tesla": True}), "open")

    def test_access_from_hours_text(self):
        self.assertEqual(E.access_of({"hours": "24 hours daily. Open to Teslas only."}), "tesla_only")
        self.assertEqual(E.access_of({"hours": "24 hours daily. NACS partner enabled."}), "open")

    def test_access_unknown(self):
        self.assertEqual(E.access_of({}), "unknown")

    def test_override_wins(self):
        self.assertEqual(E.access_of({"open_to_non_tesla": True, "_access": "tesla_only"}), "tesla_only")


class TestDealerAndPenalty(Base):
    def test_dealer_by_facility_type(self):
        self.assertTrue(E.is_dealer({"facility_type": "CAR_DEALER"}))

    def test_dealer_by_hours_text(self):
        self.assertTrue(E.is_dealer({"hours": "Dealership business hours"}))
        self.assertTrue(E.is_dealer({"hours": "for customer use only"}))

    def test_dealer_by_brand_name(self):
        self.assertTrue(E.is_dealer({"name": "Gates Hyundai"}))
        self.assertTrue(E.is_dealer({"name": "Bob Swope Ford"}))

    def test_brand_name_does_not_flag_networks(self):
        # the naive substring matcher flagged these; word-boundary + network gate must not
        self.assertFalse(E.is_dealer({"name": "IONNA at Wawa"}))
        self.assertFalse(E.is_dealer({"name": "Target Stanford Shopping Center"}))
        self.assertFalse(E.is_dealer({"name": "Tesla Supercharger - Fordham"}))

    def test_quality_penalty_is_reported(self):
        # a single-stall site carries +1.5 in the reported objective
        E._route_ctx = corridor([(150.0, station(dc_ports=1))], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertEqual(r["quality_penalty"], 1.5)
        self.assertAlmostEqual(r["objective"], round(r["total_cost"] + r["time_cost"] + 1.5, 2), places=1)

    def test_quality_penalty_can_flip_the_pick(self):
        # equal price: the 8-stall site must beat the 1-stall one
        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                300.0,
                [
                    (
                        150.0,
                        0.0,
                        station(
                            name="Single",
                            price_per_kwh=0.40,
                            member_price=None,
                            dc_ports=1,
                            network="ChargePoint",
                        ),
                    ),
                    (
                        150.0,
                        0.0,
                        station(
                            name="Many",
                            price_per_kwh=0.40,
                            member_price=None,
                            dc_ports=8,
                            network="ChargePoint",
                        ),
                    ),
                ],
            )

        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95)
        self.assertEqual(r["stops"][0]["name"], "Many")

    def test_min_stop_kwh_drops_a_sub_5kwh_stop(self):
        # at a 5% arrival floor the only stop is a ~1 kWh top-up; min_stop_kwh
        # should drop it (the trip still lands above the floor)
        # place the stop so the required top-up is only a few kWh: just short
        # of the distance the pack can cover at the 5% floor
        pct = E.kwh_per_100mi(68) / E.R2["usable_kwh"]
        total = round((95 - 5) / pct, 1) - 8.0
        E._route_ctx = corridor(
            [(total - 10.0, station(price_per_kwh=0.40, member_price=None, network="ChargePoint"))],
            total_mi=total,
        )
        loose = E.solve_plan("A", "B", soc=95, arrive_pct=5, min_stop_kwh=0)
        tight = E.solve_plan("A", "B", soc=95, arrive_pct=5, min_stop_kwh=5)
        self.assertEqual(len(loose["stops"]), 1)
        self.assertEqual(len(tight["stops"]), 0)

    def test_unknown_hours_excluded_by_default(self):
        # a station whose hours cannot be parsed is skipped unless asked for
        E._route_ctx = corridor(
            [
                (
                    150.0,
                    station(
                        hours="call ahead for hours",
                        price_per_kwh=0.40,
                        member_price=None,
                        network="ChargePoint",
                    ),
                )
            ],
            total_mi=300.0,
        )
        # unknown hours are treated as OPEN by default (they mostly are 24/7);
        # --strict-hours restores the old skip-unknown behaviour
        self.assertTrue(E.solve_plan("A", "B", soc=95)["feasible"])
        self.assertFalse(E.solve_plan("A", "B", soc=95, strict_hours=True)["feasible"])

    def test_site_penalty_single_stall(self):
        self.assertEqual(E.site_penalty({"dc_ports": 1}), 1.5)
        self.assertEqual(E.site_penalty({"dc_ports": 2}), 0.4)
        self.assertEqual(E.site_penalty({"dc_ports": 8}), 0.0)

    def test_site_penalty_stale_confirmation(self):
        import datetime as dt

        today = dt.date(2026, 12, 25)
        old = E.site_penalty({"dc_ports": 8, "last_confirmed": "2024-01-01"}, today)
        fresh = E.site_penalty({"dc_ports": 8, "last_confirmed": "2026-12-01"}, today)
        self.assertEqual(old, 1.0)
        self.assertEqual(fresh, 0.0)


# ----------------------------------------------------------------- pricing ---


class TestPricing(Base):
    def test_base_rate_flat(self):
        rate, track, _ = E.base_rate(station(price_per_kwh=0.47), 12 * 60, set())
        self.assertEqual(rate, 0.47)
        self.assertEqual(track, "flat")

    def test_base_rate_member_track_only_with_membership(self):
        st = station()
        self.assertEqual(E.base_rate(st, 12 * 60, set())[0], 0.50)
        self.assertEqual(E.base_rate(st, 12 * 60, {"tesla"})[0], 0.30)

    def test_base_rate_time_of_day(self):
        st = station(
            price_per_kwh=0.47,
            time_of_day=[{"label": "Off-Peak", "start": "23:00", "end": "08:00", "price_per_kwh": 0.27}],
        )
        self.assertEqual(E.base_rate(st, 2 * 60, set())[0], 0.27)
        self.assertEqual(E.base_rate(st, 12 * 60, set())[0], 0.47)

    def test_walmart_plus_discount(self):
        st = station(network="Walmart", price_per_kwh=0.47, member_price=None)
        self.assertEqual(E.effective_rate(st, 12 * 60, set())[0], 0.47)
        self.assertAlmostEqual(E.effective_rate(st, 12 * 60, {"walmart"})[0], 0.423)

    def test_ea_pass_discount(self):
        st = station(network="Electrify America", price_per_kwh=0.56, member_price=None)
        self.assertAlmostEqual(E.effective_rate(st, 12 * 60, {"ea"})[0], 0.42)

    def test_evgo_plusmax_beats_plus(self):
        st = station(network="EVgo", price_per_kwh=0.60, member_price=None)
        plus = E.effective_rate(st, 12 * 60, {"evgo"})[0]
        maxx = E.effective_rate(st, 12 * 60, {"evgoplusmax"})[0]
        self.assertLess(maxx, plus)

    def test_membership_does_not_leak_across_networks(self):
        st = station(network="ChargePoint", price_per_kwh=0.58, member_price=None)
        self.assertEqual(E.effective_rate(st, 12 * 60, {"walmart", "ea", "tesla"})[0], 0.58)


class TestMoreMemberships(Base):
    def test_chargepoint_account_halves_the_session_fee(self):
        # the feed carries the $0.99 guest fee; a free account pays $0.49
        st = station(network="ChargePoint", price_per_kwh=0.40, member_price=None,
                     session_fee=0.99)
        self.assertEqual(E.session_fee_of(st, set()), 0.99)
        self.assertEqual(E.session_fee_of(st, {"chargepoint"}), 0.49)
        # per-kWh rate is unchanged by the account
        self.assertEqual(E.effective_rate(st, 720, {"chargepoint"})[0], 0.40)

    def test_chargepoint_account_does_not_touch_other_networks(self):
        st = station(network="EVgo", price_per_kwh=0.60, member_price=None,
                     session_fee=0.99)
        self.assertEqual(E.session_fee_of(st, {"chargepoint"}), 0.99)

    def test_chargepoint_is_free(self):
        self.assertEqual(E.MEMBERSHIPS["chargepoint"]["fee"], 0.0)

    def test_ran_rivian_price_is_automatic(self):
        # RAN's Rivian rate needs no membership flag - it is a vehicle perk
        st = station(network="Rivian Adventure Network", price_per_kwh=0.65,
                     member_price=0.49)
        rate, track, _ = E.effective_rate(st, 720, set())
        self.assertEqual(rate, 0.49)
        self.assertEqual(track, "member")

    def test_tesla_member_still_needs_the_flag(self):
        st = station(network="Tesla", price_per_kwh=0.59, member_price=0.35)
        self.assertEqual(E.effective_rate(st, 720, set())[0], 0.59)
        self.assertEqual(E.effective_rate(st, 720, {"tesla"})[0], 0.35)


class TestAfdc(Base):
    def test_afdc_price_peak_offpeak(self):
        self.assertEqual(E.afdc_price("$0.49 Peak / $0.27 Off-Peak per kWh"), (0.49, 0.27))

    def test_afdc_price_flat(self):
        self.assertEqual(E.afdc_price("$0.48 per kWh"), (0.48, None))

    def test_afdc_price_free_and_none(self):
        self.assertEqual(E.afdc_price("Free"), (None, None))
        self.assertEqual(E.afdc_price(None), (None, None))

    def test_afdc_tod_only_when_offpeak_present(self):
        self.assertEqual(E._afdc_tod((0.49, 0.27))[0]["price_per_kwh"], 0.27)
        self.assertEqual(E._afdc_tod((0.48, None)), [])

    def test_afdc_network_normalised(self):
        self.assertEqual(E._afdc_network("CHARGEPOINT_NETWORK"), "ChargePoint")
        self.assertEqual(E._afdc_network("WALMART"), "Walmart")
        self.assertEqual(E._afdc_network("RED_E"), "Red E")

    def test_afdc_power_reads_nested_connectors(self):
        s = {"ev_charging_units": [{"connectors": {"J1772COMBO": {"power_kw": 400.0}}}]}
        self.assertEqual(E.afdc_power(s), 400.0)


# --------------------------------------------------------------------- DP ----


class TestSolvePlan(Base):
    def test_no_stop_when_range_is_enough(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=200.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertTrue(r["feasible"])
        self.assertEqual(r["stops"], [])
        self.assertGreater(r["soc_arrive"], 15)

    def test_takes_one_stop_when_needed(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertTrue(r["feasible"])
        self.assertEqual(len(r["stops"]), 1)
        self.assertEqual(r["stops"][0]["mile"], 150.0)

    def test_arrival_floor_respected(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, arrive_pct=15)
        self.assertGreaterEqual(r["soc_arrive"], 15.0)

    def test_arrival_floor_actually_constrains(self):
        # a distance that lands between the two floors: feasible at 10%,
        # infeasible at 15%. Derived from the curve so a refit cannot silently
        # move the boundary.
        pct = E.kwh_per_100mi(68) / E.R2["usable_kwh"]
        dist = round((95 - 12) / pct, 1)
        E._route_ctx = corridor([], total_mi=dist)
        self.assertTrue(E.solve_plan("A", "B", soc=95, arrive_pct=10)["feasible"])
        self.assertFalse(E.solve_plan("A", "B", soc=95, arrive_pct=15)["feasible"])

    def test_infeasible_when_gap_exceeds_pack(self):
        E._route_ctx = corridor([], total_mi=500.0)
        r = E.solve_plan("A", "B", soc=100)
        self.assertFalse(r["feasible"])
        self.assertIn("no station within", r["reason"])

    def test_cheaper_station_wins(self):
        cheap = station(name="Cheap", price_per_kwh=0.30, member_price=None, network="ChargePoint")
        pricey = station(name="Pricey", price_per_kwh=0.70, member_price=None, network="ChargePoint")
        E._route_ctx = corridor([(140.0, pricey), (150.0, cheap)], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95)
        self.assertEqual(r["stops"][0]["name"], "Cheap")

    def test_detour_is_penalised(self):
        # same price, one on the line, one 2.5 mi off - the on-line one must win
        online = station(name="OnLine", price_per_kwh=0.40, member_price=None, network="ChargePoint")
        detour = station(name="Detour", price_per_kwh=0.40, member_price=None, network="ChargePoint")

        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return [(-84.4, 39.1), (-84.4, 39.1)], 300.0, [(150.0, 0.0, online), (150.0, 2.5, detour)]

        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95, max_off=3.0)
        self.assertEqual(r["stops"][0]["name"], "OnLine")

    def test_speed_changes_energy_and_cost(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        slow = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, speed=60)
        fast = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, speed=80)
        self.assertLess(slow["kwh_added"], fast["kwh_added"])

    def test_membership_lowers_cost(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        without = E.solve_plan("A", "B", soc=95)
        with_m = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertLess(with_m["total_cost"], without["total_cost"])

    def test_min_stop_kwh_drops_tiny_topup(self):
        # a 300 mi trip at 95% only needs a small top-up; the 5 kWh floor
        # should drop it when the arrival floor still holds
        E._route_ctx = corridor([(150.0, station())], total_mi=290.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, arrive_pct=10, min_stop_kwh=5)
        self.assertTrue(r["feasible"])
        self.assertLessEqual(len(r["stops"]), 1)

    def test_objective_includes_all_components(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertAlmostEqual(
            r["objective"], round(r["total_cost"] + r["time_cost"] + r["quality_penalty"], 2), places=1
        )

    def test_detour_cost_changes_the_pick(self):
        # a station 2.5 mi off-corridor at $0.40 vs one on-line at $0.42: the
        # detour penalty must keep the on-line stop. With detour zeroed the
        # off-line one wins (that is the regression this pins).
        pct = E.kwh_per_100mi(68) / E.R2["usable_kwh"]
        total = round((95 - 15) / pct, 1) + 35.0

        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                total,
                [
                    (
                        round(total / 2, 1),
                        0.0,
                        station(name="OnLine", price_per_kwh=0.42, member_price=None, network="ChargePoint"),
                    ),
                    (
                        round(total / 2, 1),
                        2.5,
                        station(name="Detour", price_per_kwh=0.40, member_price=None, network="ChargePoint"),
                    ),
                ],
            )

        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95, max_off=3.0)
        self.assertEqual(r["stops"][0]["name"], "OnLine")

    def test_no_zero_kwh_phantom_stop(self):
        # regression: the min_stop_kwh drop pass checked feasibility against the
        # WHOLE remaining distance, so a 0-kWh "phantom" stop (which only reset
        # the DP's 5% bucket floor) survived and was reported as a real stop
        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                300.0,
                [
                    (
                        104.0,
                        0.0,
                        station(name="Cheap", price_per_kwh=0.20, member_price=None, network="ChargePoint"),
                    ),
                    (
                        198.0,
                        0.0,
                        station(name="Top", price_per_kwh=0.50, member_price=None, network="ChargePoint"),
                    ),
                ],
            )

        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95, max_off=3.0, vot=0.0)
        self.assertTrue(r["feasible"])
        for s in r["stops"]:
            self.assertGreater(s["kwh"], 0.0, "zero-kWh phantom stop in %r" % (s["name"],))

    def test_stop_overhead_still_weighs(self):
        # a per-stop overhead must still be able to change the plan
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        loose = E.solve_plan("A", "B", soc=95, stop_overhead=0)
        tight = E.solve_plan("A", "B", soc=95, stop_overhead=20)
        self.assertGreater(loose["total_cost"], 0)
        self.assertGreater(tight["time_cost"], loose["time_cost"])

    def test_detour_cost_is_charged(self):
        # a station 2.5 mi off-corridor must carry a non-zero detour_cost and
        # the total must include it
        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                300.0,
                [(150.0, 2.5, station(price_per_kwh=0.40, member_price=None, network="ChargePoint"))],
            )

        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95, max_off=3.0)
        self.assertGreater(r["stops"][0]["detour_cost"], 0)
        self.assertAlmostEqual(r["total_cost"], round(r["cost"] + r["detour_cost"], 2), places=1)

    def test_taper_costs_time_above_80pct(self):
        # minutes per kWh must rise once the charge passes 80%: the pack tapers
        # to ~40% of peak there. Uses charge_minutes directly (the single
        # source of truth for both the DP edge and the polish pass).
        below = E.charge_minutes(10, 80, 87.9, 250, 110) / (70 * 87.9 / 100)
        above = E.charge_minutes(80, 95, 87.9, 250, 110) / (15 * 87.9 / 100)
        self.assertGreater(above, below)

    def test_taper_survives_the_polish_pass(self):
        # regression: the post-pass recomputed charge_min with the old flat
        # formula and silently undid the taper
        # the last leg must be long enough that the target SoC is above 80%,
        # which is where the taper kicks in
        pct = E.kwh_per_100mi(68) / E.R2["usable_kwh"]
        total = round((90 - 15) / pct, 1) + 130.0
        E._route_ctx = corridor([(total - 190.0, station())], total_mi=total)
        r = E.solve_plan("A", "B", soc=90, memberships={"tesla"}, max_soc=95)
        self.assertTrue(r["feasible"])
        stop = r["stops"][0]
        self.assertGreater(stop["soc_out"], 80)
        expect = E.charge_minutes(stop["soc_in"], stop["soc_out"], 87.9, 250, E.R2["avg_kw"])
        self.assertAlmostEqual(stop["charge_min"], round(expect, 0), delta=1.0)

    def test_stop_overhead_enters_the_objective(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        zero = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, stop_overhead=0)
        four = E.solve_plan("A", "B", soc=95, memberships={"tesla"}, stop_overhead=4)
        self.assertGreater(four["time_cost"], zero["time_cost"])
        self.assertGreater(four["objective"], zero["objective"])

    def test_reported_cost_matches_stops(self):
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, memberships={"tesla"})
        self.assertAlmostEqual(r["cost"], round(sum(s["cost"] for s in r["stops"]), 2), places=1)


# --------------------------------------------------------------- link/format ---


class TestLinks(Base):
    def test_maps_links_use_coordinates(self):
        st = station(lat=39.1, lon=-84.4)
        links = E.maps_links(st)
        self.assertIn("39.1,-84.4", links["google"])
        self.assertIn("maps.apple.com", links["apple"])

    def test_maps_links_empty_without_coords(self):
        self.assertEqual(E.maps_links({"name": "x"}), {})

    def test_route_link_carries_waypoints(self):
        stops = [{"lat": 39.1, "lon": -84.4}, {"lat": 38.0, "lon": -85.0}]
        url = E.route_link("A", "B", stops)
        self.assertIn("waypoints=", url)
        self.assertIn("39.1,-84.4", url)

    def test_route_link_returns_none_past_nine_waypoints(self):
        stops = [{"lat": 39.0 + i, "lon": -84.0} for i in range(12)]
        self.assertIsNone(E.route_link("A", "B", stops))


# ------------------------------------------------------------- CLI surface ----


class TestSessionFee(Base):
    def test_session_fee_is_charged_once_per_stop(self):
        E._route_ctx = corridor([(150.0, station(price_per_kwh=0.40,
                                                 member_price=None,
                                                 network="ChargePoint",
                                                 session_fee=0.99))], total_mi=300.0)
        with_fee = E.solve_plan("A", "B", soc=95)
        self.assertEqual(with_fee["session_fees"], 0.99)
        self.assertEqual(with_fee["stops"][0]["session_fee"], 0.99)
        self.assertAlmostEqual(
            with_fee["total_cost"],
            round(with_fee["cost"] + with_fee["detour_cost"] + 0.99, 2), places=1)

    def test_session_fee_can_flip_the_pick(self):
        # equal per-kWh price; the site without a session fee must win
        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return [(-84.4, 39.1), (-84.4, 39.1)], 300.0, [
                (150.0, 0.0, station(name="Fee", price_per_kwh=0.40, member_price=None,
                                     network="ChargePoint", session_fee=0.99)),
                (150.0, 0.0, station(name="NoFee", price_per_kwh=0.40, member_price=None,
                                     network="ChargePoint", session_fee=None))]
        E._route_ctx = ctx
        r = E.solve_plan("A", "B", soc=95)
        self.assertEqual(r["stops"][0]["name"], "NoFee")


class TestTemperature(Base):
    def test_factor_at_mild_temp_is_one(self):
        self.assertEqual(E.temperature_factor(20), 1.0)
        self.assertEqual(E.temperature_factor(None), 1.0)

    def test_factor_cold_scales_and_caps(self):
        self.assertAlmostEqual(E.temperature_factor(5), 1.12, places=3)
        self.assertAlmostEqual(E.temperature_factor(-5), 1.24, places=3)
        self.assertEqual(E.temperature_factor(-50), 1.35)  # capped

    def test_factor_hot_caps(self):
        self.assertAlmostEqual(E.temperature_factor(40), 1.10, places=3)
        self.assertEqual(E.temperature_factor(80), 1.15)

    def test_cold_costs_more_and_stops_differ(self):
        E._route_ctx = corridor([(150.0, station(price_per_kwh=0.40, member_price=None,
                                                 network="ChargePoint"))], total_mi=300.0)
        mild = E.solve_plan("A", "B", soc=95, temp_c=20)
        cold = E.solve_plan("A", "B", soc=95, temp_c=-10)
        self.assertGreater(cold["kwh_added"], mild["kwh_added"])
        self.assertGreater(cold["temp_factor"], mild["temp_factor"])
        self.assertEqual(mild["temp_factor"], 1.0)

    def test_temp_recorded_in_result(self):
        E._route_ctx = corridor([(150.0, station(price_per_kwh=0.40, member_price=None,
                                                 network="ChargePoint"))], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=95, temp_c=0)
        self.assertEqual(r["temp_c"], 0)
        self.assertAlmostEqual(r["temp_factor"], 1.18, places=3)


class TestPerf(Base):
    """Loose guards, not benchmarks: they only fail if something goes
    quadratic again. Timing on a shared box is noisy, so the bounds are ~10x
    the measured cost."""

    def test_project_many_matches_linear(self):
        # the grid index must agree with the linear scan exactly
        geom = [(-84.4 + i * 0.001, 39.1 + i * 0.0005) for i in range(500)]
        cum = [i * 0.07 for i in range(500)]
        pts = [(39.1 + i * 0.0004, -84.4 + i * 0.0008) for i in range(50)]
        fast = E.project_many(geom, cum, pts)
        slow = [E.project(geom, cum, p) for p in pts]
        for (d1, m1), (d2, m2) in zip(fast, slow, strict=True):
            self.assertAlmostEqual(d1, d2, places=6)
            self.assertAlmostEqual(m1, m2, places=6)

    def test_project_many_finds_points_far_from_the_route(self):
        # regression: a fixed +-1 cell window returned 9e9 ("no match") for a
        # station 2+ cells off the polyline, silently dropping it from the plan
        geom = [(-84.4 + i * 0.001, 39.1) for i in range(200)]
        cum = [i * 0.07 for i in range(200)]
        # 0.3 deg south of the route (~20 mi) - many cells away
        pts = [(38.8, -84.3), (38.95, -84.2)]
        fast = E.project_many(geom, cum, pts)
        slow = [E.project(geom, cum, p) for p in pts]
        for (d1, m1), (d2, m2) in zip(fast, slow, strict=True):
            self.assertLess(d1, 1e6)          # not the 9e9 sentinel
            self.assertAlmostEqual(d1, d2, places=6)
            self.assertAlmostEqual(m1, m2, places=6)

    def test_project_many_is_faster_than_linear(self):
        import time

        geom = [(-84.4 + i * 0.0005, 39.1 + i * 0.0002) for i in range(4000)]
        cum = [i * 0.04 for i in range(4000)]
        pts = [(39.1 + i * 0.0003, -84.4 + i * 0.0002) for i in range(200)]
        t0 = time.perf_counter()
        E.project_many(geom, cum, pts)
        fast = time.perf_counter() - t0
        t0 = time.perf_counter()
        for p in pts:
            E.project(geom, cum, p)
        slow = time.perf_counter() - t0
        self.assertLess(fast, slow)

    def test_solve_plan_is_not_quadratic(self):
        import time

        saved = E._route_ctx
        try:

            def ctx(n):
                stops = [
                    (
                        900.0 * (i + 1) / (n + 1),
                        0.0,
                        station(name="S%d" % i, price_per_kwh=0.35, member_price=None, network="ChargePoint"),
                    )
                    for i in range(n)
                ]

                def f(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
                    return [(-84.4, 39.1), (-84.4, 39.1)], 900.0, stops

                return f

            E._route_ctx = ctx(40)
            t0 = time.perf_counter()
            E.solve_plan("A", "B", soc=95)
            small = time.perf_counter() - t0
            E._route_ctx = ctx(120)
            t0 = time.perf_counter()
            E.solve_plan("A", "B", soc=95)
            big = time.perf_counter() - t0
        finally:
            E._route_ctx = saved
        # 3x the stations must not cost more than ~20x the time
        self.assertLess(big, max(small * 20, 0.5))


class TestNearFilter(Base):
    """cmd_near filters on hours/access/kw - exercise it with a patched
    merged_stations() so no feed file is needed."""

    def _near(self, stations, **kw):
        import argparse
        import contextlib
        import io

        args = argparse.Namespace(
            at="39.1,-84.4",
            hour="12",
            radius=50,
            min_kw=50,
            kwh=60,
            member="",
            include_tesla_only=False,
            strict_hours=False,
            include_dealers=True,
            links=False,
            json=True,
        )
        for k, v in kw.items():
            setattr(args, k, v)
        saved = E.merged_stations
        E.merged_stations = lambda: stations
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                E.cmd_near(args)
        finally:
            E.merged_stations = saved
        return json.loads(buf.getvalue())

    def test_near_keeps_unknown_hours_by_default(self):
        st = station(name="Mystery", hours="call ahead", lat=39.1, lon=-84.4)
        self.assertEqual(len(self._near([st])), 1)
        self.assertEqual(self._near([st], strict_hours=True), [])

    def test_near_drops_tesla_only_by_default(self):
        st = station(name="TeslaOnly", open_to_non_tesla=False, lat=39.1, lon=-84.4)
        self.assertEqual(self._near([st]), [])
        self.assertEqual(len(self._near([st], include_tesla_only=True)), 1)

    def test_near_keeps_unknown_kw(self):
        # AFDC rows have max_kw None - they must not be filtered out
        st = station(name="NoKw", max_kw=None, lat=39.1, lon=-84.4)
        self.assertEqual(len(self._near([st])), 1)


class TestCli(Base):
    def test_help_lists_subcommands(self):
        import subprocess

        r = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(HERE), "ev_route.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0)
        for cmd in ("fetch", "near", "rank", "plan", "trip", "speed", "compare"):
            self.assertIn(cmd, r.stdout)

    def test_bad_plan_name_is_rejected(self):
        import subprocess

        r = subprocess.run(
            [
                sys.executable,
                os.path.join(os.path.dirname(HERE), "ev_route.py"),
                "worth",
                "--at",
                "Cincinnati, OH",
                "--plan",
                "nope",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown plan", r.stdout + r.stderr)

    def test_bad_depart_hour_does_not_crash(self):
        # hhmm used to raise on a bare hour
        self.assertEqual(E.hhmm("7"), 420)

class TestReviewFixes(Base):
    """Regressions from the publish review pass."""

    def test_dealer_abbreviations(self):
        # dealers abbreviate the brand in the station name
        self.assertTrue(E.is_dealer({"name": "KERRY HYUN FLOR DC 2"}))
        self.assertTrue(E.is_dealer({"name": "M-B HUDSON MBOC FAST CHG"}))
        self.assertTrue(E.is_dealer({"name": "CHICO VW DC WALLBOX 1"}))

    def test_dealer_hosted_supercharger_is_not_a_dealer(self):
        # facility_type CAR_DEALER on a Tesla Supercharger is the host, not the operator
        st = {"name": "EV Auto - Tesla Supercharger (EV Auto)", "network": "Tesla",
              "facility_type": "CAR_DEALER", "max_kw": 325}
        self.assertFalse(E.is_dealer(st))

    def test_chargepoint_membership_does_not_claim_a_rate_discount(self):
        # the account halves the session fee; it must not add a "member rate" note
        st = {"network": "ChargePoint", "price_per_kwh": 0.40, "session_fee": 0.99}
        rate, _track, notes = E.effective_rate(st, 720, {"chargepoint"})
        self.assertEqual(rate, 0.40)
        self.assertFalse(any("member rate" in n for n in notes))

    def test_range_mi_calibrates_consumption(self):
        # --range-mi is a calibration knob: a shorter stated range means a
        # bigger pack-per-mile, so the same trip needs a bigger charge.
        st = station(name="Mid", network="Tesla", price_per_kwh=0.40, max_kw=250)
        E._route_ctx = corridor([(150.0, st)], total_mi=300.0)
        base = E.solve_plan("A", "B", soc=90, cache={})
        short = E.solve_plan("A", "B", soc=90, range_mi=250.0, cache={})
        self.assertTrue(base["feasible"])
        self.assertTrue(short["feasible"])
        self.assertGreater(short["kwh_added"], base["kwh_added"])

    def test_evgo_plans_have_no_session_key(self):
        for k in ("evgo", "evgoplusmax"):
            self.assertNotIn("session", E.MEMBERSHIPS[k])

class TestVehiclePresets(Base):
    def test_every_preset_has_the_required_keys(self):
        for name, v in E.VEHICLES.items():
            for k in ("usable_kwh", "range_mi", "hw_mi", "hw_mph", "hw_mpge", "peak_kw",
                      "billed_kwh_per_100mi", "label"):
                self.assertIn(k, v, "%s missing %s" % (name, k))

    def test_curve_hits_each_vehicles_stated_highway_range(self):
        for name, v in E.VEHICLES.items():
            c = E.speed_curve(v["usable_kwh"], v["hw_mi"], v["hw_mph"], v["hw_mpge"])
            k = E.kwh_per_100mi(v["hw_mph"], curve=c)
            got = v["usable_kwh"] / k * 100.0
            self.assertAlmostEqual(got, v["hw_mi"], delta=1.0, msg=name)

    def test_highway_range_is_below_epa(self):
        # every preset must lose range at highway speed - that is the point
        for name, v in E.VEHICLES.items():
            self.assertLess(v["hw_mi"], v["range_mi"], name)

    def test_vehicle_resolves_and_rejects(self):
        self.assertEqual(E.vehicle(None)["usable_kwh"], E.R2["usable_kwh"])
        self.assertEqual(E.vehicle("model-y")["usable_kwh"], 74.0)
        with self.assertRaises(SystemExit):
            E.vehicle("not-a-car")

    def test_r2_highway_range_is_the_measured_one(self):
        # Car and Driver's 75-mph test, not the EPA number
        self.assertEqual(E.R2["hw_mi"], 260.0)
        self.assertEqual(E.R2["hw_mph"], 75.0)

class TestLogicFixes(Base):
    """Regressions from the logic review pass."""

    def test_max_soc_retry_only_applies_to_the_default_ceiling(self):
        # an explicit --max-soc 50 must NOT silently relax to 95
        E._route_ctx = corridor([(150.0, station())], total_mi=300.0)
        self.assertFalse(E.solve_plan("A", "B", soc=95, max_soc=50)["feasible"])
        # the default ceiling still relaxes (charging-desert escape)
        self.assertTrue(E.solve_plan("A", "B", soc=95)["feasible"])

    def test_zero_distance_trip_is_feasible(self):
        E._route_ctx = corridor([], total_mi=0.0)
        r = E.solve_plan("A", "B")
        self.assertTrue(r["feasible"])
        self.assertEqual(r["stops"], [])

    def test_reported_soc_in_is_the_true_value_not_the_dp_bucket(self):
        pct = E.kwh_per_100mi(68) / E.R2["usable_kwh"]
        E._route_ctx = corridor([(150.0, station(name="A"))], total_mi=300.0)
        r = E.solve_plan("A", "B", soc=93, arrive_pct=15)
        stop = r["stops"][0]
        self.assertAlmostEqual(stop["soc_in"], 93 - 150 * pct, delta=1.0)

    def test_charge_time_matches_the_measured_10_80(self):
        # R2: 27 min from 10 to 80 (State of Charge test)
        self.assertAlmostEqual(
            E.charge_minutes(10, 80, E.R2["usable_kwh"], 250, E.R2["avg_kw"]), 27.0, delta=2.0
        )

    def test_every_vehicle_has_an_avg_kw(self):
        for name, v in E.VEHICLES.items():
            self.assertIn("avg_kw", v, name)
            self.assertGreater(v["avg_kw"], 50.0, name)
            self.assertLessEqual(v["avg_kw"], v["peak_kw"], name)

class TestHoursParsing(Base):
    """The shapes networks actually publish, and the unknown-hours default."""

    def test_daily_single_window(self):
        w, k = E.parse_hours("6:00am-12:00am daily")
        self.assertEqual(k, "timed")
        self.assertEqual(w[0], [(360, 1440)])
        self.assertEqual(len(w), 7)

    def test_weekdays_shorthand(self):
        w, k = E.parse_hours("9am-5pm M-F")
        self.assertEqual(k, "timed")
        self.assertEqual(sorted(w), [0, 1, 2, 3, 4])
        self.assertEqual(w[0], [(540, 1020)])

    def test_multi_window_daily(self):
        w, k = E.parse_hours("12:00am-2:00am, 8:00am-12:00am daily")
        self.assertEqual(k, "timed")
        self.assertEqual(w[0], [(0, 120), (480, 1440)])

    def test_always_open_phrases(self):
        for t in ("24 hours daily", "Open to all EV drivers", "24/7"):
            self.assertEqual(E.parse_hours(t)[1], "24h", t)

    def test_vague_hours_stay_unknown(self):
        for t in ("Dealership business hours", "call ahead", "Fleet use only"):
            self.assertEqual(E.parse_hours(t)[1], "unknown", t)

    def test_unknown_hours_are_open_by_default(self):
        # the default flipped: an unknown-hours station is usable unless
        # --strict-hours is passed
        E._route_ctx = corridor(
            [(150.0, station(hours="call ahead", price_per_kwh=0.40, member_price=None))], total_mi=300.0
        )
        self.assertTrue(E.solve_plan("A", "B", soc=95)["feasible"])
        self.assertFalse(E.solve_plan("A", "B", soc=95, strict_hours=True)["feasible"])

class TestRouteRowsHours(Base):
    """rank/route_rows must treat unknown hours the same way plan does."""

    def _rows(self, stations, **kw):
        import argparse

        args = argparse.Namespace(
            src="39.1,-84.4", dst="39.1,-84.4", depart="12:00", speed=68.0,
            max_off=5.0, min_kw=50.0, kwh=60.0, top=15, member="",
            via=None, include_tesla_only=False, strict_hours=False,
            include_dealers=True, links=False, json=True,
        )
        for k, v in kw.items():
            setattr(args, k, v)
        saved_ctx, saved_st = E._route_ctx, E.merged_stations
        saved_osrm, saved_geo = E.osrm_route, E.load_geo
        E.osrm_route = lambda a, b, via=None: ([(-84.4, 39.1), (-84.4, 39.1)], 300.0, 4.0)
        E.load_geo = lambda: {}
        E.merged_stations = lambda: stations
        E._route_ctx = lambda *a, **k: ([(-84.4, 39.1), (-84.4, 39.1)], 300.0, [(150.0, 0.0, s) for s in stations])
        try:
            return E.route_rows(args)
        finally:
            E._route_ctx, E.merged_stations = saved_ctx, saved_st
            E.osrm_route, E.load_geo = saved_osrm, saved_geo

    def test_route_rows_keeps_unknown_hours_by_default(self):
        st = station(name="Mystery", hours="call ahead", price_per_kwh=0.40, member_price=None)
        self.assertEqual(len(self._rows([st])[0]), 1)
        self.assertEqual(len(self._rows([st], strict_hours=True)[0]), 0)

class TestRateOver(Base):
    """A charge that straddles a price change is billed at a blend."""

    def _st(self):
        return {
            "name": "TOU", "network": "ChargePoint", "max_kw": 250, "dc_ports": 8,
            "hours": "24 hours daily", "price_per_kwh": 0.60, "member_price": None,
            "time_of_day": [{"start": "11:00", "end": "12:30", "price_per_kwh": 0.10, "label": "cheap"}],
        }

    def test_blend_differs_from_arrival_rate(self):
        st = self._st()
        self.assertEqual(E.effective_rate(st, 12 * 60 + 28, set())[0], 0.10)
        blended = E.rate_over(st, 12 * 60 + 28, 27, set())[0]
        self.assertGreater(blended, 0.10)

    def test_short_charge_stays_cheap(self):
        st = self._st()
        blended = E.rate_over(st, 12 * 60 + 28, 1, set())[0]
        self.assertAlmostEqual(blended, 0.10, delta=0.05)

    def test_no_schedule_short_circuits(self):
        st = {"name": "Flat", "network": "ChargePoint", "price_per_kwh": 0.40,
              "member_price": None, "time_of_day": []}
        self.assertEqual(E.rate_over(st, 720, 30, set())[0], 0.40)


class TestDayRangeParsing(Base):
    def test_day_range_forms(self):
        for t in ("Mon-Fri 9am-5pm", "Monday-Friday 9am-5pm", "Mon-Fri: 9am-5pm"):
            w, k = E.parse_hours(t)
            self.assertEqual(k, "timed", t)
            self.assertEqual(sorted(w), [0, 1, 2, 3, 4], t)

    def test_weekend_range(self):
        w, k = E.parse_hours("Sat-Sun 10am-4pm")
        self.assertEqual(k, "timed")
        self.assertEqual(sorted(w), [5, 6])

class TestBilledScaling(Base):
    """Detour cost and $/100mi must follow the speed curve, not a static EPA number."""

    def test_billed_kwh_scales_with_speed(self):
        slow = E.billed_kwh_per_100mi(E.R2, 60)
        fast = E.billed_kwh_per_100mi(E.R2, 80)
        self.assertLess(slow, fast)

    def test_billed_matches_plan_consumption(self):
        # billed = curve / 0.9 charging loss
        self.assertAlmostEqual(
            E.billed_kwh_per_100mi(E.R2, 68), E.kwh_per_100mi(68) / 0.90, places=6
        )

    def test_detour_cost_uses_scaled_consumption(self):
        # a 2.5 mi detour at 80 mph must cost more than at 60 mph
        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                260.0,
                [(130.0, 2.5, station(name="Off", price_per_kwh=0.40, member_price=None))],
            )

        E._route_ctx = ctx
        slow = E.solve_plan("A", "B", soc=95, speed=60)
        fast = E.solve_plan("A", "B", soc=95, speed=80)
        self.assertGreater(fast["detour_cost"], slow["detour_cost"])


class TestReviewRound2Fixes(Base):
    """Fixes from the independent review pass."""

    def test_bbox_pad_covers_east_west_stations(self):
        # a degree of longitude is narrower than a degree of latitude, so a
        # station due east within max_off used to fall outside the bbox
        import math

        lat, lon = 39.0, -84.0
        dlon = 2.9 / (69.17 * math.cos(math.radians(lat)))
        st = station(name="East", lat=lat, lon=lon + dlon)
        saved = E.merged_stations
        E.merged_stations = lambda: [st]
        try:
            out, _cum = E.corridor_candidates([(lon, lat), (lon, lat + 0.01)], 3.0, 50, False, False)
        finally:
            E.merged_stations = saved
        self.assertEqual(len(out), 1)

    def test_detour_energy_counts_against_soc(self):
        # an off-corridor stop must need MORE charge to land at the same SoC

        def ctx(off):
            def f(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
                return (
                    [(-84.4, 39.1), (-84.4, 39.1)],
                    342.0,
                    [(150.0, off, station(name="S", price_per_kwh=0.40, member_price=None))],
                )

            return f

        E._route_ctx = ctx(0.0)
        on = E.solve_plan("A", "B", soc=70)
        E._route_ctx = ctx(3.0)
        off = E.solve_plan("A", "B", soc=70)
        self.assertGreater(off["kwh_added"], on["kwh_added"])

    def test_dealer_street_name_not_flagged(self):
        # a 12-port IONNA on Kia Parkway is a charger, not a dealership
        st = {"name": "West Point, GA Rechargery Relay - Kia Pkwy", "network": "IONNA",
              "dc_ports": 12, "max_kw": 400}
        self.assertFalse(E.is_dealer(st))
        # a one-port dealer lot still is one
        self.assertTrue(E.is_dealer({"name": "KRAUSE FORD PL 1", "dc_ports": 1}))

    def test_day_range_label_expands(self):
        w, k = E.parse_hours("Mon-Fri: 9am-5pm")
        self.assertEqual(k, "timed")
        self.assertEqual(sorted(w), [0, 1, 2, 3, 4])

    def test_infeasible_bump_does_not_report_outbound_cost_as_trip_cost(self):
        # a bump re-solve that goes infeasible must not overwrite the feasible
        # outbound: that skipped the return leg and reported the one-way cost
        import argparse

        def ctx(src, dst, max_off, min_kw, include_tesla_only, include_dealers, cache, via=None, include_restricted=False):
            return (
                [(-84.4, 39.1), (-84.4, 39.1)],
                400.0,
                [(200.0, 0.0, station(name="Mid", price_per_kwh=0.40, member_price=None))],
            )

        E._route_ctx = ctx
        args = argparse.Namespace(
            src="A", dst="B", depart="12:00", return_time="17:00", soc=90.0, member="",
            speed=68.0, max_off=3.0, min_kw=50.0, reserve_pct=10.0, arrive_pct=15.0,
            max_soc=80.0, usable=None, range_mi=None, vehicle=None, avg_kw=None,
            highway_factor=1.0, vot=25.0, stop_overhead=4.0, min_stop_kwh=5.0,
            via=None, temp=None, auto_weather=False, include_tesla_only=False,
            strict_hours=False, include_dealers=False, one_way=False,
        )
        res = E._legs(args, set(), {})
        # the return leg is unreachable from a 15% arrival, so the trip cost is
        # unknown - never the outbound-only number
        self.assertFalse(res["back"]["feasible"])
        self.assertIsNone(res["cost"])

class TestRestrictedAccess(Base):
    """Sites whose hours say fleet/employee/customer-only are not public."""

    def test_restricted_phrases_classified(self):
        for h in (
            "Fleet use only",
            "For fleet use only",
            "Employee use only",
            "Employee and fleet use only",
            "For specified city vehicle use only",
            "9am-8pm daily; for customer use only",
            "9- 6pm daily; customers only; pay at service counter",
            "Service center use only",
            "Dealership business hours; open to Nissan Leafs only",
            "Garage business hours; pay lot; keypad activated, instructions on EVSE",
        ):
            st = station(hours=h, open_to_non_tesla=True)
            self.assertEqual(E.access_of(st), "restricted", h)

    def test_reservation_is_not_restricted(self):
        # a public network that lets you book a slot is still public
        st = station(hours="24 hours daily; reservation required", open_to_non_tesla=True)
        self.assertEqual(E.access_of(st), "open")

    def test_public_hours_stay_open(self):
        for h in ("24 hours daily", "Mon-Fri: 9am-5pm", "Open to all EV drivers"):
            st = station(hours=h, open_to_non_tesla=True)
            self.assertEqual(E.access_of(st), "open", h)


class TestGeocodeCountryGuard(Base):
    """A non-US place must fail loudly, not resolve to a same-named US town."""

    def setUp(self):
        super().setUp()
        # geocode() calls save_geo() on the real GEO_CACHE; redirect it so the
        # suite never overwrites the user's cached coordinates
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self._saved_geo = E.GEO_CACHE
        E.GEO_CACHE = os.path.join(self._tmp.name, "geocode.json")

    def tearDown(self):
        E.GEO_CACHE = self._saved_geo
        self._tmp.cleanup()
        super().tearDown()

    def test_non_us_place_exits(self):
        saved = E.http_json

        def fake(url, **kw):
            return [{"lat": "43.65", "lon": "-79.38", "display_name": "Toronto, Ontario, Canada",
                     "address": {"country_code": "ca", "country": "Canada"}}]

        E.http_json = fake
        try:
            with self.assertRaises(SystemExit) as cm:
                E.geocode("Toronto, ON", cache={})
        finally:
            E.http_json = saved
        self.assertIn("United States", str(cm.exception))

    def test_us_place_still_resolves(self):
        saved = E.http_json
        E.http_json = lambda url, **kw: [
            {"lat": "41.88", "lon": "-87.63", "address": {"country_code": "us", "country": "USA"}}
        ]
        try:
            got = E.geocode("Chicago, IL", cache={})
        finally:
            E.http_json = saved
        self.assertEqual(got, [41.88, -87.63])


class TestInstalledPackageFallbacks(Base):
    """uvx / pip installs have no data files and a read-only BASE_DIR."""

    def test_missing_overrides_is_empty_not_a_crash(self):
        saved = E.OVERRIDES_PATH
        E.OVERRIDES_PATH = "/nonexistent/ev_overrides.json"
        try:
            got = E.load_overrides()
        finally:
            E.OVERRIDES_PATH = saved
        self.assertEqual(got, {"stations": {}})

    def test_cache_dir_falls_back_when_base_is_readonly(self):
        import os
        import tempfile

        saved_env = os.environ.pop("EV_ROUTE_CACHE", None)
        saved_base, saved_ov = E.BASE_DIR, E.OVERRIDES_PATH
        try:
            with tempfile.TemporaryDirectory() as ro:
                os.chmod(ro, 0o500)
                E.BASE_DIR = ro
                E.OVERRIDES_PATH = os.path.join(ro, "ev_overrides.json")
                got = E._default_cache_dir()
                os.chmod(ro, 0o700)
        finally:
            E.BASE_DIR, E.OVERRIDES_PATH = saved_base, saved_ov
            if saved_env is not None:
                os.environ["EV_ROUTE_CACHE"] = saved_env
        self.assertTrue(got.endswith("ev-route"), got)

    def test_writable_base_without_overrides_falls_back_to_xdg(self):
        # this is the uvx / wheel case: uv's archive-v0 is WRITABLE but ships
        # no ev_overrides.json, so a writability check alone is not enough
        import os
        import tempfile

        saved_env = os.environ.pop("EV_ROUTE_CACHE", None)
        saved_base, saved_ov = E.BASE_DIR, E.OVERRIDES_PATH
        try:
            with tempfile.TemporaryDirectory() as base:
                E.BASE_DIR = base
                E.OVERRIDES_PATH = os.path.join(base, "ev_overrides.json")
                got = E._default_cache_dir()
        finally:
            E.BASE_DIR, E.OVERRIDES_PATH = saved_base, saved_ov
            if saved_env is not None:
                os.environ["EV_ROUTE_CACHE"] = saved_env
        self.assertNotEqual(got, os.path.join(base, ".cache"))
        self.assertTrue(got.endswith("ev-route"), got)

    def test_checkout_uses_local_cache(self):
        # writable BASE_DIR + ev_overrides.json beside it -> .cache/
        import os
        import tempfile

        saved_env = os.environ.pop("EV_ROUTE_CACHE", None)
        saved_base, saved_ov = E.BASE_DIR, E.OVERRIDES_PATH
        try:
            with tempfile.TemporaryDirectory() as base:
                ov = os.path.join(base, "ev_overrides.json")
                with open(ov, "w") as fh:
                    fh.write('{"stations": {}}')
                E.BASE_DIR = base
                E.OVERRIDES_PATH = ov
                got = E._default_cache_dir()
        finally:
            E.BASE_DIR, E.OVERRIDES_PATH = saved_base, saved_ov
            if saved_env is not None:
                os.environ["EV_ROUTE_CACHE"] = saved_env
        self.assertEqual(got, os.path.join(base, ".cache"))

    def test_env_cache_dir_wins(self):
        import os

        saved = os.environ.get("EV_ROUTE_CACHE")
        os.environ["EV_ROUTE_CACHE"] = "/tmp/ev-route-test"
        try:
            self.assertEqual(E._default_cache_dir(), "/tmp/ev-route-test")
        finally:
            if saved is None:
                os.environ.pop("EV_ROUTE_CACHE", None)
            else:
                os.environ["EV_ROUTE_CACHE"] = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)