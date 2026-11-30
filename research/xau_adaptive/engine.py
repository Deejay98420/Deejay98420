"""Research harness that reproduces strategies/XAUUSD_Adaptive_Strategy.pine bar-for-bar.

Design rules (mirroring the Pine script's execution model):
  * Signals and trade management are evaluated at the CLOSE of each chart bar.
  * Orders created at a bar's close act from the next bar onwards.
  * Market entries fill at the next bar's open. SL / TP1 are anchored to that actual fill price.
  * Inside a chart bar, stop/limit orders are resolved on 1-minute sub-bars (or the chart bar itself
    on 1m charts) using TradingView's bar-path rule: open -> nearer extreme -> farther extreme -> close.
  * The runner stop only moves (to breakeven / trail) at a chart-bar close, exactly like the Pine script.
  * Prices in the data are BID. Longs buy at ask (bid + spread) and sell at bid; shorts sell at bid
    and buy back at ask. Stops for shorts trigger on the ask.
  * Commission is charged per unit (ounce) per side; slippage is applied to market and stop fills.
  * HTF values use the last COMPLETED HTF bar only (equivalent to request.security(expr[1], lookahead_on)).
  * DXY values use the previous DXY bar and are rejected when stale.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Optional

import numpy as np
import pandas as pd

# ─── Presets (must match the Pine script) ──────────────────────────────────────
PRESETS = {
    "scalp": dict(fast=21, slow=50, htf="15min", sl_mult=1.2, trail_mult=1.5, model="pullback",
                  session=(12 * 60, 16 * 60), auto_close=True, weekend=False),
    "intraday": dict(fast=50, slow=200, htf="60min", sl_mult=1.5, trail_mult=2.0, model="pullback",
                     session=(7 * 60, 16 * 60), auto_close=True, weekend=False),
    "swing": dict(fast=50, slow=200, htf="240min", sl_mult=2.2, trail_mult=2.5, model="breakout",
                  session=None, auto_close=False, weekend=True),
}

# Chart timeframes requested for each preset in the research brief.
PRESET_TIMEFRAMES = {
    "scalp": ["1min", "3min", "5min"],
    "intraday": ["15min"],
    "swing": ["60min", "120min", "240min"],
}


@dataclass
class Config:
    preset: str = "intraday"
    tf: str = "15min"
    # entry model
    fast: int = 50
    slow: int = 200
    model: str = "pullback"          # pullback | breakout
    htf: str = "60min"
    htf_ema: int = 50
    use_htf: bool = True
    use_dxy: bool = False            # off unless DXY data is supplied
    dxy_ema: int = 50
    dxy_max_stale: int = 3           # bars
    use_vol: bool = True
    use_ema_trend: bool = True       # False = ablation: drop the fast/slow EMA regime condition
    atr_len: int = 14
    atr_sma: int = 20
    vol_cap: float = 2.5
    # structure model
    struct_len: int = 20
    retest_bars: int = 10
    retest_tol: float = 0.3
    invalid_atr: float = 0.75
    # time
    session: Optional[tuple] = (7 * 60, 16 * 60)   # minutes UTC [start, end)
    auto_close: bool = True
    eod_min: int = 20 * 60 + 30
    weekend: bool = False
    # risk
    sl_mult: float = 1.5
    trail_mult: float = 2.0
    tp1_r: float = 1.5
    tp1_pct: float = 50.0
    risk_pct: float = 1.0
    daily_loss_pct: float = 3.0
    max_lev: float = 20.0
    qty_step: float = 0.01
    initial_capital: float = 10_000.0
    # execution costs
    comm_per_lot_side: float = 3.5   # USD per 100 oz per side
    lot_units: float = 100.0
    slip_ticks: float = 2.0
    tick: float = 0.01
    spread_fallback: float = 0.15    # used when the data carries no spread
    # research-only candidate variants (NOT in the Pine script unless evidence supports them)
    entry_mode: str = "market"       # market | limit
    limit_atr: float = 0.25          # limit placed this many ATR better than the signal close
    limit_bars: int = 3              # bars the limit order stays alive
    sl_mode: str = "atr"             # atr | structure
    struct_sl_bars: int = 5
    struct_sl_buffer: float = 0.2    # ATR
    struct_sl_min: float = 0.6       # ATR clamp
    struct_sl_max: float = 2.0       # ATR clamp
    require_rejection: bool = False  # pullback bar must close in the outer 40% of its range

    @property
    def comm_unit(self) -> float:
        return self.comm_per_lot_side / self.lot_units


def make_config(preset: str, tf: str, **overrides) -> Config:
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}")
    p = dict(PRESETS[preset])
    cfg = Config(preset=preset, tf=tf, **p)
    return replace(cfg, **overrides) if overrides else cfg


# ─── Timeframe helpers ────────────────────────────────────────────────────────
def tf_seconds(tf: str) -> int:
    tf = tf.strip()
    if tf in ("D", "1D"):
        return 86400
    if tf in ("W", "1W"):
        return 7 * 86400
    if tf in ("M", "1M"):
        return 30 * 86400
    return int(pd.Timedelta(tf).total_seconds())


def resolve_htf(htf: str, chart_tf: str) -> str:
    """Mirror of the Pine HTF auto-selection: keep the preset HTF when it is above the chart
    timeframe, otherwise step up to D, then W, then M."""
    c = tf_seconds(chart_tf)
    if tf_seconds(htf) > c:
        return htf
    if c < 86400:
        return "D"
    if c < 7 * 86400:
        return "W"
    return "M"


def _pandas_rule(tf: str) -> str:
    return {"D": "1D", "W": "W-SUN", "M": "MS"}.get(tf, tf)


# ─── Pine-equivalent indicators ───────────────────────────────────────────────
def ema_pine(x: np.ndarray, n: int) -> np.ndarray:
    """ta.ema: seeded with the SMA of the first n values, alpha = 2/(n+1)."""
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    a = 2.0 / (n + 1)
    out[n - 1] = np.mean(x[:n])
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def rma_pine(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    out[n - 1] = np.mean(x[:n])
    for i in range(n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def atr_pine(h, l, c, n) -> np.ndarray:
    pc = np.concatenate([[np.nan], c[:-1]])
    tr = np.where(np.isnan(pc), h - l, np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc))))
    return rma_pine(tr, n)


def sma(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).rolling(n, min_periods=n).mean().to_numpy()


# ─── Bar construction ─────────────────────────────────────────────────────────
def resample(m1: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Aggregate 1-minute BID bars to `tf`. Bars are labelled by their open time (UTC) and aligned
    to midnight UTC. Empty buckets (market closed) are dropped."""
    if tf in ("1min", "1T"):
        out = m1[["open", "high", "low", "close", "spread"]].copy()
    else:
        g = m1.resample(_pandas_rule(tf), label="left", closed="left", origin="start_day")
        out = pd.DataFrame({
            "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
            "close": g["close"].last(), "spread": g["spread"].mean(),
        }).dropna(subset=["open"])
    return out


