# XAUUSD Adaptive Strategy: research harness and audit

This folder holds a Python reproduction of `strategies/XAUUSD_Adaptive_Strategy.pine`, a test suite for its trade mechanics, and the commands to run the full study.

**Status (2026-11-30): no performance claims yet.**
- Phases 2–4 (historical results, improvements, the comparison with ROOM 3 / ROOM 5) have **not** been run. The PU Prime XAUUSD tick data and the ROOM 3 SNIPER GRADED / ROOM 5 MANAGED candidates were not available in this session.
- The session could not reach any market-data host, and could not attach the other private repositories.
- Every number produced so far comes from **synthetic random-walk data** used only to test mechanics.

## What is verified vs. not

| Item | Status | Evidence |
|---|---|---|
| Pine syntax (structure) | Parsed OK by `pynescript` 0.3.0 (v5 grammar parser; it does catch an injected syntax error) | `parse()` smoke check |
| Pine compile / type-check in TradingView | **NOT VERIFIED**: no TradingView access | — |
| Harness: SL/TP1 anchored to the actual fill (incl. gaps, spread) | Verified in harness | `FillAnchoring` tests |
| Harness: 50% TP1 scale-out, BE runner, ATR trail ratchet | Verified in harness | `ScaleOut` tests |
| Harness: same-bar TP1→SL reversal hits the ORIGINAL stop (Pine moves the stop only at bar close) | Verified in harness | `test_same_bar_tp1_then_sl_keeps_initial_runner_stop` |
| Cost-aware sizing: a full stop loses ≈ 1.00R including commission + slippage | Verified in harness (−1.00R ±0.03) | `CostAwareSizing` |
| Daily −3% circuit breaker blocks the rest of the UTC day and resets next day | Verified in harness | `CircuitBreaker` |
| 20:30 UTC auto-close; Swing holds overnight | Verified in harness | `EndOfDay` |
| Missing or stale DXY blocks entries | Verified in harness | `DxyFreshness` |
| HTF auto-selection table and last-completed-bar alignment | Verified in harness | `HtfSelection` |
| No lookahead: signals unchanged when future data is deleted | Verified in harness (scalp 5m, intraday 15m, swing 1h) | `NoLookahead` |
| Pine ↔ harness bar-for-bar equivalence | **NOT VERIFIED**: needs a TradingView List-of-Trades export to diff against | — |
| Any profitability / win-rate claim | **NONE MADE** | — |

## Phase 1 audit: issues found and fixed in the Pine script

1. **HTF lookahead/consistency.** `request.security(expr[1], lookahead_off)` lags one extra HTF bar on historical bars but not on realtime bars, so the backtest would not match live trading. Changed to the documented non-repainting form `expr[1]` + `lookahead_on`, which returns the last completed HTF bar in both cases. This departs from the original brief on purpose.
2. **HTF auto-selection.** Monthly charts could request a *lower* timeframe (W). The ladder is now preset HTF → D → W → M, and a warning shows on the dashboard when the HTF is stepped up.
3. **Stale DXY could pass the filter.** `request.security` forward-fills the last DXY value through gaps. The script now fetches the DXY bar time and blocks entries when it is older than `DXY Max Staleness` bars. A missing symbol was already blocked; that is kept.
4. **SL/TP1 were anchored to the signal-bar close, not the fill.** The signal-bar exits now use `loss=`/`profit=` in ticks, which TradingView measures from the actual entry fill. From the next bar on, absolute levels are re-anchored to `strategy.position_avg_price`. The stop distance is rounded to whole ticks so both forms agree.
5. **Commission scale was 100× too high for CFD symbols.** On XAUUSD CFDs (PU Prime, OANDA) one unit is one ounce. `cash_per_contract = 3.5` therefore charged $3.50 per *ounce*. It is now `0.035` per ounce, i.e. $3.50 per 100-oz lot per side. The dashboard warns when `syminfo.pointvalue != 1` (for example futures), where this must be revisited.
6. **Sizing ignored costs.** A full stop cost more than 1R. Sizing now divides the risk cash by `stop distance + exit slippage + round-trip commission` (inputs mirror the strategy properties). The spread is deliberately *not* in this term: the stop is anchored to the ask fill, so the spread changes how often the stop is hit, not how much a hit costs. The harness test showed adding the spread under-sized positions (−0.90R per stop).
7. **Webhook quantities.** On a stop-out, both exit legs sent `close` with the *full* quantity, which would make a bridge double-close. Each leg now reports its own quantity.

