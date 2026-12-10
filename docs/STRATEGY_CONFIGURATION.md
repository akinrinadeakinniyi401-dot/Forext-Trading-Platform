# Strategy configuration

## Principles
* Each strategy is its own module in `app/strategies/` implementing `Strategy.decide(ctx, params) -> Decision` (entries + management actions).
* Strategies see **closed candles only** (the forming candle is dropped) from the broker's own terminal, plus bid/ask and the broker symbol specification.
* Strategies propose; the **risk engine decides**. Every entry is sized (`app/risk/sizing.py`) and validated (`app/risk/engine.py`) on the backend.
* Strategy names are not specifications and nothing here claims profitability. Backtest, then demo-test, before any live use.

## Registry fields
Each strategy defines: unique id, name, description, version, supported platforms/timeframes/instruments, entry conditions, exit conditions, stop-loss rules, take-profit
rules, sizing/limit notes, max orders, `status` (`DRAFT|TESTING|ACTIVE|DISABLED`) and `backtest_status` (`NOT_RUN|PASSED|FAILED`). Code defaults are copied into the database tables
`strategies` / `strategy_versions` on first start; **the administrator's status and backtest flags in the database are never overwritten by a deploy**.
Add a new strategy: create a module with a `Strategy` subclass and add it to `STRATEGIES` in `app/strategies/registry.py` (or call `register()`).

## Gating
| Mode | Allowed strategies |
|---|---|
| Demo | `DRAFT`, `TESTING`, `ACTIVE` (not `DISABLED`) |
| Live | `ACTIVE` **and** backtest `PASSED` only |
| Automatic selection | never uses `DRAFT` strategies |
`/strategies` cycles a strategy's status and backtest flag. A strategy with undefined owner-specification items **cannot** be set `ACTIVE`.

## Included strategies (defaults are configurable)
**A. Momentum Scalping — `DRAFT`.** HTF EMA bias; impulse candle (body ≥ k·ATR and body ratio); EMA fast/slow alignment; RSI and MACD confirmation; spread ≤ fraction of ATR.
Entry modes (independent): `SIMULTANEOUS` (n orders at once), `SEQUENTIAL` (one per new impulse bar, up to `max_entries`), `PYRAMID` (add after a favourable move of `pyramid_step_atr·ATR`).
Fixed Stop Loss at first entry (`sl_atr_mult·ATR`), shared by the basket and never loosened. Basket management in R multiples of total initial risk: at `basket_trigger_r` stops move to lock
`basket_lock_r`; basket closes at `basket_target_r`; exits on opposite impulse or EMA cross. Needs a hedging account.

**B. Trend Following — `TESTING`.** HTF close vs HTF EMA + market-structure agreement, ADX minimum, pullback to fast EMA then close back in trend direction, RSI window, MACD histogram rising. SL beyond pullback swing / ATR multiple, TP `rr·risk`, break-even at 1R, exit on slow-EMA break. One position per symbol.

**C. Breakout — `TESTING`.** Consolidation (range ≤ `max_range_atr·ATR`), close beyond range + buffer, body ≥ `min_body_atr·ATR`, close in outer part of candle, tick-volume filter (false-breakout filters). SL at the range midpoint clamped to `[sl_atr_min, sl_atr_cap]·ATR`, two staged targets (`rr1`, `rr2`), break-even at 1R.

**D. Retest — `TESTING`.** Level = extreme of the prior `level_bars`; breakout close beyond level + buffer; the setup is invalidated if price closes back through the level; entry on the first retest within `[min,max]` bars that touches the level (tolerance) and rejects (wick ratio, close in trade direction). One trade per breakout event (idempotency tag = breakout bar).

**Automatic Strategy Selection.** Evaluates the enabled, non-draft strategies; priority Retest › Breakout › Momentum › Trend; returns **NO TRADE** when nothing qualifies, when signals conflict in direction, or when a position already exists on the symbol (existing positions are still managed by the strategy that opened them). It respects the user's instruments, enabled strategies and risk settings and never changes them.

## Owner-provided strategy: what you must define (Momentum Scalping is DRAFT until you do)
Your description (multiple entries during directional movement, fixed Stop Loss, indicator confirmation, profit management around a retest) leaves these undefined. They are **not invented** — the
module runs on documented defaults for demo experiments only. Fill in `OWNER_SPEC` in `app/strategies/momentum.py` (and adjust `default_params`) with:
1. Exact indicators and settings. 2. Higher-timeframe bias. 3. Impulsive-movement formula. 4. First-entry conditions. 5. Additional-entry conditions. 6. Maximum number of entries.
7. Minimum distance between entries. 8. Fixed Stop Loss calculation. 9. Meaning of the "50% profit target" (50% of what? partial close? of basket? of risk?). 10. Retest conditions.
11. Basket profit calculation. 12. Emergency exit conditions.
Then: update the module, run the unit tests and a backtest (`scripts/backtest.py`), demo-test, and only then set status `ACTIVE` / backtest `PASSED` in `/strategies`. `docs`/tests list the pending items automatically (`spec["owner_spec_items_pending"]`).

## Instruments
Users pick from what **their** terminal reports as tradable (`account_instruments`: broker symbol, contract size, min/max/step lot, tick size/value, stop level, margin, trade permission). Broker suffix/prefix
variants are mapped to canonical names (`app/brokers/symbols.py`). Different strategy per instrument on one account is stored in `user_strategy_configs`; an instrument can be paused without touching the account.

## Position sizing & risk (all enforced on the backend)
Modes: fixed lot, percentage of **equity**, automatic (policy: min of risk-based size, remaining exposure budget, 30 % of free margin). Volumes always round **down** to the lot step and are refused if
the broker minimum would exceed the risk budget. Limits: per-trade risk, total open risk, max positions, max orders per instrument, daily loss, drawdown, spread, slippage (order deviation), free-margin buffer, total lots,
mandatory Stop Loss on the correct side and beyond the broker stop level. Breaching daily-loss or drawdown limits auto-suspends the account. In-flight (queued/dispatched) orders count towards exposure.

## Backtesting
`python scripts/backtest.py --strategy trend_following --csv m15.csv --htf-csv h1.csv --htf H1 --tf M15 --tick-size ... --tick-value ...`
CSV columns: `time,open,high,low,close,volume,spread`. Export from the broker terminal for that broker's spreads. The engine fills at the next bar open ± half the spread, assumes SL before TP inside one bar, and charges commission. It is a research aid, not a forecast.