def htf_frame(m1: pd.DataFrame, htf: str, ema_len: int) -> pd.DataFrame:
    h = resample(m1, htf)
    h["ema"] = ema_pine(h["close"].to_numpy(), ema_len)
    h["close_time"] = h.index + pd.Timedelta(seconds=tf_seconds(htf)) if htf not in ("W", "M") else \
        h.index.to_series().shift(-1).fillna(h.index[-1] + pd.Timedelta(days=7 if htf == "W" else 31))
    return h


def align_completed(chart_open: pd.DatetimeIndex, other: pd.DataFrame, cols) -> pd.DataFrame:
    """For each chart bar, take the latest `other` bar whose CLOSE time <= chart bar OPEN time.
    That is the last bar fully completed before the chart bar began (no lookahead)."""
    left = pd.DataFrame({"t": chart_open})
    right = other[list(cols)].copy()
    right["t"] = other["close_time"].to_numpy()
    right = right.sort_values("t")
    left["t"] = left["t"].astype(right["t"].dtype)
    m = pd.merge_asof(left, right, on="t", direction="backward")
    return m[list(cols)].set_axis(chart_open)


# ─── Result containers ────────────────────────────────────────────────────────
@dataclass
class Trade:
    side: int
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry: float
    qty: float
    stop_dist: float
    risk_cash: float
    sl: float
    tp1: float
    exit_time: Optional[pd.Timestamp] = None
    pnl: float = 0.0            # net of commission, spread and slippage
    commission: float = 0.0
    tp1_hit: bool = False
    initial_sl: bool = False    # whole position stopped at the initial SL before TP1
    exit_reason: str = ""
    legs: list = field(default_factory=list)

    @property
    def r(self) -> float:
        return self.pnl / self.risk_cash if self.risk_cash > 0 else 0.0


