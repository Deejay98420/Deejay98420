"""Mechanics tests for the research harness. These verify EXECUTION LOGIC only.
Synthetic data is used; nothing here is evidence of profitability."""
import unittest

import numpy as np
import pandas as pd

from research.xau_adaptive import data as D
from research.xau_adaptive import engine as E

T0 = pd.Timestamp("2024-03-05 08:00", tz="UTC")   # a Tuesday


def bars(rows, start=T0):
    """rows: list of (open, high, low, close) one per minute."""
    idx = pd.date_range(start, periods=len(rows), freq="1min", tz="UTC")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    df["spread"] = 0.0
    return df


def flat(n, px=2000.0):
    return [(px, px + 0.5, px - 0.5, px)] * n        # TR = 1.0 -> ATR(14) = 1.0


def cfg(**kw):
    base = dict(session=None, auto_close=False, use_htf=False, use_vol=False, sl_mult=2.0, tp1_r=1.5,
                trail_mult=2.0, spread_fallback=0.0, slip_ticks=0, comm_per_lot_side=0.0,
                weekend=False)
    base.update(kw)
    return E.make_config("intraday", "1min", **base)


def override(n, at, side=1):
    s = np.zeros(n, np.int8)
    for a in np.atleast_1d(at):
        s[a] = side
    return s


class FillAnchoring(unittest.TestCase):
    def test_sl_tp_anchored_to_actual_fill_after_gap(self):
        rows = flat(30) + [(2003.0, 2003.2, 2002.8, 2003.0)] + flat(5, 2003.0)
        r = E.run(bars(rows), cfg(), signal_override=override(len(rows), 29))
        t = r.trades[0]
        self.assertAlmostEqual(t.entry, 2003.0)
        self.assertAlmostEqual(t.sl, 2003.0 - t.stop_dist)
        self.assertAlmostEqual(t.tp1, 2003.0 + 1.5 * t.stop_dist)

    def test_long_entry_pays_spread(self):
        m = bars(flat(30) + flat(5))
        m["spread"] = 0.3
        r = E.run(m, cfg(), signal_override=override(len(m), 29))
        self.assertAlmostEqual(r.trades[0].entry, 2000.3)


class ScaleOut(unittest.TestCase):
    def test_tp1_partial_then_breakeven_runner(self):
        rows = flat(30) + [(2000.0, 2000.2, 1999.9, 2000.1),   # entry bar
                           (2000.1, 2003.6, 2000.0, 2003.4),     # TP1 (sd ~2 -> tp1 ~2003)
                           (2003.4, 2003.5, 1990.0, 1990.5)]     # collapse: runner must exit >= entry
        r = E.run(bars(rows), cfg(), signal_override=override(len(rows), 29))
        t = r.trades[0]
        self.assertTrue(t.tp1_hit)
        self.assertFalse(t.initial_sl)
        reasons = [leg[0] for leg in t.legs]
        self.assertEqual(reasons, ["TP1", "BE/Trail"])
        self.assertAlmostEqual(t.legs[0][1], t.qty / 2, places=6)
        self.assertGreaterEqual(t.legs[1][2], t.entry)
        self.assertGreater(t.pnl, 0)

    def test_trailing_stop_ratchets(self):
        rows = flat(30) + [(2000.0, 2000.2, 1999.9, 2000.1), (2000.1, 2003.6, 2000.0, 2003.4)]
        px = 2003.4
        for _ in range(10):
            rows.append((px, px + 1.2, px - 0.1, px + 1.0))
            px += 1.0
        rows.append((px, px + 0.1, px - 30, px - 29))
        r = E.run(bars(rows), cfg(), signal_override=override(len(rows), 29))
        t = r.trades[0]
        self.assertEqual(t.legs[-1][0], "BE/Trail")
        self.assertGreater(t.legs[-1][2], t.entry + 5)   # trailed well above breakeven

    def test_same_bar_tp1_then_sl_keeps_initial_runner_stop(self):
        # Pine moves the runner stop only at bar close, so a same-bar reversal hits the ORIGINAL SL.
        rows = flat(30) + [(2000.0, 2000.2, 1999.9, 2000.1),
                           (2000.1, 2004.0, 1990.0, 1991.0)]   # open nearer high -> high first
        r = E.run(bars(rows), cfg(), signal_override=override(len(rows), 29))
        t = r.trades[0]
        self.assertEqual([leg[0] for leg in t.legs], ["TP1", "SL"])
        self.assertAlmostEqual(t.legs[1][2], t.sl)
        self.assertTrue(t.tp1_hit)
        self.assertFalse(t.initial_sl)


class CostAwareSizing(unittest.TestCase):
    def test_full_stop_loses_about_one_r_including_costs(self):
        m = bars(flat(30) + [(2000.0, 2000.2, 1999.9, 2000.0), (2000.0, 2000.1, 1990.0, 1990.5)])
        m["spread"] = 0.20
        c = cfg(slip_ticks=2, comm_per_lot_side=3.5)
        r = E.run(m, c, signal_override=override(len(m), 29))
        t = r.trades[0]
        self.assertTrue(t.initial_sl)
        self.assertAlmostEqual(t.r, -1.0, delta=0.03)

    def test_naive_sizing_would_overshoot_risk(self):
        m = bars(flat(30) + [(2000.0, 2000.2, 1999.9, 2000.0), (2000.0, 2000.1, 1990.0, 1990.5)])
        c = cfg(slip_ticks=2, comm_per_lot_side=3.5)
        t = E.run(m, c, signal_override=override(len(m), 29)).trades[0]
        naive_qty = t.risk_cash / t.stop_dist
        self.assertLess(t.qty, naive_qty)
        naive_loss = naive_qty * (t.stop_dist + 0.02 + 2 * 0.035)
        self.assertGreater(naive_loss / t.risk_cash, 1.03)


