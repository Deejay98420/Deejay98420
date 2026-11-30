"""Setup-level metrics and chronological dev / validation / out-of-sample splits."""
from __future__ import annotations

import numpy as np
import pandas as pd

MIN_SETUPS_OK = 100        # below this the sample is flagged LOW
MIN_SETUPS_ANY = 30        # below this the sample is flagged INSUFFICIENT


def split_bounds(index: pd.DatetimeIndex, fracs=(0.6, 0.2, 0.2)) -> dict:
    """Chronological split on calendar time (not trade count)."""
    t0, t1 = index[0], index[-1]
    span = t1 - t0
    a = t0 + span * fracs[0]
    b = a + span * fracs[1]
    return {"dev": (t0, a), "val": (a, b), "oos": (b, t1 + pd.Timedelta(minutes=1))}


def metrics(res, start=None, end=None) -> dict:
    trades = [t for t in res.trades
              if (start is None or t.entry_time >= start) and (end is None or t.entry_time < end)]
    eq = res.equity
    if start is not None:
        eq = eq[(eq.index >= start) & (eq.index < end)]
    days = int(pd.Index(eq.index.normalize()).nunique()) if len(eq) else 0
    n = len(trades)
    pnl = np.array([t.pnl for t in trades]) if n else np.array([])
    rr = np.array([t.r for t in trades]) if n else np.array([])
    gw, gl = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    if len(eq):
        peak = eq.cummax()
        mdd = float(((eq - peak) / peak).min() * 100)
    else:
        mdd = 0.0
    flag = "OK" if n >= MIN_SETUPS_OK else ("LOW" if n >= MIN_SETUPS_ANY else "INSUFFICIENT")
    reasons = pd.Series([t.exit_reason for t in trades]).value_counts().to_dict() if n else {}
    return {
        "setups": n,
        "trading_days": days,
        "setups_per_day": round(n / days, 3) if days else 0.0,
        "win_rate_pct": round(100 * float((pnl > 0).mean()), 2) if n else None,
        "tp1_hit_pct": round(100 * float(np.mean([t.tp1_hit for t in trades])), 2) if n else None,
        "initial_sl_pct": round(100 * float(np.mean([t.initial_sl for t in trades])), 2) if n else None,
        "profit_factor": round(float(gw / gl), 3) if gl > 0 else (None if n == 0 else float("inf")),
        "expectancy_r": round(float(rr.mean()), 3) if n else None,
        "net_profit": round(float(pnl.sum()), 2),
        "commission": round(float(sum(t.commission for t in trades)), 2),
        "max_dd_pct": round(mdd, 2),
        "exit_reasons": reasons,
        "sample": flag,
    }


def split_metrics(res, fracs=(0.6, 0.2, 0.2)) -> dict:
    b = split_bounds(res.equity.index, fracs)
    out = {k: metrics(res, *v) for k, v in b.items()}
    out["all"] = metrics(res)
    out["bounds"] = {k: (str(v[0]), str(v[1])) for k, v in b.items()}
    return out


COLS = ["setups", "setups_per_day", "win_rate_pct", "tp1_hit_pct", "initial_sl_pct",
        "profit_factor", "expectancy_r", "max_dd_pct", "net_profit", "sample"]


def markdown_table(rows: list[tuple[str, dict]]) -> str:
    head = "| run | " + " | ".join(COLS) + " |\n|" + "---|" * (len(COLS) + 1) + "\n"
    body = ""
    for name, m in rows:
        body += f"| {name} | " + " | ".join(str(m.get(k)) for k in COLS) + " |\n"
    return head + body
