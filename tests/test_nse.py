# -*- coding: utf-8 -*-
"""Offline tests for nse.py. Fixtures are real Yahoo data for HAL.NS, saved 2026-11-29
(60 days of 5-minute bars to Fri 2026-11-27) and daily closes for six symbols.

    python3 -m unittest discover -s tests -v
"""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures")
sys.path.insert(0, ROOT)
import nse  # noqa: E402

IST = nse.IST
CFG = dict(nse.DEFAULTS)


def at(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=IST)


def run(tmp, *argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        code = nse.main(list(argv) + ["--offline", FIX, "--dir", tmp])
    return code, buf.getvalue()


def bar(o, h, l, c, v=1000):
    return {"t": 0, "o": o, "h": h, "l": l, "c": c, "v": v}


def day_from(closes, highs=None, vols=None):
    """Range bars 100/101/99 then the given closes from slot 3."""
    d = {0: bar(100, 101, 99, 100), 1: bar(100, 100.5, 99.5, 100), 2: bar(100, 100.8, 99.6, 100.2)}
    for k, c in enumerate(closes):
        h = highs[k] if highs else max(c, 100)
        d[3 + k] = bar(100, h, min(c, 99.8), c, vols[k] if vols else 1000)
    return d


class Base(unittest.TestCase):
    def setUp(self):
        nse.Ctx.offline, nse.Ctx.now_arg = FIX, None
        nse.Ctx.bars_file, nse.Ctx.bars_delay = None, None
        self.tmp = tempfile.mkdtemp()
        nse.Ctx.sdir = self.tmp
        nse._hol.clear()


class TestHelpers(Base):
    def test_indian_grouping(self):
        self.assertEqual(nse.inr(200000, 0), "₹2,00,000")
        self.assertEqual(nse.inr(119133.6), "₹1,19,133.60")
        self.assertEqual(nse.inr(12345678.9), "₹1,23,45,678.90")
        self.assertEqual(nse.inr(999.5), "₹999.50")
        self.assertEqual(nse.inr(-1500), "-₹1,500.00")

    def test_ticks(self):
        self.assertEqual(nse.floor_tick(4923.0, 0.05), 4923.0)
        self.assertEqual(nse.floor_tick(358.325, 0.05), 358.3)
        self.assertEqual(nse.round_tick(5045.70, 0.05), 5045.7)
        self.assertEqual(nse.round_tick(100.03, 0.05), 100.05)
        self.assertEqual(nse.round_tick(100.02, 0.05), 100.0)

    def test_symbols_and_times(self):
        self.assertEqual(nse.norm(" nse:m&m "), "M&M")
        self.assertEqual(nse.norm("bajaj-auto.ns"), "BAJAJ-AUTO")
        self.assertEqual(nse.hhmm_to_min("09:15"), 555)
        self.assertEqual(nse.min_to_hhmm(910), "15:10")
        with self.assertRaises(nse.Stop):
            nse.hhmm_to_min("25:00")


class TestCalendar(Base):
    def test_days(self):
        self.assertEqual(nse.day_status(dt.date(2026, 11, 27)), (True, "", True))
        ok, why, known = nse.day_status(dt.date(2026, 11, 24))
        self.assertFalse(ok)
        self.assertIn("Guru Nanak", why)
        self.assertEqual(nse.day_status(dt.date(2026, 11, 29))[:2], (False, "weekend"))
        self.assertFalse(nse.day_status(dt.date(2026, 1, 15))[0])   # ad hoc election holiday
        self.assertFalse(nse.day_status(dt.date(2026, 12, 25))[0])

    def test_sixteen_weekday_holidays_2026(self):
        h = nse.holidays_for(2026)
        wk = [d for d in h if dt.date.fromisoformat(d).weekday() < 5]
        self.assertEqual(len(wk), 16)

    def test_unknown_year_is_flagged_not_guessed(self):
        self.assertIsNone(nse.holidays_for(2027))
        self.assertEqual(nse.day_status(dt.date(2027, 1, 26)), (True, "", False))
        self.assertIn("2027", nse.calendar_warning(dt.date(2027, 1, 26)))
        self.assertIsNone(nse.calendar_warning(dt.date(2026, 11, 27)))

    def test_phases(self):
        self.assertEqual(nse.phase(at("2026-11-27 09:10"), CFG)[0], "pre-open")
        self.assertEqual(nse.phase(at("2026-11-27 09:20"), CFG)[0], "forming")
        self.assertEqual(nse.phase(at("2026-11-27 10:00"), CFG)[0], "open")
        self.assertEqual(nse.phase(at("2026-11-27 15:30"), CFG)[0], "after")
        self.assertEqual(nse.phase(at("2026-11-24 10:00"), CFG)[0], "closed")

    def test_next_open(self):
        self.assertEqual(nse.next_open(at("2026-11-29 14:00")), dt.date(2026, 11, 30))
        self.assertEqual(nse.next_open(at("2026-11-27 08:00")), dt.date(2026, 11, 27))
        self.assertEqual(nse.next_open(at("2026-12-24 16:00")), dt.date(2026, 12, 28))

    def test_completed_bars(self):
        d = dt.date(2026, 11, 27)
        self.assertEqual(nse.completed_bars(d, at("2026-11-27 09:19")), 0)
        self.assertEqual(nse.completed_bars(d, at("2026-11-27 09:20")), 1)
        self.assertEqual(nse.completed_bars(d, at("2026-11-27 10:20")), 13)
        self.assertEqual(nse.completed_bars(d, at("2026-11-27 16:00")), 75)
        self.assertEqual(nse.completed_bars(d, at("2026-11-28 09:00")), 75)
        self.assertEqual(nse.completed_bars(d, at("2026-11-26 12:00")), 0)


class TestEntryRule(Base):
    def test_wick_is_not_a_trigger(self):
        d = day_from([100.5, 100.9], highs=[102.0, 103.0])
        ev = nse.evaluate_entry(d, 5, CFG)
        self.assertEqual(ev["status"], "waiting")
        self.assertEqual(ev["or_high"], 101)
        self.assertEqual(ev["or_low"], 99)

    def test_close_at_level_is_not_above(self):
        ev = nse.evaluate_entry(day_from([101.0]), 4, CFG)
        self.assertEqual(ev["status"], "waiting")

    def test_first_close_above(self):
        ev = nse.evaluate_entry(day_from([100.5, 101.3, 102.0]), 6, CFG)
        self.assertEqual((ev["status"], ev["entry_slot"], ev["entry_price"], ev["entry_time"]),
                         ("triggered", 4, 101.3, "09:40"))

    def test_open_bar_does_not_count(self):
        ev = nse.evaluate_entry(day_from([100.5, 101.3]), 4, CFG)   # slot 4 still forming
        self.assertEqual(ev["status"], "waiting")

    def test_forming_and_missing(self):
        self.assertEqual(nse.evaluate_entry(day_from([]), 2, CFG)["status"], "forming")
        d = day_from([102])
        del d[1]
        self.assertEqual(nse.evaluate_entry(d, 4, CFG)["status"], "no-data")

    def test_volume_filter_moves_the_trigger(self):
        d = day_from([101.5, 101.6], vols=[500, 2500])
        ev = nse.evaluate_entry(d, 5, CFG, min_vol_x=1.5)
        self.assertEqual((ev["status"], ev["entry_slot"]), ("triggered", 4))

    def test_level_setup(self):
        ev = nse.evaluate_entry(day_from([101.5, 103.2]), 5, CFG, "level", 103.0)
        self.assertEqual((ev["status"], ev["entry_slot"]), ("triggered", 4))
        with self.assertRaises(nse.Stop):
            nse.evaluate_entry(day_from([101.5]), 4, CFG, "level", None)

    def test_expires_after_cutoff(self):
        cfg = dict(CFG, no_entries_after="09:40")
        ev = nse.evaluate_entry(day_from([100.5, 100.6, 102.0]), 6, cfg)
        self.assertEqual(ev["status"], "expired")
        ev = nse.evaluate_entry(day_from([100.5, 100.6, 100.7]), 6, cfg)
        self.assertEqual(ev["status"], "expired")


class TestPlan(Base):
    def test_hal_friday(self):
        raw, desc = nse.stop_price("or-mid", 4963.9, 4939.0, 4907.0)
        self.assertEqual(raw, 4923.0)
        p = nse.make_plan(4963.9, raw, "2R", 0.05)
        self.assertEqual((p["stop"], p["risk_per_share"], p["target"], p["target_r"]), (4923.0, 40.9, 5045.7, 2.0))

    def test_rules(self):
        self.assertEqual(nse.stop_price("or-low", 100, 101, 99)[0], 99)
        self.assertAlmostEqual(nse.stop_price("pct:1", 200, None, None)[0], 198.0)
        self.assertEqual(nse.stop_price("price:95.5", 100, None, None)[0], 95.5)
        self.assertAlmostEqual(nse.stop_price("atr:1.5", 100, None, None, atr=2.0)[0], 97.0)
        for bad in ("or-mid", "banana", "atr:2"):
            with self.assertRaises(nse.Stop):
                nse.stop_price(bad, 100, None, None)

    def test_refusals(self):
        for stop, target in ((100.0, "2R"), (101.0, "2R"), (98.0, "price:99"), (98.0, "soon")):
            with self.assertRaises(nse.Stop):
                nse.make_plan(100.0, stop, target, 0.05)
        with self.assertRaises(nse.Stop):          # 0.20 on 1,000 is under 0.05 % of the price
            nse.make_plan(1000.0, 999.8, "2R", 0.05)
        self.assertEqual(nse.make_plan(1000.0, 999.5, "2R", 0.05)["risk_per_share"], 0.5)
        p = nse.make_plan(100.0, 98.0, "price:103", 0.05)
        self.assertEqual((p["target"], p["target_r"]), (103.0, 1.5))

    def test_atr(self):
        d = {0: bar(100, 102, 99, 101), 1: bar(101, 103, 100, 102), 2: bar(102, 102.5, 101, 101.5)}
        atr, n = nse.atr_at(d, 2)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(atr, (3 + 3 + 1.5) / 3)


class TestSetups(Base):
    def test_breakout_and_rsi(self):
        c = [100.0] * 30 + [101.0]
        self.assertIn("breakout_20d", nse.daily_setups(c))
        self.assertEqual(nse.rsi14([float(i) for i in range(1, 40)]), 100.0)
        self.assertIsNone(nse.rsi14([1.0, 2.0]))
        self.assertEqual(nse.daily_setups([1.0] * 10), [])

    def test_oversold_then_bounce(self):
        down = [200.0 - 2 * i for i in range(40)]
        self.assertIn("oversold", nse.daily_setups(down))
        self.assertIn("oversold_bounce", nse.daily_setups(down + [down[-1] + 0.5]))

    def test_bull_flag(self):
        c = [100.0] * 20 + [100 + 1.5 * i for i in range(1, 11)] + [115.2, 115.0, 115.4, 115.1, 115.3]
        self.assertIn("bull_flag", nse.daily_setups(c))

    def test_reclaim(self):
        c = [100.0] * 25 + [99.0, 98.5, 98.0, 97.5, 101.0]
        self.assertIn("reclaim_ma20", nse.daily_setups(c))


class TestReplay(Base):
    @classmethod
    def setUpClass(cls):
        nse.Ctx.offline = FIX
        _, bars = nse.chart("HAL", "60d")
        cls.ses = nse.sessions(bars)
        cls.full = nse.full_sessions(cls.ses, dt.date(2026, 11, 27))
        cls.pool = nse.build_pool(cls.full)
        cls.plan = {"symbol": "HAL", "date": "2026-11-27", "setup": "orb", "entry": 4963.9, "entry_slot": 3,
                    "stop": 4923.0, "stop_rule": "or-mid", "target": 5045.7, "target_r": 2.0,
                    "risk_per_share": 40.9}

    def test_fixture_shape(self):
        self.assertEqual(len(self.ses), 60)
        self.assertEqual(len(self.full), 58)
        day = self.ses[dt.date(2026, 11, 27)]
        self.assertEqual(day[3]["c"], 4963.89990234375)
        self.assertNotIn(73, day)                      # Yahoo's 15:20 bar is missing
        self.assertEqual(len(self.pool[10]), 58)

    def test_seeded_and_consistent(self):
        a = nse.simulate(4963.9, 4923.0, 5045.7, 3, 70, self.pool, 10000, 19, 2)
        b = nse.simulate(4963.9, 4923.0, 5045.7, 3, 70, self.pool, 10000, 19, 2)
        self.assertEqual(a, b)
        self.assertAlmostEqual(a["target_first"] + a["stop_first"] + a["neither"], 1.0)
        self.assertEqual(a["bars"], 67)
        self.assertEqual((round(a["target_first"], 3), round(a["stop_first"], 3), round(a["neither"], 3)),
                         (0.182, 0.435, 0.384))
        self.assertLess(a["close_p05"], a["close_median"])
        self.assertLess(a["close_median"], a["close_p95"])
        c = nse.simulate(4963.9, 4923.0, 5045.7, 3, 70, self.pool, 10000, 7, 2)
        self.assertLess(abs(c["target_first"] - a["target_first"]), 0.03)

    def test_wider_stop_is_hit_less(self):
        a = nse.simulate(4963.9, 4923.0, 5045.7, 3, 70, self.pool, 4000, 19, 2)
        b = nse.simulate(4963.9, 4880.0, 5045.7, 3, 70, self.pool, 4000, 19, 2)
        self.assertLess(b["stop_first"], a["stop_first"])

    def test_history(self):
        h = nse.history(self.full, self.plan, CFG, 70)
        self.assertEqual((h["sessions"], h["fired"], h["target"], h["stop"], h["neither"]), (58, 31, 3, 14, 14))
        self.assertEqual(h["fired"], h["target"] + h["stop"] + h["neither"])
        self.assertIsNone(nse.history(self.full, dict(self.plan, setup="level"), CFG, 70))

    def test_window_limits(self):
        self.assertEqual(nse.end_slot_for(nse.hhmm_to_min("15:10")), 70)
        self.assertEqual(nse.end_slot_for(nse.hhmm_to_min("15:15")), 71)
        with self.assertRaises(nse.Stop):
            nse.end_slot_for(nse.hhmm_to_min("15:25"))
        with self.assertRaises(nse.Stop):
            nse.simulate(100, 99, 102, 70, 70, self.pool)

    def test_verdict_words(self):
        mk = lambda t, s, r=0.0: {"target_first": t, "stop_first": s, "neither": 1 - t - s, "avg_r": r}
        self.assertTrue(nse.verdict(mk(0.30, 0.28), 1.0)[0].startswith("Close to a coin flip"))
        self.assertTrue(nse.verdict(mk(0.182, 0.435), 2.0)[0].startswith("Close to break-even"))
        self.assertTrue(nse.verdict(mk(0.45, 0.30), 1.0)[0].startswith("Leans toward the target"))
        self.assertTrue(nse.verdict(mk(0.10, 0.60), 1.0)[0].startswith("Strongly toward the stop"))
        self.assertEqual(len(nse.verdict(mk(0.2, 0.2), 1.0)), 2)     # 60 % neither adds a line
        self.assertIn("No replay", nse.verdict(mk(0.0, 0.0), 1.0)[0])


class TestSizeAndRisk(Base):
    def cfg(self, **kw):
        c = dict(CFG, budget=200000, max_loss_per_trade=1000)
        c.update(kw)
        return c

    def order(self, **kw):
        o = {"symbol": "HAL", "side": "buy", "qty": 24, "stop": 4923.0, "target": 5045.7,
             "plan": {"date": "2026-11-27", "entry": 4963.9}}
        o.update(kw)
        return o

    def test_needs_the_users_numbers(self):
        with self.assertRaises(nse.Stop):
            nse.size_position(dict(CFG), 4963.9, 4923.0)
        with self.assertRaises(nse.Stop):
            nse.size_position(dict(CFG, budget=200000), 4963.9, 4923.0)

    def test_max_loss_decides(self):
        qty, limits, decider = nse.size_position(self.cfg(), 4963.9, 4923.0)
        self.assertEqual((qty, decider), (24, "max loss"))
        self.assertLessEqual(qty * 40.9, 1000)
        self.assertGreater((qty + 1) * 40.9, 1000)

    def test_cash_decides(self):
        qty, _, decider = nse.size_position(self.cfg(max_loss_per_trade=50000, cash_buffer_pct=10), 4963.9, 4923.0)
        self.assertEqual((qty, decider), (36, "cash"))

    def test_leverage_raises_the_ceiling_not_the_size(self):
        cash = self.cfg(budget=350000, max_loss_per_trade=10000)
        qty, _, decider = nse.size_position(cash, 4063.5, 4009.1)
        self.assertEqual(qty, 86)                      # capped by the cash, not by the max loss
        self.assertIn(decider, ("position cap", "cash"))
        lev = dict(cash, leverage=5)
        qty, limits, decider = nse.size_position(lev, 4063.5, 4009.1)
        self.assertEqual((qty, decider), (183, "max loss"))
        self.assertEqual([x[0] for x in limits], ["max loss", "position cap", "buying power"])
        self.assertEqual(limits[2][1], 430)
        tight = dict(lev, max_loss_per_trade=50000)
        self.assertEqual(nse.size_position(tight, 4063.5, 4009.1)[0], 430)
        with self.assertRaises(nse.Stop):
            nse.size_position(dict(cash, leverage=0.5), 4063.5, 4009.1)

    def test_leverage_in_the_risk_check(self):
        o = {"symbol": "BSE", "side": "buy", "qty": 183, "stop": 4009.1, "target": 4172.3,
             "plan": {"date": "2026-11-27", "entry": 4063.5}}
        now = at("2026-11-27 09:36")
        cash = self.cfg(budget=350000, max_loss_per_trade=10000)
        self.assertTrue(any(x.startswith("cash") for x in nse.check_order(o, cash, now, [])[0]))
        b, _, f = nse.check_order(o, dict(cash, leverage=5), now, [])
        self.assertEqual(b, [])
        self.assertAlmostEqual(f["capital_multiple"], 183 * 4063.5 / 350000)
        self.assertAlmostEqual(f["loss_pct_capital"], 183 * 54.4 / 350000 * 100, places=3)
        big = dict(o, qty=431)
        self.assertTrue(any(x.startswith("buying power") for x in
                            nse.check_order(big, dict(cash, leverage=5, max_loss_per_trade=50000), now, [])[0]))

    def test_pass(self):
        b, w, f = nse.check_order(self.order(), self.cfg(), at("2026-11-27 10:20"), [])
        self.assertEqual(b, [])
        self.assertAlmostEqual(f["max_loss"], 981.6, places=2)
        self.assertAlmostEqual(f["reward_risk"], 2.0, places=2)
        self.assertTrue(any("daily loss" in x for x in w))

    def test_blocks(self):
        now = at("2026-11-27 10:20")
        self.assertTrue(any(x.startswith("loss") for x in nse.check_order(self.order(qty=25), self.cfg(), now, [])[0]))
        self.assertTrue(any("no max loss" in x for x in nse.check_order(self.order(), dict(CFG), now, [])[0]))
        j = [{"symbol": "SBIN", "max_loss": 2500.0}]
        self.assertTrue(any(x.startswith("daily loss") for x in
                            nse.check_order(self.order(), self.cfg(max_daily_loss=3000), now, j)[0]))
        self.assertTrue(any(x.startswith("trades") for x in
                            nse.check_order(self.order(), self.cfg(max_trades_per_day=1), now, j)[0]))
        self.assertTrue(any(x.startswith("duplicate") for x in
                            nse.check_order(self.order(), self.cfg(), now, [{"symbol": "HAL", "max_loss": 1}])[0]))
        self.assertTrue(any(x.startswith("blocked") for x in
                            nse.check_order(self.order(), self.cfg(blocked=["hal"]), now, [])[0]))
        self.assertTrue(any(x.startswith("reward:risk") for x in
                            nse.check_order(self.order(), self.cfg(min_reward_risk=3), now, [])[0]))
        self.assertTrue(any(x.startswith("position") for x in
                            nse.check_order(self.order(qty=24), self.cfg(max_position_pct=50), now, [])[0]))
        self.assertEqual(nse.check_order(self.order(stop=None), self.cfg(), now, [])[0], ["stop: no stop on the order"])
        self.assertTrue(nse.check_order(self.order(qty=0), self.cfg(), now, [])[0][0].startswith("format"))

    def test_window_and_closed_market(self):
        late = nse.check_order(self.order(), self.cfg(), at("2026-11-27 14:45"), [])[0]
        self.assertTrue(any(x.startswith("window") for x in late))
        shut = nse.check_order(self.order(), self.cfg(), at("2026-11-24 10:20"), [])[0]
        self.assertTrue(any("not open" in x for x in shut))
        self.assertTrue(any(x.startswith("stale") for x in shut))

    def test_a_higher_fresh_price_raises_the_risk(self):
        b, _, f = nse.check_order(self.order(), self.cfg(), at("2026-11-27 10:20"), [], fresh_price=5000.0)
        self.assertEqual(f["entry_from"], "the latest price")
        self.assertTrue(any(x.startswith("loss") for x in b))
        _, _, f2 = nse.check_order(self.order(), self.cfg(), at("2026-11-27 10:20"), [], fresh_price=4950.0)
        self.assertEqual(f2["entry_from"], "the plan's entry")


class TestCommandLine(Base):
    NOW = ("--now", "2026-11-27 10:20")

    def test_the_whole_chain_offline(self):
        t = self.tmp
        code, text = run(t, "entry", "HAL", "--write", *self.NOW)
        self.assertEqual(code, 0)
        self.assertIn("TRIGGERED 09:35 at ₹4,963.90", text)
        self.assertIn("45 minutes ago", text)
        code, text = run(t, "plan", "--write", *self.NOW)
        self.assertEqual(code, 0)
        self.assertIn("₹4,923.00", text)
        self.assertIn("₹5,045.70", text)
        code, text = run(t, "replay", "--write")
        self.assertEqual(code, 0)
        self.assertIn("seed 19", text)
        self.assertIn("58 full sessions", text)
        self.assertIn("fired 31 times: 3 target, 14 stop, 14 neither", text)
        self.assertIn("not a prediction", text)
        code, text = run(t, "size", "--write", *self.NOW)
        self.assertEqual(code, 1)
        self.assertIn("Nothing is assumed", text)
        self.assertEqual(run(t, "config", "--budget", "200000", "--max-loss", "1000", "--max-daily-loss", "3000")[0], 0)
        code, text = run(t, "size", "--write", *self.NOW)
        self.assertEqual(code, 0)
        self.assertIn("24 shares = ₹1,19,133.60", text)
        self.assertIn("HYPOTHETICAL", text)
        code, text = run(t, "risk", *self.NOW)
        self.assertEqual(code, 0)
        self.assertIn("PASS", text)
        self.assertEqual(run(t, "journal", "add", *self.NOW)[0], 0)
        code, text = run(t, "risk", *self.NOW)
        self.assertEqual(code, 1)
        self.assertIn("duplicate", text)
        with open(os.path.join(t, "orders.json"), encoding="utf-8") as fh:
            o = json.load(fh)
        self.assertTrue(o["paper"])
        self.assertEqual(o["orders"][0]["qty"], 24)

    def test_states_through_the_day(self):
        t = self.tmp
        self.assertIn("NOT OPEN YET", run(t, "entry", "HAL", "--now", "2026-11-27 09:00")[1])
        self.assertIn("RANGE FORMING", run(t, "entry", "HAL", "--now", "2026-11-27 09:20")[1])
        self.assertIn("WAITING", run(t, "entry", "HAL", "--now", "2026-11-27 09:32")[1])
        self.assertIn("MARKET CLOSED", run(t, "entry", "HAL", "--now", "2026-11-24 10:00")[1])
        self.assertIn("MARKET CLOSED", run(t, "entry", "HAL", "--now", "2026-11-29 10:00")[1])
        code, text = run(t, "entry", "HAL", "--now", "2026-11-27 14:45")
        self.assertIn("past your 14:30 entry cutoff", text)

    def test_plan_refuses_without_a_trigger(self):
        t = self.tmp
        run(t, "entry", "HAL", "--write", "--now", "2026-11-27 09:32")
        code, text = run(t, "plan", "--now", "2026-11-27 09:32")
        self.assertEqual(code, 1)
        self.assertIn("has not triggered", text)
        code, text = run(t, "plan", "--symbol", "HAL", "--entry", "4950", "--stop", "pct:1", "--now", "2026-11-27 09:32")
        self.assertEqual(code, 0)
        self.assertIn("planned ahead", text)

    def test_scan_and_clock(self):
        code, text = run(self.tmp, "scan", "--symbols", "HAL,RELIANCE,APLAPOLLO,ICICIBANK,MCX,COFORGE",
                         "--now", "2026-11-29 14:00")
        self.assertEqual(code, 0)
        self.assertIn("Closes through 2026-11-27", text)
        self.assertIn("Fetched 6 of 6 charts", text)
        self.assertIn("not a list of stocks to buy", text)
        code, text = run(self.tmp, "clock", "--now", "2026-11-29 14:00")
        self.assertIn("NSE CLOSED", text)
        self.assertIn("Mon 2026-11-30", text)
        code, text = run(self.tmp, "orb", "--now", "2026-11-29 10:15")
        self.assertEqual(code, 1)
        self.assertIn("weekend", text)

    def test_partial_scan_is_called_partial(self):
        code, text = run(self.tmp, "scan", "--symbols", "HAL,NOSUCHSYMBOL", "--now", "2026-11-29 14:00", "--no-write")
        self.assertIn("Fetched 1 of 2 charts (1 failed", text)
        self.assertIn("PARTIAL", text)

    def _bars_file(self, upto_slot, symbol="NSE_DLY:HAL"):
        nse.Ctx.offline = FIX
        _, bars = nse.chart("HAL", "60d")
        day = nse.sessions(bars)[dt.date(2026, 11, 27)]
        rows = [[day[k]["t"], day[k]["o"], day[k]["h"], day[k]["l"], day[k]["c"], day[k]["v"]]
                for k in sorted(day) if k <= upto_slot]
        path = os.path.join(self.tmp, "tv.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"symbol": symbol, "resolution": "5", "rows": rows}, fh)
        return path

    def test_tradingview_bars_give_the_same_trigger(self):
        path = self._bars_file(12)
        code, text = run(self.tmp, "entry", "HAL", "--bars", path, "--bars-delay", "0", "--write", *self.NOW)
        self.assertEqual(code, 0)
        self.assertIn("TRIGGERED 09:35 at \u20b94,963.90", text)
        self.assertIn("TradingView chart, real-time feed", text)
        with open(os.path.join(self.tmp, "entry.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["source"], "TradingView chart bars")
        self.assertEqual(run(self.tmp, "plan", "--write", *self.NOW)[0], 0)
        code, text = run(self.tmp, "levels")
        lv = json.loads(text)
        self.assertEqual([x["name"] for x in lv["lines"]], ["Range high", "Range low", "Entry", "Stop", "Target"])
        self.assertEqual([x["price"] for x in lv["lines"]], [4939.0, 4907.0, 4963.9, 4923.0, 5045.7])
        self.assertEqual(lv["tv_symbol"], "NSE:HAL")
        self.assertEqual(lv["session_open"], int(at("2026-11-27 09:15").timestamp()))
        self.assertEqual(lv["flat_by"], int(at("2026-11-27 15:10").timestamp()))

    def test_delayed_tradingview_feed_is_said_not_hidden(self):
        path = self._bars_file(1)                    # a 15-minute-late feed at 09:36 has only two bars
        code, text = run(self.tmp, "entry", "HAL", "--bars", path, "--bars-delay", "900", "--now", "2026-11-27 09:36")
        self.assertEqual(code, 1)
        self.assertIn("NO DATA", text)
        path = self._bars_file(9)                    # at 10:20 the feed has reached the 10:00 bar
        code, text = run(self.tmp, "entry", "HAL", "--bars", path, "--bars-delay", "900", *self.NOW)
        self.assertIn("TRIGGERED 09:35", text)
        self.assertIn("feed is 15 minutes behind the clock", text)
        self.assertIn("delayed 15 minutes", text)

    def test_wrong_bars_are_refused(self):
        path = self._bars_file(12, symbol="NSE:SBIN")
        code, text = run(self.tmp, "entry", "HAL", "--bars", path, *self.NOW)
        self.assertEqual(code, 1)
        self.assertIn("bars file is for SBIN, not HAL", text)
        code, text = run(self.tmp, "entry", "HAL", "--bars", os.path.join(self.tmp, "missing.json"), *self.NOW)
        self.assertIn("No bars file", text)

    def test_no_order_route_exists(self):
        with open(os.path.join(ROOT, "nse.py"), encoding="utf-8") as fh:
            src = fh.read().lower()
        for word in ("place_order", "kite", "alpaca", "api_key", "access_token", "smartapi", "upstox"):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
