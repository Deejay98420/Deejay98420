"""Data loading for the XAUUSD research harness.

Accepted inputs
  * Tick files: CSV / MT5 "Export Ticks" (tab separated, <DATE> <TIME> <BID> <ASK> ...),
    or any CSV with columns time,bid,ask (time = ISO string or epoch ms/s).
  * 1-minute bar files: MT5 "Export Bars" (<DATE> <TIME> <OPEN> <HIGH> <LOW> <CLOSE> <TICKVOL> <VOL> <SPREAD>,
    spread in points) or CSV with time,open,high,low,close[,spread].

All output is 1-minute BID bars in UTC with a `spread` column (price units).

Broker server time: PU Prime MT4/MT5 servers run on "New York close" time (GMT+2 in northern winter,
GMT+3 during US daylight saving). Use --server-tz mt-ny-close to convert; this is an ASSUMPTION that
must be confirmed against the account's server clock before results are trusted.
"""
from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import pandas as pd


def _to_utc(ts: pd.Series, server_tz: str) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(ts)
    if idx.tz is not None:
        return idx.tz_convert("UTC")
    if server_tz == "utc":
        return idx.tz_localize("UTC")
    if server_tz == "mt-ny-close":
        # server time = New York local time + 7h  =>  UTC = NY-localize(server - 7h)
        ny = (idx - pd.Timedelta(hours=7)).tz_localize("America/New_York", ambiguous="NaT",
                                                        nonexistent="shift_forward")
        return ny.tz_convert("UTC")
    if server_tz.startswith(("+", "-")):
        return (idx - pd.Timedelta(hours=float(server_tz))).tz_localize("UTC")
    return idx.tz_localize(server_tz).tz_convert("UTC")


def _read_any(path: Path) -> pd.DataFrame:
    head = path.open("r", errors="replace").readline()
    sep = "\t" if "\t" in head else ("," if "," in head else ";")
    df = pd.read_csv(path, sep=sep)
    df.columns = [str(col).strip().strip("<>").lower() for col in df.columns]
    return df


def _time_col(df: pd.DataFrame) -> pd.Series:
    if "date" in df and "time" in df:
        return pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str), format="mixed")
    for k in ("time", "timestamp", "datetime", "date"):
        if k in df:
            s = df[k]
            if np.issubdtype(s.dtype, np.number):
                unit = "ms" if s.iloc[0] > 1e11 else "s"
                return pd.to_datetime(s, unit=unit, utc=True)
            return pd.to_datetime(s, format="mixed")
    raise ValueError("no time column found")


def load_m1(path: str | Path, server_tz: str = "utc", point: float = 0.01) -> pd.DataFrame:
    """Load ticks or 1m bars and return UTC 1-minute BID bars with spread."""
    path = Path(path)
    if path.suffix == ".pkl":
        return pd.read_pickle(path)
    df = _read_any(path)
    t = _to_utc(_time_col(df), server_tz)
    df = df.set_axis(t).loc[lambda d: d.index.notna()]
    if {"bid", "ask"} <= set(df.columns):
        bid = df["bid"].replace(0, np.nan).ffill()
        ask = df["ask"].replace(0, np.nan).ffill()
        g = pd.DataFrame({"bid": bid, "spr": ask - bid}).resample("1min", label="left", closed="left")
        m1 = pd.DataFrame({"open": g["bid"].first(), "high": g["bid"].max(), "low": g["bid"].min(),
                           "close": g["bid"].last(), "spread": g["spr"].mean(), "ticks": g["bid"].count()})
        return m1.dropna(subset=["open"])
    need = {"open", "high", "low", "close"}
    if not need <= set(df.columns):
        raise ValueError(f"unrecognised columns {list(df.columns)}")
    m1 = df[["open", "high", "low", "close"]].astype(float).copy()
    m1["spread"] = df["spread"].astype(float) * point if "spread" in df else np.nan
    m1 = m1[~m1.index.duplicated()].sort_index()
    return m1


def gap_report(m1: pd.DataFrame, min_gap_minutes: int = 30) -> dict:
    """Find data holes inside normal XAUUSD trading hours (ignores the weekend close and the
    daily 21:00-23:00 UTC maintenance break)."""
    idx = m1.index
    d = pd.Series(idx[1:] - idx[:-1], index=idx[:-1])
    gaps = d[d > pd.Timedelta(minutes=min_gap_minutes)]
    rows = []
    for t0, dt in gaps.items():
        t1 = t0 + dt
        if t0.dayofweek == 4 and t0.hour >= 19:      # Friday close -> Sunday open
            continue
        if t0.dayofweek in (5, 6):
            continue
        if 20 <= t0.hour <= 23 and dt <= pd.Timedelta(hours=3):   # daily rollover break
            continue
        rows.append((t0, t1, dt))
    return {
        "first": str(idx[0]) if len(idx) else None,
        "last": str(idx[-1]) if len(idx) else None,
        "minutes": int(len(idx)),
        "trading_days": int(pd.Index(idx.normalize()).nunique()),
        "unexpected_gaps": len(rows),
        "largest_gaps": [(str(a), str(b), str(c)) for a, b, c in sorted(rows, key=lambda r: -r[2])[:10]],
        "spread_present": bool(m1["spread"].notna().any()),
        "median_spread": float(m1["spread"].median()) if m1["spread"].notna().any() else None,
    }


def synthetic_m1(days: int = 60, seed: int = 7, start: str = "2024-01-01", price: float = 2050.0) -> pd.DataFrame:
    """SYNTHETIC random-walk gold-like data FOR MECHANICS TESTS ONLY. Never use for performance claims."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=days * 1440, freq="1min", tz="UTC")
    keep = ~((idx.dayofweek == 5) | ((idx.dayofweek == 6) & (idx.hour < 23)) | ((idx.dayofweek == 4) & (idx.hour >= 21)))
    idx = idx[keep]
    vol = 0.25 * (1 + 0.8 * np.sin(np.arange(len(idx)) / 2000.0) ** 2)
    drift = 0.004 * np.sin(np.arange(len(idx)) / 9000.0)
    ret = rng.standard_normal(len(idx)) * vol + drift
    close = price + np.cumsum(ret)
    open_ = np.concatenate([[price], close[:-1]])
    wick = np.abs(rng.standard_normal((2, len(idx)))) * vol * 0.6
    high = np.maximum(open_, close) + wick[0]
    low = np.minimum(open_, close) - wick[1]
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "spread": 0.15}, index=idx)