**Known limitations, not fixable in Pine:**
- Intrabar order resolution on TradingView uses the bar-path heuristic unless the Bar Magnifier (Premium) is on.
- TradingView backtests on BID data with no spread. The harness models spread explicitly, so its results will be *worse* than the TradingView Strategy Tester for longs. That is expected.

## Harness execution model

See the docstring in `engine.py`. In short:
- Decisions happen at chart-bar close; entries fill at the next open (longs at the ask).
- SL and TP1 come from the actual fill.
- Exits are resolved on 1-minute sub-bars with TradingView's path rule.
- The runner stop moves only at bar close.
- Commission is per ounce per side; slippage applies to market and stop fills.
- The spread comes from the data (tick bid/ask or the MT5 bar spread), or `spread_fallback` if absent.

**Metrics are setup-level.** One entry is one setup, however many exit legs it has.
- *Win* = the whole setup's net P&L is above 0, after all costs.
- *Initial SL* = the full position stopped at the original stop before TP1.
- Partial exits are never counted as separate wins.

**Splits.** Dev 60% / validation 20% / out-of-sample 20%, by calendar time.
- Samples under 100 setups are flagged `LOW`; under 30, `INSUFFICIENT`.
- `ablate` reports dev and validation only.
- `improve` selects on dev, requires positive validation expectancy, and only then prints out-of-sample results, once, for the single selected candidate.

## Reproducible commands (from the repository root)

```bash
python3 -m unittest discover -s research/xau_adaptive/tests -t . -v
```

```bash
python3 -m research.xau_adaptive.cli prepare --input /path/to/puprime_xauusd_ticks.csv --server-tz mt-ny-close --out data/xau_m1.pkl
```

```bash
python3 -m research.xau_adaptive.cli prepare --input /path/to/dxy_m1.csv --server-tz utc --out data/dxy_m1.pkl
```

```bash
python3 -m research.xau_adaptive.cli matrix --m1 data/xau_m1.pkl --dxy data/dxy_m1.pkl --out research/xau_adaptive/results
```

```bash
python3 -m research.xau_adaptive.cli ablate --m1 data/xau_m1.pkl --dxy data/dxy_m1.pkl --preset intraday --tf 15min
```

```bash
python3 -m research.xau_adaptive.cli improve --m1 data/xau_m1.pkl --dxy data/dxy_m1.pkl --preset intraday --tf 15min
```

**Notes on the commands:**
- `prepare` prints a data-quality report: span, trading days, unexpected gaps and median spread.
- `--server-tz mt-ny-close` assumes PU Prime's MT server runs at GMT+2/+3 (New York close). **Confirm this against your account** before trusting session-based results.
- `data/` is git-ignored, so raw broker data is never committed.
- Requires Python 3.10+ with `pandas` and `numpy`.

## Phase 3 candidates prepared (harness only; not in Pine until data supports them)

| Flag | Idea | Brief item it addresses |
|---|---|---|
| `entry_mode="limit"` | Limit `limit_atr`×ATR better than the signal close, valid `limit_bars` bars | Earlier entries nearer extremes |
| `sl_mode="structure"` | Stop beyond the recent swing ± buffer, clamped to 0.6–2.0 ATR | Tight but technically justified stops |
| `require_rejection` | Pullback bar must close in the outer 40% of its range | Fewer initial stop-outs |
| `use_htf` / `use_vol` / `use_ema_trend` / `use_dxy` = False | Ablations | Does each filter earn its place? |

None of these are claimed to help. Each is kept or removed based on `ablate` / `improve` output.

## Changelog

### Strategy 1.1 (2026-11-30)
Phase 1 fixes 1–7 above. Inputs added:
- DXY Max Staleness
- Sizing: Commission per Lot per Side
- Sizing: Units per Lot
- Sizing: Slippage

The dashboard also gained a Warnings row. Entry logic and presets are unchanged.

### Research harness 0.1 (2026-11-30)
- Python reproduction of the strategy
- Tick and MT5 loaders with server-time conversion
- Setup-level metrics and chronological splits
- `matrix` / `ablate` / `improve` commands
- 16 mechanics tests