@dataclass
class Result:
    cfg: Config
    trades: list
    equity: pd.Series          # bar-close equity (mark-to-market)
    bars: pd.DataFrame
    signals: np.ndarray        # +1 / -1 / 0 per chart bar (decision at that bar's close)
    notes: list


# ─── Engine ───────────────────────────────────────────────────────────────────
class _Pos:
    __slots__ = ("trade", "side", "qty_open", "tp1_qty", "sl", "tp1", "run_stop", "tp1_filled",
                 "tp1_hit", "extreme", "entry", "opened_bar")


def _seg_hits(a, b, level, down):
    """True if the straight price move a->b crosses `level` (downward if down else upward)."""
    return (b <= level < a) if down else (a < level <= b)


def run(m1: pd.DataFrame, cfg: Config, dxy: Optional[pd.DataFrame] = None,
        signal_override: Optional[np.ndarray] = None) -> Result:
    """Run the strategy on 1-minute BID data (`open, high, low, close, spread`, UTC index)."""
    notes = []
    bars = resample(m1, cfg.tf)
    n = len(bars)
    o, h, l, c = (bars[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    sp_bar = bars["spread"].fillna(cfg.spread_fallback).to_numpy(float)
    t_open = bars.index
    tf_s = tf_seconds(cfg.tf)
    t_close = t_open + pd.Timedelta(seconds=tf_s)

    # sub-bar mapping for intrabar resolution
    m1_idx = m1.index
    sub_start = m1_idx.searchsorted(t_open, side="left")
    sub_end = m1_idx.searchsorted(t_close, side="left")
    mo, mh, ml, mc = (m1[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    msp = m1["spread"].fillna(cfg.spread_fallback).to_numpy(float)

    # indicators
    ema_f = ema_pine(c, cfg.fast)
    ema_s = ema_pine(c, cfg.slow)
    atr = atr_pine(h, l, c, cfg.atr_len)
    atr_base = sma(atr, cfg.atr_sma)
    range_hi = pd.Series(h).rolling(cfg.struct_len, min_periods=cfg.struct_len).max().shift(1).to_numpy()
    range_lo = pd.Series(l).rolling(cfg.struct_len, min_periods=cfg.struct_len).min().shift(1).to_numpy()
    swing_lo = pd.Series(l).rolling(cfg.struct_sl_bars, min_periods=1).min().to_numpy()
    swing_hi = pd.Series(h).rolling(cfg.struct_sl_bars, min_periods=1).max().to_numpy()

    # HTF trend (last completed HTF bar)
    htf_tf = resolve_htf(cfg.htf, cfg.tf)
    if htf_tf != cfg.htf:
        notes.append(f"HTF {cfg.htf} not above chart {cfg.tf}; stepped up to {htf_tf}")
    hf = htf_frame(m1, htf_tf, cfg.htf_ema)
    ha = align_completed(t_open, hf, ["close", "ema"])
    htf_c, htf_e = ha["close"].to_numpy(float), ha["ema"].to_numpy(float)
    htf_bull = ~np.isnan(htf_e) & (htf_c > htf_e)
    htf_bear = ~np.isnan(htf_e) & (htf_c < htf_e)

    # DXY (previous DXY bar on the chart timeframe, staleness-checked)
    if cfg.use_dxy and dxy is None:
        notes.append("DXY filter requested but no DXY data supplied -> ALL entries blocked")
    if dxy is not None:
        db = resample(dxy.assign(spread=0.0) if "spread" not in dxy else dxy, cfg.tf)
        db["ema"] = ema_pine(db["close"].to_numpy(), cfg.dxy_ema)
        db["close_time"] = db.index + pd.Timedelta(seconds=tf_s)
        db["bar_time"] = db.index
        da = align_completed(t_open, db, ["close", "ema", "bar_time"])
        dxy_c, dxy_e = da["close"].to_numpy(float), da["ema"].to_numpy(float)
        age = (t_open - pd.DatetimeIndex(da["bar_time"])).total_seconds().to_numpy()
        fresh = ~np.isnan(age) & (age <= (cfg.dxy_max_stale + 1) * tf_s)
        dxy_valid = fresh & ~np.isnan(dxy_c) & ~np.isnan(dxy_e)
    else:
        dxy_c = dxy_e = np.full(n, np.nan)
        dxy_valid = np.zeros(n, bool)
    dxy_bear = dxy_valid & (dxy_c < dxy_e)
    dxy_bull = dxy_valid & (dxy_c > dxy_e)

    # time filters
    mins = (t_open.hour * 60 + t_open.minute).to_numpy()
    dow = t_open.dayofweek.to_numpy()  # Mon=0 .. Sun=6
    close_mins = (t_close.hour * 60 + t_close.minute).to_numpy()
    if cfg.session:
        s0, s1 = cfg.session
        in_sess = (mins >= s0) & (mins < s1) if s0 < s1 else ((mins >= s0) | (mins < s1))
    else:
        in_sess = np.ones(n, bool)
    weekend_closed = (dow == 5) | ((dow == 6) & (mins < 23 * 60)) | ((dow == 4) & (mins >= 20 * 60))
    weekend_ok = ~weekend_closed if cfg.weekend else np.ones(n, bool)
    eod_window = (close_mins >= cfg.eod_min) if cfg.auto_close else np.zeros(n, bool)
    day_key = t_open.normalize().asi8

    cu = cfg.comm_unit
    slip = cfg.slip_ticks * cfg.tick
    pv = 1.0  # XAUUSD CFD: 1 unit = 1 oz, $1 per $1 move

    cash = cfg.initial_capital
    equity_arr = np.empty(n)
    signals = np.zeros(n, np.int8)
    trades: list[Trade] = []
    pos: Optional[_Pos] = None
    pending = None          # dict describing an entry order created at the previous close
    pending_close = False
    day_start_eq = cfg.initial_capital
    halted = False
    prev_eq = cfg.initial_capital
    bull_lvl = bear_lvl = np.nan
    bull_idx = bear_idx = -1

    def close_leg(p: _Pos, qty: float, price: float, t, reason: str):
        nonlocal cash, pos
        tr = p.trade
        gross = (price - p.entry) * qty * pv * p.side
        comm = qty * cu
        cash += gross - comm
        tr.pnl += gross - comm
        tr.commission += comm
        tr.legs.append((reason, qty, price))
        p.qty_open = round(p.qty_open - qty, 10)
        if p.qty_open <= 1e-9:
            tr.exit_time = t
            tr.exit_reason = reason
            tr.initial_sl = (reason == "SL" and not p.tp1_filled)
            tr.tp1_hit = p.tp1_filled
            trades.append(tr)
            pos = None

    def open_position(pend, bid_open, spread, slip_, t, bar_i, limit=False):
        """Fill an entry and anchor SL / TP1 to the ACTUAL fill price
        (Pine: strategy.exit(loss=, profit=) in ticks on the signal bar)."""
        nonlocal cash, pos
        side = pend["side"]
        fill = (bid_open + spread + slip_) if side > 0 else (bid_open - slip_)
        if limit:  # caller passes the bid-equivalent fill price; limit orders take no slippage
            fill = (bid_open + spread) if side > 0 else bid_open
        qty = pend["qty"]
        sd = pend["stop_dist"]
        comm = qty * cu
        cash -= comm
        tr = Trade(side=side, signal_time=pend["signal_time"], entry_time=t, entry=fill, qty=qty,
                   stop_dist=sd, risk_cash=pend["risk_cash"], sl=fill - side * sd,
                   tp1=fill + side * cfg.tp1_r * sd)
        tr.pnl -= comm
        tr.commission += comm
        p = _Pos()
        p.trade, p.side, p.qty_open, p.entry, p.opened_bar = tr, side, qty, fill, bar_i
        p.tp1_qty = round(qty * cfg.tp1_pct / 100, 10)
        p.sl, p.tp1, p.run_stop = tr.sl, tr.tp1, tr.sl
        p.tp1_filled = p.tp1_hit = False
        p.extreme = np.nan
        pos = p

    for i in range(n):
        # ── Phase A: orders working during bar i ──────────────────────────────
        s0_, s1_ = sub_start[i], sub_end[i]
        if s1_ <= s0_:  # no 1m data inside (should not happen); use the bar itself
            subs = [(o[i], h[i], l[i], c[i], sp_bar[i], t_open[i])]
        else:
            subs = [(mo[k], mh[k], ml[k], mc[k], msp[k], m1_idx[k]) for k in range(s0_, s1_)]

        first = True
        for (so, sh, sl_, sc, ssp, st) in subs:
            if first:
                first = False
                if pending_close and pos is not None:
                    px = so - slip if pos.side > 0 else so + ssp + slip
                    close_leg(pos, pos.qty_open, px, st, "EOD")
                pending_close = False
                if pending is not None and pending["type"] == "market" and pos is None:
                    open_position(pending, so, ssp, slip, st, i)
                    pending = None
            # working limit entry (research variant)
            if pending is not None and pending["type"] == "limit" and pos is None:
                lim = pending["price"]
                if pending["side"] > 0:   # buy limit fills when ASK <= limit
                    ask_lo, ask_o = sl_ + ssp, so + ssp
                    if ask_lo <= lim:
                        open_position(pending, min(lim, ask_o) - ssp, ssp, 0.0, st, i, limit=True)
                        pending = None
                else:                     # sell limit fills when BID >= limit
                    if sh >= lim:
                        open_position(pending, max(lim, so), ssp, 0.0, st, i, limit=True)
                        pending = None
            if pos is None:
                continue
            p = pos
            # path in the position's exit-price space (bid for longs, ask for shorts)
            off = 0.0 if p.side > 0 else ssp
            if abs(sh - so) <= abs(so - sl_):
                path = [so + off, sh + off, sl_ + off, sc + off]
            else:
                path = [so + off, sl_ + off, sh + off, sc + off]
            # gap at the sub-bar open
            a = path[0]
            if (p.side > 0 and a <= p.run_stop) or (p.side < 0 and a >= p.run_stop):
                close_leg(p, p.qty_open, a - slip * p.side, st, "SL" if not p.tp1_hit else "BE/Trail")
                continue
            if not p.tp1_filled and ((p.side > 0 and a >= p.tp1) or (p.side < 0 and a <= p.tp1)):
                p.tp1_filled = True
                close_leg(p, p.tp1_qty, a, st, "TP1")
                if pos is None:
                    continue
            for b in path[1:]:
                down = b < a
                stop_dir_down = p.side > 0
                if down == stop_dir_down and _seg_hits(a, b, p.run_stop, down):
                    close_leg(p, p.qty_open, p.run_stop - slip * p.side, st,
                              "SL" if not p.tp1_hit else "BE/Trail")
                    break
                if not p.tp1_filled and down != stop_dir_down and _seg_hits(a, b, p.tp1, down):
                    p.tp1_filled = True
                    close_leg(p, p.tp1_qty, p.tp1, st, "TP1")
                    if pos is None:
                        break
                a = b

        # expire research limit orders
        if pending is not None and pending["type"] == "limit" and i >= pending["expires"]:
            pending = None

        # ── Phase B: bar close ────────────────────────────────────────────────
        mtm = 0.0
        if pos is not None:
            exit_px = c[i] if pos.side > 0 else c[i] + sp_bar[i]
            mtm = (exit_px - pos.entry) * pos.qty_open * pv * pos.side
        eq = cash + mtm
        if i == 0 or day_key[i] != day_key[i - 1]:
            day_start_eq = prev_eq
            halted = False
        daily = (eq - day_start_eq) / day_start_eq * 100
        if daily <= -cfg.daily_loss_pct:
            halted = True

        # management (runner stop moves only here)
        if pos is not None:
            p = pos
            if p.opened_bar == i:
                p.extreme = h[i] if p.side > 0 else l[i]
            p.extreme = max(p.extreme, h[i]) if p.side > 0 else min(p.extreme, l[i])
            p.tp1_hit = p.tp1_hit or p.tp1_filled
            if p.tp1_hit and not np.isnan(atr[i]):
                if p.side > 0:
                    p.run_stop = max(p.run_stop, p.entry, p.extreme - cfg.trail_mult * atr[i])
                else:
                    p.run_stop = min(p.run_stop, p.entry, p.extreme + cfg.trail_mult * atr[i])
            elif p.tp1_hit:
                p.run_stop = max(p.run_stop, p.entry) if p.side > 0 else min(p.run_stop, p.entry)
            else:
                p.run_stop = p.sl

        # structure state machine (same order as Pine)
        long_br = short_br = False
        if not np.isnan(bull_lvl) and (i - bull_idx > cfg.retest_bars or c[i] < bull_lvl - cfg.invalid_atr * atr[i]):
            bull_lvl, bull_idx = np.nan, -1
        if not np.isnan(bear_lvl) and (i - bear_idx > cfg.retest_bars or c[i] > bear_lvl + cfg.invalid_atr * atr[i]):
            bear_lvl, bear_idx = np.nan, -1
        if not np.isnan(bull_lvl):
            long_br = (i > bull_idx and ema_f[i] > ema_s[i] and l[i] <= bull_lvl + cfg.retest_tol * atr[i]
                       and c[i] > bull_lvl and c[i] > o[i])
        if not np.isnan(bear_lvl):
            short_br = (i > bear_idx and ema_f[i] < ema_s[i] and h[i] >= bear_lvl - cfg.retest_tol * atr[i]
                        and c[i] < bear_lvl and c[i] < o[i])
        if i > 0 and not np.isnan(range_hi[i]) and c[i] > range_hi[i] and c[i - 1] <= range_hi[i - 1] and ema_f[i] > ema_s[i]:
            bull_lvl, bull_idx = range_hi[i], i
        if i > 0 and not np.isnan(range_lo[i]) and c[i] < range_lo[i] and c[i - 1] >= range_lo[i - 1] and ema_f[i] < ema_s[i]:
            bear_lvl, bear_idx = range_lo[i], i

        # setups
        rng = h[i] - l[i]
        if cfg.use_ema_trend:
            trend_up = ema_f[i] > ema_s[i] and c[i] > ema_s[i]
            trend_dn = ema_f[i] < ema_s[i] and c[i] < ema_s[i]
        else:
            trend_up = trend_dn = True
        long_pb = trend_up and l[i] <= ema_f[i] and c[i] > ema_f[i] and c[i] > o[i]
        short_pb = trend_dn and h[i] >= ema_f[i] and c[i] < ema_f[i] and c[i] < o[i]
        if cfg.require_rejection and rng > 0:
            long_pb = long_pb and (c[i] - l[i]) / rng >= 0.6
            short_pb = short_pb and (h[i] - c[i]) / rng >= 0.6
        long_setup = long_pb if cfg.model == "pullback" else long_br
        short_setup = short_pb if cfg.model == "pullback" else short_br

        vol_ok = (not cfg.use_vol) or (atr[i] > atr_base[i] and atr[i] < cfg.vol_cap * atr_base[i])
        stop_dist = atr[i] * cfg.sl_mult
        risk_cash = eq * cfg.risk_pct / 100
        flat = pos is None and pending is None
        base_ok = (flat and not halted and vol_ok and in_sess[i] and weekend_ok[i]
                   and not eod_window[i] and not np.isnan(stop_dist) and stop_dist > 0)
        htf_l = (not cfg.use_htf) or htf_bull[i]
        htf_s = (not cfg.use_htf) or htf_bear[i]
        dxy_l = (not cfg.use_dxy) or dxy_bear[i]
        dxy_s = (not cfg.use_dxy) or dxy_bull[i]

        if signal_override is not None:
            sig = int(signal_override[i]) if (flat and not halted) else 0
        else:
            sig = 0
            if base_ok and long_setup and htf_l and dxy_l:
                sig = 1
            elif base_ok and short_setup and htf_s and dxy_s:
                sig = -1

        if sig != 0 and not np.isnan(atr[i]):
            # stop distance
            sd = atr[i] * cfg.sl_mult
            entry_ref = c[i]
            if cfg.entry_mode == "limit":
                entry_ref = c[i] - sig * cfg.limit_atr * atr[i]
            if cfg.sl_mode == "structure":
                lvl = (swing_lo[i] - cfg.struct_sl_buffer * atr[i]) if sig > 0 else (swing_hi[i] + cfg.struct_sl_buffer * atr[i])
                sd = abs(entry_ref - lvl)
                sd = min(max(sd, cfg.struct_sl_min * atr[i]), cfg.struct_sl_max * atr[i])
            # Loss per unit at the stop = stop distance + exit slippage + round-trip commission.
            # Spread and entry slippage are already inside the distance because SL is anchored to the fill.
            cost_unit = 2 * cu + slip
            raw_q = risk_cash / (sd * pv + cost_unit)
            lev_q = eq * cfg.max_lev / (c[i] * pv)
            qty = math.floor(min(raw_q, lev_q) / cfg.qty_step) * cfg.qty_step
            if qty > 0:
                signals[i] = sig
                pending = dict(type=cfg.entry_mode, side=sig, qty=qty, stop_dist=sd, risk_cash=risk_cash,
                               price=entry_ref, expires=i + cfg.limit_bars, signal_time=t_close[i])
                if sig > 0:
                    bull_lvl, bull_idx = np.nan, -1
                else:
                    bear_lvl, bear_idx = np.nan, -1

        if pos is not None and eod_window[i]:
            pending_close = True
        if pending is not None and pending["type"] == "limit" and eod_window[i]:
            pending = None

        equity_arr[i] = eq
        prev_eq = eq

    # close anything still open at the end of the data (marked as such)
    if pos is not None:
        px = c[-1] if pos.side > 0 else c[-1] + sp_bar[-1]
        close_leg(pos, pos.qty_open, px, t_close[-1], "END_OF_DATA")

    return Result(cfg, trades, pd.Series(equity_arr, index=t_open), bars, signals, notes)
