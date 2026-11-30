"""Command line for the XAUUSD adaptive-strategy research harness.

Examples (run from the repository root):
  python3 -m research.xau_adaptive.cli prepare --input ticks.csv --server-tz mt-ny-close --out data/xau_m1.pkl
  python3 -m research.xau_adaptive.cli matrix  --m1 data/xau_m1.pkl [--dxy data/dxy_m1.pkl] --out research/xau_adaptive/results
  python3 -m research.xau_adaptive.cli ablate  --m1 data/xau_m1.pkl --preset intraday --tf 15min
  python3 -m research.xau_adaptive.cli improve --m1 data/xau_m1.pkl --preset intraday --tf 15min
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

from . import data as D
from . import engine as E
from . import report as R


def _load(args):
    m1 = D.load_m1(args.m1, getattr(args, "server_tz", "utc"))
    dxy = D.load_m1(args.dxy, getattr(args, "server_tz", "utc")) if getattr(args, "dxy", None) else None
    return m1, dxy


def _cfg(preset, tf, dxy, **kw):
    return E.make_config(preset, tf, use_dxy=dxy is not None, **kw)


def cmd_prepare(a):
    m1 = D.load_m1(a.input, a.server_tz, a.point)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    m1.to_pickle(a.out)
    print(json.dumps(D.gap_report(m1), indent=2, default=str))


def cmd_backtest(a):
    m1, dxy = _load(a)
    res = E.run(m1, _cfg(a.preset, a.tf, dxy), dxy)
    out = R.split_metrics(res)
    out["notes"] = res.notes
    print(json.dumps(out, indent=2, default=str))


def cmd_matrix(a):
    m1, dxy = _load(a)
    outdir = Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    summary = {"data": D.gap_report(m1), "dxy_supplied": dxy is not None, "runs": {}}
    rows = []
    for preset, tfs in E.PRESET_TIMEFRAMES.items():
        for tf in tfs:
            res = E.run(m1, _cfg(preset, tf, dxy), dxy)
            sm = R.split_metrics(res)
            sm["notes"] = res.notes
            summary["runs"][f"{preset}@{tf}"] = sm
            for part in ("dev", "val", "oos"):
                rows.append((f"{preset}@{tf} [{part}]", sm[part]))
            print(f"done {preset}@{tf}: {sm['all']['setups']} setups", file=sys.stderr)
    (outdir / "matrix.json").write_text(json.dumps(summary, indent=2, default=str))
    (outdir / "matrix.md").write_text(R.markdown_table(rows))
    print(R.markdown_table(rows))


ABLATIONS = {
    "baseline": {},
    "no_htf": {"use_htf": False},
    "no_vol_gate": {"use_vol": False},
    "no_ema_regime": {"use_ema_trend": False},
    "no_dxy": {"use_dxy": False},
}


def cmd_ablate(a):
    """Filter-contribution study. Reports dev and validation ONLY - OOS stays untouched."""
    m1, dxy = _load(a)
    rows = []
    for name, kw in ABLATIONS.items():
        if name == "no_dxy" and dxy is None:
            continue
        cfg = _cfg(a.preset, a.tf, dxy)
        cfg = replace(cfg, **kw)
        sm = R.split_metrics(E.run(m1, cfg, dxy))
        rows += [(f"{name} [dev]", sm["dev"]), (f"{name} [val]", sm["val"])]
    print(R.markdown_table(rows))


GRID = {
    "entry_mode": ["market", "limit"],
    "sl_mode": ["atr", "structure"],
    "require_rejection": [False, True],
    "tp1_r": [1.0, 1.5],
}


def cmd_improve(a):
    """Select on DEV, confirm on VALIDATION, then report OOS exactly once for the single winner.
    A candidate must have >= 100 dev setups, positive dev expectancy, and positive val expectancy."""
    m1, dxy = _load(a)
    base = _cfg(a.preset, a.tf, dxy)
    cands = []
    keys = list(GRID)
    for combo in itertools.product(*(GRID[k] for k in keys)):
        kw = dict(zip(keys, combo))
        res = E.run(m1, replace(base, **kw), dxy)
        sm = R.split_metrics(res)
        cands.append((kw, sm))
        print(json.dumps({"params": kw, "dev": sm["dev"], "val": sm["val"]}, default=str), file=sys.stderr)
    ok = [(kw, sm) for kw, sm in cands
          if sm["dev"]["setups"] >= R.MIN_SETUPS_OK and (sm["dev"]["expectancy_r"] or 0) > 0
          and (sm["val"]["expectancy_r"] or 0) > 0]
    if not ok:
        print("No candidate passed dev+validation gates; OOS NOT evaluated. Keep the baseline.")
        return
    kw, sm = max(ok, key=lambda x: x[1]["dev"]["expectancy_r"])
    print(json.dumps({"selected": kw, "dev": sm["dev"], "val": sm["val"], "oos_once": sm["oos"]},
                     indent=2, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="xau_adaptive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--input", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--server-tz", default="utc", help="utc | mt-ny-close | +2 | IANA zone")
    p.add_argument("--point", type=float, default=0.01, help="price per MT5 spread point")
    p.set_defaults(fn=cmd_prepare)
    for name, fn in (("backtest", cmd_backtest), ("matrix", cmd_matrix), ("ablate", cmd_ablate),
                     ("improve", cmd_improve)):
        p = sub.add_parser(name)
        p.add_argument("--m1", required=True)
        p.add_argument("--dxy")
        p.add_argument("--server-tz", default="utc")
        if name in ("backtest", "ablate", "improve"):
            p.add_argument("--preset", choices=list(E.PRESETS), required=True)
            p.add_argument("--tf", required=True)
        if name == "matrix":
            p.add_argument("--out", default="research/xau_adaptive/results")
        p.set_defaults(fn=fn)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