class CircuitBreaker(unittest.TestCase):
    def test_entries_blocked_after_daily_loss_limit(self):
        rows = flat(30)
        sigs = []
        for _ in range(6):                    # repeated losers
            sigs.append(len(rows) - 1)
            rows += [(2000.0, 2000.2, 1999.9, 2000.0), (2000.0, 2000.1, 1990.0, 1990.5)] + flat(20)
        m = bars(rows)
        r = E.run(m, cfg(risk_pct=2.0, daily_loss_pct=3.0), signal_override=override(len(m), sigs))
        self.assertEqual(len(r.trades), 2)    # -2% then -4% -> halted for the rest of the UTC day

    def test_breaker_resets_next_utc_day(self):
        rows = flat(30)
        sigs = []
        for _ in range(3):
            sigs.append(len(rows) - 1)
            rows += [(2000.0, 2000.2, 1999.9, 2000.0), (2000.0, 2000.1, 1990.0, 1990.5)] + flat(20)
        day1 = bars(rows, start=pd.Timestamp("2024-03-05 22:00", tz="UTC"))
        nxt = bars(flat(60), start=pd.Timestamp("2024-03-06 01:00", tz="UTC"))
        m = pd.concat([day1, nxt])
        s = override(len(m), sigs)
        s[len(day1) + 30] = 1
        r = E.run(m, cfg(risk_pct=2.0, daily_loss_pct=3.0), signal_override=s)
        self.assertEqual(len(r.trades), 3)
        self.assertEqual(r.trades[-1].entry_time.date(), pd.Timestamp("2024-03-06").date())


class EndOfDay(unittest.TestCase):
    def test_auto_close_at_2030_utc(self):
        start = pd.Timestamp("2024-03-05 19:50", tz="UTC")
        m = bars(flat(80), start=start)
        r = E.run(m, cfg(auto_close=True), signal_override=override(len(m), 20))
        t = r.trades[0]
        self.assertEqual(t.exit_reason, "EOD")
        self.assertEqual(t.exit_time, pd.Timestamp("2024-03-05 20:30", tz="UTC"))

    def test_swing_preset_holds_overnight(self):
        self.assertFalse(E.PRESETS["swing"]["auto_close"])


class DxyFreshness(unittest.TestCase):
    def setUp(self):
        self.m1 = D.synthetic_m1(days=30, seed=3)

    def test_missing_dxy_blocks_everything(self):
        r = E.run(self.m1, E.make_config("scalp", "5min", use_dxy=True), dxy=None)
        self.assertEqual(len(r.trades), 0)
        self.assertTrue(any("DXY" in n for n in r.notes))

    def test_stale_dxy_blocks_entries(self):
        dxy = D.synthetic_m1(days=30, seed=9, price=104.0)
        cut = self.m1.index[len(self.m1) // 2]
        stale = dxy[dxy.index < cut]
        r = E.run(self.m1, E.make_config("scalp", "5min", use_dxy=True, use_vol=False), dxy=stale)
        late = [t for t in r.trades if t.signal_time > cut + pd.Timedelta(minutes=5 * 5)]
        self.assertEqual(late, [])


class HtfSelection(unittest.TestCase):
    def test_resolution_table(self):
        cases = {("15min", "1min"): "15min", ("15min", "5min"): "15min", ("15min", "15min"): "D",
                 ("60min", "15min"): "60min", ("60min", "60min"): "D", ("240min", "60min"): "240min",
                 ("240min", "120min"): "240min", ("240min", "240min"): "D", ("240min", "D"): "W",
                 ("240min", "W"): "M"}
        for (htf, tf), want in cases.items():
            self.assertEqual(E.resolve_htf(htf, tf), want, (htf, tf))

    def test_htf_value_is_last_completed_bar(self):
        m1 = D.synthetic_m1(days=10, seed=5)
        chart = E.resample(m1, "15min")
        hf = E.htf_frame(m1, "60min", 50)
        al = E.align_completed(chart.index, hf, ["close"])
        for t in chart.index[300:340]:
            done = hf[hf["close_time"] <= t]
            self.assertAlmostEqual(al.loc[t, "close"], done["close"].iloc[-1])
            self.assertTrue((hf.loc[hf["close_time"] <= t].index < t).all())


class NoLookahead(unittest.TestCase):
    def test_signals_identical_when_future_is_removed(self):
        m1 = D.synthetic_m1(days=25, seed=11)
        for preset, tf in (("scalp", "5min"), ("intraday", "15min"), ("swing", "60min")):
            full = E.run(m1, E.make_config(preset, tf))
            cut_t = full.bars.index[int(len(full.bars) * 0.7)]
            part = E.run(m1[m1.index < cut_t], E.make_config(preset, tf))
            k = len(part.signals)
            np.testing.assert_array_equal(full.signals[:k], part.signals, err_msg=f"{preset}@{tf}")


if __name__ == "__main__":
    unittest.main()
