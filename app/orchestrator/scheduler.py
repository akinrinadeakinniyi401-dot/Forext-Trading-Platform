"""Strategy scheduling. Three phases keep SQLite transactions short:
1. read-only snapshot  2. pure computation (no DB)  3. short write transaction that queues commands."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.market_cache import MarketCache, cache as default_cache
from app.core.config import get_settings
from app.core.settings_store import get_setting
from app.database.models import (AccountInstrument, OpenPosition, RiskConfig, TradeCommand, TradingAccount, User,
                                 UserStrategyConfig)
from app.execution import service as execution
from app.monitoring.events import log_event
from app.notifications.service import notify
from app.risk.engine import AccountState, account_breaches, check_entry
from app.risk.sizing import RiskParams, position_size
from app.strategies.base import (Decision, EntryIntent, MarketContext, PositionView, SymbolSpec, position_risk_money)
from app.strategies.registry import STRATEGIES, status_map, usable
from app.strategies.selector import AUTO_ID, select_and_decide
from app.subscriptions.service import entitlement

MAX_TICK_STALE = 300  # seconds without any price change => treat market as closed/inactive


@dataclass
class SymbolPlan:
    broker_symbol: str
    strategy_id: str
    timeframe: str
    params: dict
    spec: SymbolSpec
    allowed_ids: list[str]


@dataclass
class AccountSnap:
    account_id: str
    margin_mode: str
    equity: float
    balance: float
    free_margin: float
    risk: RiskParams
    day_start_equity: Optional[float]
    peak_equity: Optional[float]
    positions: list[tuple[str, PositionView]]
    pending_opens: list[tuple[str, str, float, float, float]]   # symbol, direction, volume, sl, price
    configs: list[SymbolPlan]
    allow_entries: bool
    gate_reason: str
    allow_manage: bool
    slippage: int = 10


# ------------------------------------------------------------------------------ phase 1
def build_snapshots(s: Session) -> list[AccountSnap]:
    live = get_settings().is_live
    smap = status_map(s)
    policy = get_setting(s, "expiry_policy", "STOP_NEW_ONLY")
    out: list[AccountSnap] = []
    for acct in s.scalars(select(TradingAccount).where(TradingAccount.status == "ACTIVE")):
        if acct.equity is None:
            continue
        risk_row = s.scalar(select(RiskConfig).where(RiskConfig.account_id == acct.id))
        if risk_row is None:
            continue
        entitled, _ = entitlement(s, acct.user_id)
        allow_entries, why = execution.can_open_new(s, acct)
        allow_manage = entitled or policy == "STOP_NEW_ONLY"
        positions = []
        for p in s.scalars(select(OpenPosition).where(OpenPosition.account_id == acct.id)):
            positions.append((p.symbol, PositionView(ticket=p.ticket, direction=p.direction, volume=p.volume,
                                                     open_price=p.open_price, sl=p.sl or 0.0, tp=p.tp or 0.0,
                                                     profit=p.profit + p.swap + p.commission, strategy_id=p.strategy_id,
                                                     open_time=int(p.open_time.timestamp()) if p.open_time else 0)))
        pend = [(c.symbol, c.direction, c.volume or 0.0, c.sl or 0.0, float((c.payload or {}).get("ref_price", 0.0))) for c in s.scalars(
            select(TradeCommand).where(TradeCommand.account_id == acct.id, TradeCommand.kind == "OPEN",
                                       TradeCommand.status.in_(("QUEUED", "DISPATCHED", "UNKNOWN"))))]
        specs = {r.broker_symbol: r.spec for r in s.scalars(select(AccountInstrument).where(AccountInstrument.account_id == acct.id))}
        configs = []
        for cfg in s.scalars(select(UserStrategyConfig).where(UserStrategyConfig.account_id == acct.id,
                                                              UserStrategyConfig.enabled.is_(True))):
            if cfg.broker_symbol not in specs:
                continue
            if cfg.strategy_id == AUTO_ID:
                ids = [i for i in STRATEGIES if usable(*smap.get(i, ("DRAFT", "NOT_RUN")), live)[0]
                       and smap.get(i, ("DRAFT", "NOT_RUN"))[0] != "DRAFT"]   # AUTO uses validated strategies only
            elif cfg.strategy_id in STRATEGIES and usable(*smap.get(cfg.strategy_id, ("DRAFT", "NOT_RUN")), live)[0]:
                ids = [cfg.strategy_id]
            else:
                ids = []
            configs.append(SymbolPlan(cfg.broker_symbol, cfg.strategy_id, cfg.timeframe, cfg.params or {},
                                      SymbolSpec.from_dict(cfg.broker_symbol, specs[cfg.broker_symbol]), ids))
        out.append(AccountSnap(acct.id, acct.margin_mode, acct.equity, acct.balance or acct.equity, acct.margin_free or 0.0,
                               RiskParams.from_row(risk_row), risk_row.day_start_equity, risk_row.peak_equity, positions,
                               pend, configs, allow_entries, why, allow_manage, risk_row.max_slippage_points))
    return out


# ------------------------------------------------------------------------------ phase 2
def evaluate_all(snaps: list[AccountSnap], mcache: MarketCache = default_cache, log: Optional[list] = None) -> list[dict]:
    plans: list[dict] = []
    for snap in snaps:
        try:
            plans += evaluate_account(snap, mcache, log)
        except Exception as exc:  # noqa: BLE001  one account's failure must not affect others
            if log is not None:
                log.append(("ERROR", snap.account_id, f"evaluation failed: {type(exc).__name__}"))
    return plans


def _spec_positions(snap: AccountSnap) -> list[tuple[str, PositionView, float]]:
    cfg_specs = {c.broker_symbol: c.spec for c in snap.configs}
    rows = []
    for sym, pv in snap.positions:
        spec = cfg_specs.get(sym)
        rows.append((sym, pv, position_risk_money(pv, spec) if spec else 0.0))
    for sym, direction, vol, sl, price in snap.pending_opens:   # in-flight orders count as exposure
        spec = cfg_specs.get(sym)
        pv = PositionView(ticket="pending", direction=direction or "BUY", volume=vol, open_price=price, sl=sl, tp=0.0)
        rows.append((sym, pv, position_risk_money(pv, spec) if spec and price else 0.0))
    return rows


def evaluate_account(snap: AccountSnap, mcache: MarketCache, log: Optional[list] = None) -> list[dict]:
    plans: list[dict] = []
    max_age = get_settings().market_data_max_age_seconds
    state = AccountState(equity=snap.equity, balance=snap.balance, free_margin=snap.free_margin,
                         margin_mode=snap.margin_mode, positions=_spec_positions(snap),
                         day_start_equity=snap.day_start_equity, peak_equity=snap.peak_equity)
    breaches = account_breaches(state, snap.risk)
    if breaches:
        plans.append({"type": "suspend", "account_id": snap.account_id, "reason": "; ".join(breaches)})
    entries_ok = snap.allow_entries and not breaches
    for plan in snap.configs:
        strategy_ids = plan.allowed_ids
        tick = mcache.get_tick(snap.account_id, plan.broker_symbol, max_age)
        if tick is None or tick.ask <= 0 or tick.bid <= 0:
            continue
        market_active = (time.time() - tick.changed) <= MAX_TICK_STALE
        strat_objs = [STRATEGIES[i] for i in strategy_ids]
        need_tfs: set[str] = {plan.timeframe}
        for st in strat_objs:
            need_tfs.update(st.required_timeframes(plan.timeframe, st.merged_params(plan.params)))
        candles = {}
        for tf in need_tfs:
            df = mcache.get_bars(snap.account_id, plan.broker_symbol, tf, max_age)
            if df is not None:
                candles[tf] = df
        if plan.timeframe not in candles:
            continue
        sym_positions = [pv for sym, pv in snap.positions if sym == plan.broker_symbol]
        # positions opened manually/unknown strategy are never touched by strategies
        ctx = MarketContext(symbol=plan.broker_symbol, spec=plan.spec, candles=candles, bid=tick.bid, ask=tick.ask,
                            equity=snap.equity, positions=sym_positions, margin_mode=snap.margin_mode, timeframe=plan.timeframe)
        if not strat_objs:
            continue
        try:
            if plan.strategy_id == AUTO_ID:
                dec = select_and_decide(ctx, STRATEGIES, strategy_ids, {i: plan.params for i in strategy_ids})
            else:
                dec = strat_objs[0].decide(ctx, plan.params)
        except KeyError:
            continue   # a required timeframe is not available yet
        tag = dec.tag or "x"
        if snap.allow_manage:
            for a in dec.actions:
                if a.kind == "CLOSE":
                    plans.append({"type": "close", "account_id": snap.account_id, "ticket": a.ticket,
                                  "key": f"M:{snap.account_id}:{a.ticket}:CLOSE:{tag}", "strategy_id": dec.strategy_id})
                elif a.kind == "MODIFY":
                    plans.append({"type": "modify", "account_id": snap.account_id, "ticket": a.ticket, "symbol": plan.broker_symbol,
                                  "sl": a.new_sl, "tp": a.new_tp, "key": f"M:{snap.account_id}:{a.ticket}:MOD:{tag}:{a.new_sl}",
                                  "strategy_id": dec.strategy_id})
                elif a.kind == "PARTIAL_CLOSE":
                    plans.append({"type": "close", "account_id": snap.account_id, "ticket": a.ticket, "volume": a.fraction,
                                  "key": f"M:{snap.account_id}:{a.ticket}:PART:{tag}", "strategy_id": dec.strategy_id})
        if not (entries_ok and market_active):
            continue
        spread = ctx.spread_points
        for intent in dec.entries:
            entry_price = tick.ask if intent.direction == "BUY" else tick.bid
            size = position_size(snap.risk, snap.equity, entry_price, intent.sl, plan.spec, snap.free_margin, state.total_lots)
            if not size.ok:
                if log is not None:
                    log.append(("INFO", snap.account_id, f"{plan.broker_symbol}: sizing rejected: {size.reason}"))
                continue
            verdict = check_entry(state, snap.risk, plan.spec, plan.broker_symbol, intent, entry_price, size.volume, spread)
            if not verdict.ok:
                if log is not None:
                    log.append(("INFO", snap.account_id, f"{plan.broker_symbol}: risk rejected: {'; '.join(verdict.reasons)}"))
                continue
            plans.append({"type": "open", "account_id": snap.account_id, "symbol": plan.broker_symbol, "intent": intent,
                          "volume": size.volume, "strategy_id": dec.strategy_id, "slippage": snap.slippage, "ref_price": entry_price,
                          "key": f"E:{snap.account_id}:{dec.strategy_id}:{plan.broker_symbol}:{tag}:{intent.entry_index}"})
            # account for this order in later checks within the same cycle
            state.positions.append((plan.broker_symbol, PositionView("planned", intent.direction, size.volume, entry_price,
                                                                     intent.sl, intent.tp), size.volume * (abs(entry_price - intent.sl) / plan.spec.tick_size * plan.spec.tick_value if plan.spec.tick_size else 0)))
            state.free_margin -= plan.spec.margin_per_lot * size.volume
    return plans


# ------------------------------------------------------------------------------ phase 3
def apply_plans(s: Session, plans: list[dict]) -> dict[str, int]:
    stats = {"opened": 0, "modified": 0, "closed": 0, "suspended": 0, "skipped": 0}
    for pl in plans:
        acct = s.get(TradingAccount, pl["account_id"])
        if acct is None:
            continue
        t = pl["type"]
        if t == "suspend":
            if acct.trading_status == "ACTIVE":
                acct.trading_status, acct.suspend_reason = "SUSPENDED", pl["reason"][:255]
                user = s.get(User, acct.user_id)
                notify(s, user.telegram_id, f"TRADING SUSPENDED\n\nAccount {acct.login_masked}: {pl['reason']}.\n"
                                            f"No new trades will be opened. Existing positions keep their Stop Loss.")
                log_event(s, "risk", f"Auto-suspended: {pl['reason']}", level="WARN", account_id=acct.id)
                stats["suspended"] += 1
        elif t == "open":
            cmd, msg = execution.queue_open(s, acct, pl["symbol"], pl["intent"], pl["volume"], pl["strategy_id"], pl["key"],
                                            slippage_points=pl["slippage"], ref_price=pl.get("ref_price", 0.0))
            stats["opened" if cmd and msg == "queued" else "skipped"] += 1
        elif t == "modify":
            cmd, msg = execution.queue_modify(s, acct, pl["ticket"], pl["symbol"], pl["sl"], pl.get("tp"), pl["key"], pl["strategy_id"])
            stats["modified" if cmd and msg == "queued" else "skipped"] += 1
        elif t == "close":
            cmd, msg = execution.queue_close(s, acct, pl["ticket"], pl["key"], pl.get("volume"), pl["strategy_id"])
            stats["closed" if cmd and msg == "queued" else "skipped"] += 1
    return stats
