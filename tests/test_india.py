"""Offline tests for the NSE dashboard: scan rule, plan, charges, sizing, risk check, history.

    python -m unittest discover -s tests -v
"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import india  # noqa: E402
import india_risk  # noqa: E402

DAY = dt.date(2026, 12, 1)


def t(h, m):
    return dt.time(h, m)


def session(closes, hi_pad=1.0, lo_pad=1.0):
    """75 bars from closes (padded with the last close): (o, h, l, c, v)."""
    closes = list(closes) + [closes[-1]] * (india.SESSION_BARS - len(closes))
    out, prev = [], closes[0]
    for c in closes:
        out.append((prev, max(prev, c) + hi_pad, min(prev, c) - lo_pad, c, 1000))
        prev = c
    return out


def yahoo_res(sess, missing=()):
    """A Yahoo chart result for one session on DAY (bars at the given indexes left out)."""
    base = dt.datetime.combine(DAY, india.OPEN, india.IST)
    keep = [(i, b) for i, b in enumerate(sess) if b and i not in missing]
    q = {k: [b[n] for _, b in keep] for n, k in enumerate(("open", "high", "low", "close", "volume"))}
    return {"timestamp": [int((base + i * india.BAR).timestamp()) for i, _ in keep], "indicators": {"quote": [q]}}


V1 = india.STRATEGIES["v1"]


def bars_dict(sess):
    return {(dt.datetime.combine(DAY, india.OPEN) + i * india.BAR).time(): b for i, b in enumerate(sess) if b}


class ScanRule(unittest.TestCase):
    def test_trigger_is_first_close_above_range_high(self):
        # range bars close 100,101,100 -> highs 101/102/102, range high 102
        hit = india.orb_hit("TEST", yahoo_res(session([100, 101, 100, 101.5, 102.5, 104])), DAY, None, V1)
        self.assertEqual(hit["or_high"], 102.0)
        self.assertEqual(hit["bar_start"], "09:35")        # 101.5 is not above; 102.5 is
        self.assertEqual(hit["at"], "9:40 AM")             # bar close time
        self.assertEqual(hit["price"], 102.5)

    def test_close_equal_to_high_is_not_a_trigger(self):
        self.assertIsNone(india.orb_hit("TEST", yahoo_res(session([100, 101, 100, 102, 102])), DAY, None, V1))

    def test_missing_range_bar_means_no_hit(self):
        res = yahoo_res(session([100, 101, 100, 105]), missing={1})    # no 9:20 bar
        self.assertIsNone(india.orb_hit("TEST", res, DAY, None, V1))

    def test_parse_bars_drops_incomplete_and_off_grid(self):
        base = dt.datetime.combine(DAY, t(9, 15), india.IST)
        ts = [int((base + dt.timedelta(minutes=m)).timestamp()) for m in (0, 5, 7, 10)]
        res = {"timestamp": ts, "indicators": {"quote": [{"open": [1] * 4, "high": [2] * 4, "low": [0.5] * 4,
                                                          "close": [1, 1.1, 9, 1.2], "volume": [5] * 4}]}}
        cutoff = base + dt.timedelta(minutes=12)          # 9:25 bar is still forming
        got = india.parse_bars(res, DAY, cutoff)
        self.assertEqual(sorted(got), [t(9, 15), t(9, 20)])


class PlanAndCharges(unittest.TestCase):
    def hit(self):
        return {"symbol": "BSE", "price": 4137.0, "at": "9:35 AM", "bar_index": 3,
                "or_high": 4084.0, "or_low": 4016.1}

    def test_plan_rounds_stop_down_and_target_up_to_tick(self):
        p = india.plan(self.hit(), DAY)
        self.assertEqual(p["stop"], 4050.05)               # (4084 + 4016.1) / 2 = 4050.05
        self.assertEqual(p["risk_per_share"], 86.95)
        self.assertEqual(p["target"], 4310.9)              # 4137 + 2 * 86.95
        self.assertEqual(round(p["target"] / 0.05, 6) % 1, 0)

    def test_stop_not_below_entry_is_refused(self):
        h = dict(self.hit(), price=4040.0)
        with self.assertRaises(india.NseError):
            india.plan(h, DAY)

    def test_charges_match_hand_calculation(self):
        c = india_risk.charges(100, 1000, 1010, india_risk.DEFAULTS["charges"])
        self.assertEqual(c["brokerage"], 40.0)             # 0.03% of 1 lakh = 30 -> capped at 20, twice
        self.assertEqual(c["stt"], 25.25)                  # 0.025% of the 1,01,000 sell
        self.assertEqual(c["stamp"], 3.0)                  # 0.003% of the buy
        self.assertAlmostEqual(c["total"], 82.73, places=2)


class Sizing(unittest.TestCase):
    def cfg(self, **kw):
        c = india_risk.load_config(tempfile.mkdtemp())
        c.update(kw)
        return c

    def plan(self, entry=4137.0, stop=4050.05, target=4310.9):
        return {"symbol": "BSE", "entry": entry, "stop": stop, "target": target, "flat_by": "15:15"}

    def test_max_loss_includes_charges(self):
        o = india_risk.size(self.plan(), self.cfg())
        self.assertEqual(o["qty"], 5)                      # 500 / 86.95 = 5
        self.assertLessEqual(o["max_loss"], 500)

    def test_position_cap_decides_for_a_tight_stop(self):
        o = india_risk.size(self.plan(entry=391.25, stop=390.15, target=393.45), self.cfg())
        self.assertEqual(o["decided_by"], "position cap")  # 45,000 / 391.25 = 115 shares
        self.assertEqual(o["qty"], 115)

    def test_no_margin_unless_allowed(self):
        d = tempfile.mkdtemp()
        cfg = india_risk.save_config(d, {"leverage": 5, "allow_margin": False})
        self.assertEqual(cfg["leverage"], 1.0)
        cfg = india_risk.save_config(d, {"leverage": 5, "allow_margin": True})
        self.assertEqual(cfg["leverage"], 5.0)

    def test_bad_settings_rejected(self):
        with self.assertRaises(ValueError):
            india_risk.save_config(tempfile.mkdtemp(), {"capital": "lots"})


class RiskCheck(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = india_risk.load_config(self.dir)
        self.plan = {"symbol": "BSE", "date": DAY.isoformat(), "entry": 4137.0, "stop": 4050.05,
                     "target": 4310.9, "flat_by": "15:15", "warnings": []}
        self.order = india_risk.size(self.plan, self.cfg)

    def run_at(self, h, m):
        when = dt.datetime.combine(DAY, t(h, m), india.IST)
        with mock.patch.object(india, "now_ist", return_value=when):
            return india_risk.check(self.plan, self.order, self.cfg, self.dir, True)

    def test_pass_inside_window(self):
        r = self.run_at(10, 0)
        self.assertEqual(r["verdict"], "PASS", [x for x in r["rules"] if not x["ok"]])

    def test_block_after_3pm(self):
        r = self.run_at(15, 5)
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertIn("Inside the entry window", [x["rule"] for x in r["rules"] if not x["ok"]])

    def test_daily_limit_and_one_trade_per_stock(self):
        when = dt.datetime.combine(DAY, t(10, 0), india.IST)
        with mock.patch.object(india, "now_ist", return_value=when):
            india_risk.record_taken(self.dir, self.order)
            r = india_risk.check(self.plan, self.order, self.cfg, self.dir, True)
        failed = [x["rule"] for x in r["rules"] if not x["ok"]]
        self.assertIn("Not already in this stock today", failed)
        self.assertEqual(r["used_today"], self.order["max_loss"])

    def test_old_signal_blocked(self):
        when = dt.datetime.combine(DAY + dt.timedelta(days=1), t(10, 0), india.IST)
        with mock.patch.object(india, "now_ist", return_value=when):
            r = india_risk.check(self.plan, self.order, self.cfg, self.dir, True)
        self.assertIn("Signal is from today's live scan", [x["rule"] for x in r["rules"] if not x["ok"]])


class History(unittest.TestCase):
    def test_target_stop_and_close_outcomes(self):
        up = session([100, 101, 100, 103] + [103 + i for i in range(1, 10)], hi_pad=0.2, lo_pad=0.2)
        down = session([100, 101, 100, 103, 99], hi_pad=0.2, lo_pad=0.2)
        flat = session([100, 101, 100, 103, 103.1], hi_pad=0.2, lo_pad=0.2)
        pool = {DAY - dt.timedelta(days=3): up, DAY - dt.timedelta(days=2): down, DAY - dt.timedelta(days=1): flat}
        h = india.history(pool, india.STRATEGIES["v1"])
        self.assertEqual((h["triggered"], h["target"], h["stop"], h["close"]), (3, 1, 1, 1))
        stop_trade = [x for x in h["trades"] if x["outcome"] == "stop"][0]
        self.assertEqual(stop_trade["R"], -1.0)
        self.assertEqual(stop_trade["exit"], stop_trade["stop"])


class StrategyV2(unittest.TestCase):
    V2 = india.STRATEGIES["v2"]

    def test_late_trigger_is_filtered(self):
        # first close above the range is the 10:15 bar (index 12): after v2's 10:05 cutoff
        b = session([100, 101, 100] + [101] * 9 + [104], hi_pad=0.2, lo_pad=0.2)
        self.assertIsNotNone(india.trigger(b, [], india.STRATEGIES["v1"]))
        self.assertIsNone(india.trigger(b, [], self.V2))

    def test_needs_volume_and_turnover(self):
        b = session([100, 101, 100, 101.25], hi_pad=0.05, lo_pad=0.2)
        thin = [session([100] * 75)] * 10                      # 1,000 shares a bar: tiny turnover
        self.assertIsNone(india.trigger(b, thin, self.V2))
        rich = [[(o, h, l, c, 20) for o, h, l, c, v in session([1e6] * 75)]] * 10   # Rs 150 crore a day
        loud = [(o, h, l, c, 1000) for o, h, l, c, v in b]   # 100x the usual volume, Rs 1e6 prices
        got = india.trigger(loud, rich, self.V2)
        self.assertIsNotNone(got)
        self.assertGreaterEqual(got[3]["rvol"], 1.5)

    def test_no_target_plan_and_order(self):
        hit = {"symbol": "X", "price": 102.0, "at": "9:35 AM", "bar_index": 3, "or_high": 101.8, "or_low": 99.0}
        p = india.plan(hit, DAY, None)
        self.assertIsNone(p["target"])
        o = india_risk.size(p, india_risk.load_config(tempfile.mkdtemp()))
        self.assertIsNone(o["net_rr"])
        self.assertGreater(o["qty"], 0)


if __name__ == "__main__":
    unittest.main()
