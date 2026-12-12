"""User-facing screens and actions. Every function is synchronous, takes a DB session and returns a Screen,
so the logic is fully testable without Telegram. Every account lookup is ownership-checked."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.accounts import service as accounts
from app.bot import texts
from app.bot.ui import B, Screen, back, clear_state, rows, set_state, sym_hash
from app.brokers.registry import list_brokers
from app.core.config import get_settings
from app.core.settings_store import get_setting, is_trading_halted
from app.database.models import (AccountInstrument, Broker, OpenPosition, PendingConnection, RiskConfig, TradeHistory,
                                 TradingAccount, User, UserStrategyConfig)
from app.database.session import utcnow
from app.execution import service as execution
from app.strategies.registry import STRATEGIES, status_map, usable
from app.strategies.selector import AUTO_ID
from app.subscriptions import requests as subreq
from app.subscriptions import service as subs
from app.vps_manager import service as vps

CODES = {AUTO_ID: "a", "momentum_scalping": "m", "trend_following": "t", "breakout_trading": "b", "retest_trading": "r"}
DECODE = {v: k for k, v in CODES.items()}
TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1", "H4"]
CATEGORIES = ["FOREX", "METALS", "INDICES", "SYNTHETIC", "CRYPTO", "ENERGY", "OTHER"]

RISK_FIELDS = {  # code: (attribute, label, kind, min, max)
    "lot": ("fixed_lot", "Fixed lot size", float, 0.01, 100), "rp": ("risk_percent", "Risk per trade % (percent mode)", float, 0.05, 10),
    "ar": ("auto_risk_percent", "Auto-mode risk %", float, 0.05, 5), "mr": ("max_risk_per_trade_pct", "Max risk per trade %", float, 0.1, 10),
    "mt": ("max_total_open_risk_pct", "Max total open risk %", float, 0.1, 30), "mp": ("max_positions", "Max simultaneous positions", int, 1, 50),
    "mo": ("max_orders_per_symbol", "Max orders per instrument", int, 1, 20), "dl": ("max_daily_loss_pct", "Max daily loss %", float, 0.5, 50),
    "dd": ("max_drawdown_pct", "Max account drawdown %", float, 1, 90), "sp": ("max_spread_points", "Max spread (points)", float, 1, 5000),
    "sl": ("max_slippage_points", "Max slippage (points)", int, 0, 500), "fm": ("min_free_margin_pct", "Min free margin % of equity", float, 0, 100),
    "ml": ("max_total_lots", "Max total exposure (lots)", float, 0.01, 1000),
}


def _label(s: Session, a: TradingAccount) -> str:
    broker = s.get(Broker, a.broker_id)
    return f"{a.platform} · {broker.name} · {a.login_masked}"


def _acct(s: Session, user: User, account_id: str) -> Optional[TradingAccount]:
    return accounts.get_account_for_user(s, user, account_id)


def _money(v, ccy="") -> str:
    return "n/a" if v is None else f"{v:,.2f} {ccy or ''}".strip()


def _no_account() -> Screen:
    return "That account was not found.", rows(back())


# ------------------------------------------------------------------------------ main menu
def main_menu(s: Session, user: User) -> Screen:
    is_admin = bool(user.telegram_id) and user.telegram_id == get_settings().admin_telegram_id
    admin_row = []
    if is_admin:
        n = len(subreq.pending_requests(s))
        admin_row = [[B("🛠 Admin Panel", "adm:home")], [B(f"Subscription Requests ({n})", "adm:reqs")]]
    return texts.WELCOME, rows(*admin_row,
        [B("Connect Trading Account", "lnk:new")], [B("My Trading Accounts", "menu:accts")],
        [B("Trading Dashboard", "pick:acc:open")], [B("Select Trading Strategy", "pick:ins:menu")],
        [B("Instrument Settings", "pick:ins:menu")], [B("Risk Management", "pick:rsk:menu")],
        [B("Open Positions", "pick:pos:list")], [B("Trading History", "pick:his:list")],
        [B("Performance Statistics", "pick:sta:show")], [B("Subscription", "menu:sub")],
        [B("Help and Support", "menu:help")])


def terms_screen() -> Screen:
    mode = "LIVE" if get_settings().is_live else "DEMO/PAPER"
    return texts.TERMS.format(mode=mode), rows([B("I accept", "tos:yes"), B("Decline", "tos:no")])


def pick_account(s: Session, user: User, nxt: str) -> Screen:
    accts = accounts.user_accounts(s, user)
    if not accts:
        return "You have no connected accounts yet.", rows([B("Connect Trading Account", "lnk:new")], back())
    if len(accts) == 1 and accts[0].status != "PENDING_LINK":
        return route_callback(s, user, f"{nxt}:{accts[0].id}")
    return "Choose an account:", rows(*[[B(_label(s, a), f"{nxt}:{a.id}")] for a in accts], back())


def accounts_list(s: Session, user: User) -> Screen:
    accts = accounts.user_accounts(s, user)
    if not accts:
        return "You have no connected accounts yet.", rows([B("Connect Trading Account", "lnk:new")], back())
    lines = [f"{_label(s, a)} — {a.status}, trading {a.trading_status}" for a in accts]
    return "MY TRADING ACCOUNTS\n\n" + "\n".join(lines), rows(*[[B(_label(s, a), f"acc:open:{a.id}")] for a in accts],
                                                               [B("Connect another account", "lnk:new")], back())


# ------------------------------------------------------------------------------ linking
def link_new(s: Session, user: User) -> Screen:
    clear_state(s, user.telegram_id)
    return "Select your trading platform:", rows([B("MT5", "lnk:plat:MT5"), B("MT4", "lnk:plat:MT4")], back())


def link_platform(s: Session, user: User, platform: str) -> Screen:
    brokers = list_brokers(s, platform)
    if not brokers:
        return f"No brokers are available for {platform} yet.", rows(back("lnk:new"))
    return f"Select your broker ({platform}):", rows(*[[B(b.name, f"lnk:brk:{platform}:{b.code}")] for b in brokers], back("lnk:new"))


def link_begin(s: Session, user: User, platform: str, code: str) -> Screen:
    try:
        pending, term = accounts.begin_link(s, user, platform, code)
    except accounts.AccountError as exc:
        return str(exc), rows(back("lnk:new"))
    if term is None:
        return texts.PENDING, rows([B("Cancel request", f"lnk:cancel:{pending.id}")], back())
    return _link_prompt(s, user, pending)


def link_continue(s: Session, user: User, pending_id: str) -> Screen:
    p = s.get(PendingConnection, pending_id)
    if p is None or p.user_id != user.id or p.status != "SLOT_RESERVED":
        return "This linking request is no longer active.", rows([B("Start again", "lnk:new")], back())
    return _link_prompt(s, user, p)


def _link_prompt(s: Session, user: User, pending: PendingConnection) -> Screen:
    broker = s.get(Broker, pending.broker_id)
    set_state(s, user.telegram_id, "lnk_login", {"pending_id": pending.id})
    return (texts.LINK_INSTRUCTIONS.format(broker=broker.name, platform=pending.platform,
                                           credential_hint=broker.credential_hint or "", server_hint=broker.server_hint or ""),
            rows([B("Cancel", f"lnk:cancel:{pending.id}")]))


def link_cancel(s: Session, user: User, pending_id: str) -> Screen:
    clear_state(s, user.telegram_id)
    accounts.cancel_pending(s, user, pending_id)
    return "Linking cancelled. Nothing was saved.", rows(back())


# ------------------------------------------------------------------------------ dashboard
def dashboard(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    cfgs = list(s.scalars(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id).order_by(UserStrategyConfig.broker_symbol)))
    names = {sid: st.name for sid, st in STRATEGIES.items()}
    names[AUTO_ID] = "Automatic Selection"
    strat_lines = "\n".join(f"{c.broker_symbol}: {names.get(c.strategy_id, c.strategy_id)}{'' if c.enabled else ' (disabled)'}" for c in cfgs) or "None selected"
    risk = s.scalar(select(RiskConfig).where(RiskConfig.account_id == a.id))
    mode = {"FIXED": f"Fixed lot ({risk.fixed_lot})", "PERCENT": f"Percentage-based ({risk.risk_percent}%)",
            "AUTO": f"Automatic ({risk.auto_risk_percent}%)"}[risk.size_mode]
    halted = "\n⚠ Platform-wide trading suspension is active (no new trades)." if is_trading_halted(s) else ""
    why = f"\nReason: {a.suspend_reason}" if a.suspend_reason else ""
    text = (f"AUTOMATED TRADING DASHBOARD\n\nAccount: {_label(s, a)}\nType: {'Demo' if a.is_demo else 'Real' if a.is_demo is False else 'Verifying'}\n"
            f"Connection: {a.status}\nBalance: {_money(a.balance, a.currency)}\nEquity: {_money(a.equity, a.currency)}\n\n"
            f"Trading status: {a.trading_status}{why}{halted}\n\nSelected strategies:\n{strat_lines}\n\nRisk mode: {mode}")
    i = a.id
    return text, rows(
        [B("Start Trading", f"tr:start:{i}"), B("Pause Trading", f"tr:pause:{i}")],
        [B("My Instruments", f"ins:menu:{i}"), B("Strategy Settings", f"ins:menu:{i}")],
        [B("Risk Settings", f"rsk:menu:{i}"), B("Open Positions", f"pos:list:{i}")],
        [B("Close All Positions", f"pos:allq:{i}")], [B("Account Statistics", f"sta:show:{i}"), B("Trade History", f"his:list:{i}")],
        [B("Disconnect Account", f"acc:discq:{i}")], back())


def trading_start(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    st = get_settings()
    problems = []
    if user.tos_accepted_at is None:
        return terms_screen()
    if a.status != "ACTIVE":
        problems.append(f"the account connection is {a.status}")
    ok, _ = subs.entitlement(s, user.id)
    if not ok:
        problems.append("you do not have an active subscription")
    if not s.scalar(select(func.count()).select_from(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id, UserStrategyConfig.enabled.is_(True))):
        problems.append("no instrument has a strategy yet (open My Instruments)")
    if a.is_demo is None:
        problems.append("the account type (demo/real) is still being verified")
    elif not st.is_live and not a.is_demo:
        problems.append("the platform is in DEMO mode and only demo accounts can trade")
    if problems:
        return "Cannot start trading yet:\n• " + "\n• ".join(problems), rows([B("Account dashboard", f"acc:open:{a.id}")])
    if st.is_live and a.is_demo is False and user.live_consent_at is None:
        return ("LIVE TRADING CONSENT\n\nThis is a REAL-money account. Automated trading can lose money quickly. "
                "By continuing you explicitly authorise live automated trading on this account and accept full "
                "responsibility for the outcome."), rows([B("I consent — start live trading", f"tr:live:{a.id}")], [B("Cancel", f"acc:open:{a.id}")])
    a.trading_status, a.suspend_reason = "ACTIVE", None
    return dashboard(s, user, account_id)


def trading_live_consent(s: Session, user: User, account_id: str) -> Screen:
    if _acct(s, user, account_id) is None:
        return _no_account()
    user.live_consent_at = utcnow()
    return trading_start(s, user, account_id)


def trading_pause(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    a.trading_status = "PAUSED"
    text, kb = dashboard(s, user, account_id)
    return "Trading PAUSED. No new trades will open; existing positions are not closed (Stop Loss stays at the broker).\n\n" + text, kb


# ------------------------------------------------------------------------------ instruments & strategies
def instruments_menu(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    cfgs = list(s.scalars(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id).order_by(UserStrategyConfig.broker_symbol)))
    n_syms = s.scalar(select(func.count()).select_from(AccountInstrument).where(AccountInstrument.account_id == a.id)) or 0
    names = {sid: st.name for sid, st in STRATEGIES.items()}
    names[AUTO_ID] = "Auto"
    text = "INSTRUMENT SETTINGS\n\nEach instrument can use a different strategy. Tap an instrument to change it."
    if n_syms == 0:
        text += "\n\nYour broker's instrument list is still loading; try again in a minute."
    kb = [[B(f"{'✅' if c.enabled else '⏸'} {c.broker_symbol} · {names.get(c.strategy_id, '?')} · {c.timeframe}", f"ins:sym:{a.id}:{sym_hash(c.broker_symbol)}")] for c in cfgs]
    kb += [[B("➕ Add instrument (search)", f"ins:srch:{a.id}")], [B("Browse by category", f"ins:cats:{a.id}")],
           [B("Apply one strategy to all", f"str:all:{a.id}")], back(f"acc:open:{a.id}", "« Dashboard")]
    return text, kb


def categories(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    counts = dict(s.execute(select(AccountInstrument.category, func.count()).where(AccountInstrument.account_id == a.id).group_by(AccountInstrument.category)).all())
    kb = [[B(f"{c} ({counts[c]})", f"ins:cat:{a.id}:{c[:3]}:0")] for c in CATEGORIES if counts.get(c)]
    return "Choose a category:", kb + [back(f"ins:menu:{a.id}")]


def category_page(s: Session, user: User, account_id: str, cat3: str, page: int) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    cat = next((c for c in CATEGORIES if c[:3] == cat3), "OTHER")
    syms = list(s.scalars(select(AccountInstrument).where(AccountInstrument.account_id == a.id, AccountInstrument.category == cat).order_by(AccountInstrument.broker_symbol)))
    per = 8
    chunk = syms[page * per:(page + 1) * per]
    kb = [[B(i.broker_symbol, f"ins:sym:{a.id}:{sym_hash(i.broker_symbol)}")] for i in chunk]
    nav = []
    if page > 0:
        nav.append(B("‹ Prev", f"ins:cat:{a.id}:{cat3}:{page - 1}"))
    if (page + 1) * per < len(syms):
        nav.append(B("Next ›", f"ins:cat:{a.id}:{cat3}:{page + 1}"))
    return f"{cat} instruments ({len(syms)})", kb + ([nav] if nav else []) + [back(f"ins:cats:{a.id}")]


def search_results(s: Session, user: User, account_id: str, query: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    q = query.strip().lower()[:30]
    found = list(s.scalars(select(AccountInstrument).where(AccountInstrument.account_id == a.id, func.lower(AccountInstrument.broker_symbol).contains(q)).order_by(AccountInstrument.broker_symbol).limit(10)))
    if not found:
        return f"No instrument matching '{q}' is tradable on your account. Try another name.", rows(back(f"ins:menu:{a.id}"))
    return "Select an instrument:", [[B(i.broker_symbol, f"ins:sym:{a.id}:{sym_hash(i.broker_symbol)}")] for i in found] + [back(f"ins:menu:{a.id}")]


def _find_symbol(s: Session, a: TradingAccount, h: str) -> Optional[AccountInstrument]:
    for i in s.scalars(select(AccountInstrument).where(AccountInstrument.account_id == a.id)):
        if sym_hash(i.broker_symbol) == h:
            return i
    return None


def symbol_screen(s: Session, user: User, account_id: str, h: str) -> Screen:
    a = _acct(s, user, account_id)
    inst = _find_symbol(s, a, h) if a else None
    if a is None or inst is None:
        return _no_account()
    cfg = s.scalar(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id, UserStrategyConfig.broker_symbol == inst.broker_symbol))
    sm = status_map(s)
    live = get_settings().is_live
    kb = []
    cur = cfg.strategy_id if cfg else None
    options = [(AUTO_ID, "Automatic Strategy Selection")] + [(sid, st.name) for sid, st in STRATEGIES.items()]
    for sid, name in options:
        status, bt = sm.get(sid, ("ACTIVE", "PASSED")) if sid != AUTO_ID else ("ACTIVE", "PASSED")
        if sid != AUTO_ID and not usable(status, bt, live)[0]:
            continue
        tag = " (DRAFT, demo only)" if status == "DRAFT" and sid != AUTO_ID else ""
        kb.append([B(("● " if cur == sid else "") + name + tag, f"ins:set:{a.id}:{h}:{CODES[sid]}")])
    if cfg:
        kb.append([B(f"Timeframe: {cfg.timeframe}", f"ins:tfm:{a.id}:{h}"), B("Pause" if cfg.enabled else "Enable", f"ins:tog:{a.id}:{h}")])
        kb.append([B("Remove instrument", f"ins:rm:{a.id}:{h}")])
    kb.append(back(f"ins:menu:{a.id}"))
    txt = (f"{inst.broker_symbol}\nCategory: {inst.category}\nStrategy: {cur or 'not selected'}"
           f"{'' if cfg is None else (' · ' + cfg.timeframe + (' · ACTIVE' if cfg.enabled else ' · PAUSED'))}\n\nChoose a strategy for this instrument.")
    if a.margin_mode == "NETTING":
        txt += "\n\n⚠ Your account uses NETTING: multi-position strategies are limited to one position per instrument."
    return txt, kb


def set_strategy(s: Session, user: User, account_id: str, h: str, code: str) -> Screen:
    a = _acct(s, user, account_id)
    inst = _find_symbol(s, a, h) if a else None
    sid = DECODE.get(code)
    if a is None or inst is None or sid is None:
        return _no_account()
    if sid != AUTO_ID:
        status, bt = status_map(s).get(sid, ("DISABLED", "NOT_RUN"))
        ok, why = usable(status, bt, get_settings().is_live)
        if not ok:
            return f"This strategy cannot be used: {why}.", rows(back(f"ins:sym:{a.id}:{h}"))
        if STRATEGIES[sid].requires_hedging and a.margin_mode == "NETTING":
            return "This strategy needs a hedging account; your MT5 account is NETTING.", rows(back(f"ins:sym:{a.id}:{h}"))
    cfg = s.scalar(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id, UserStrategyConfig.broker_symbol == inst.broker_symbol))
    if cfg is None:
        s.add(UserStrategyConfig(account_id=a.id, broker_symbol=inst.broker_symbol, strategy_id=sid, timeframe="M5" if sid != "trend_following" else "M15"))
    else:
        cfg.strategy_id, cfg.params = sid, {}
    s.flush()
    return symbol_screen(s, user, account_id, h)


def _cfg(s: Session, a: TradingAccount, h: str) -> Optional[UserStrategyConfig]:
    inst = _find_symbol(s, a, h)
    if inst is None:
        return None
    return s.scalar(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id, UserStrategyConfig.broker_symbol == inst.broker_symbol))


def timeframe_menu(s: Session, user: User, account_id: str, h: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    return "Select the analysis timeframe:", [[B(tf, f"ins:tf:{a.id}:{h}:{tf}") for tf in TIMEFRAMES[:3]], [B(tf, f"ins:tf:{a.id}:{h}:{tf}") for tf in TIMEFRAMES[3:]], back(f"ins:sym:{a.id}:{h}")]


def set_timeframe(s: Session, user: User, account_id: str, h: str, tf: str) -> Screen:
    a = _acct(s, user, account_id)
    cfg = _cfg(s, a, h) if a else None
    if cfg is None or tf not in TIMEFRAMES:
        return _no_account()
    cfg.timeframe = tf
    return symbol_screen(s, user, account_id, h)


def toggle_symbol(s: Session, user: User, account_id: str, h: str) -> Screen:
    a = _acct(s, user, account_id)
    cfg = _cfg(s, a, h) if a else None
    if cfg is None:
        return _no_account()
    cfg.enabled = not cfg.enabled
    return symbol_screen(s, user, account_id, h)


def remove_symbol(s: Session, user: User, account_id: str, h: str) -> Screen:
    a = _acct(s, user, account_id)
    cfg = _cfg(s, a, h) if a else None
    if cfg is not None:
        s.delete(cfg)
    return instruments_menu(s, user, account_id)


def apply_all_menu(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    kb = [[B(("Automatic Selection" if sid == AUTO_ID else STRATEGIES[sid].name), f"str:allgo:{a.id}:{code}")] for sid, code in CODES.items()]
    return "Apply which strategy to ALL your configured instruments?", kb + [back(f"ins:menu:{a.id}")]


def apply_all(s: Session, user: User, account_id: str, code: str) -> Screen:
    a = _acct(s, user, account_id)
    sid = DECODE.get(code)
    if a is None or sid is None:
        return _no_account()
    for cfg in s.scalars(select(UserStrategyConfig).where(UserStrategyConfig.account_id == a.id)):
        h = sym_hash(cfg.broker_symbol)
        set_strategy(s, user, account_id, h, code)
    return instruments_menu(s, user, account_id)


# ------------------------------------------------------------------------------ risk
def risk_menu(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    r = s.scalar(select(RiskConfig).where(RiskConfig.account_id == a.id))
    lines = [f"Position sizing mode: {r.size_mode}"] + [f"{lbl}: {getattr(r, attr)}" for _, (attr, lbl, *_x) in RISK_FIELDS.items()]
    kb = [[B(("● " if r.size_mode == m else "") + n, f"rsk:mode:{a.id}:{m[0]}") for m, n in (("FIXED", "Fixed lot"), ("PERCENT", "Percent risk"), ("AUTO", "Automatic"))]]
    codes = list(RISK_FIELDS)
    for i in range(0, len(codes), 2):
        kb.append([B(RISK_FIELDS[c][1][:28], f"rsk:edit:{a.id}:{c}") for c in codes[i:i + 2]])
    kb.append(back(f"acc:open:{a.id}", "« Dashboard"))
    return "RISK MANAGEMENT\n\n" + "\n".join(lines) + "\n\nAll limits are enforced by the backend on every order.", kb


def risk_mode(s: Session, user: User, account_id: str, m: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    r = s.scalar(select(RiskConfig).where(RiskConfig.account_id == a.id))
    r.size_mode = {"F": "FIXED", "P": "PERCENT", "A": "AUTO"}.get(m, r.size_mode)
    return risk_menu(s, user, account_id)


def risk_edit_prompt(s: Session, user: User, account_id: str, code: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None or code not in RISK_FIELDS:
        return _no_account()
    attr, label, kind, lo, hi = RISK_FIELDS[code]
    set_state(s, user.telegram_id, "rsk_edit", {"account_id": a.id, "code": code})
    return f"{label}\nSend a number between {lo} and {hi}:", rows([B("Cancel", f"rsk:menu:{a.id}")])


def risk_edit_value(s: Session, user: User, data: dict, text: str) -> Screen:
    a = _acct(s, user, data["account_id"])
    attr, label, kind, lo, hi = RISK_FIELDS[data["code"]]
    try:
        val = kind(float(text.strip().replace(",", ".")))
        if not (lo <= val <= hi):
            raise ValueError
    except ValueError:
        return f"Please send a number between {lo} and {hi}.", rows([B("Cancel", f"rsk:menu:{data['account_id']}")])
    if a is None:
        return _no_account()
    r = s.scalar(select(RiskConfig).where(RiskConfig.account_id == a.id))
    setattr(r, attr, val)
    clear_state(s, user.telegram_id)
    return risk_menu(s, user, a.id)


# ------------------------------------------------------------------------------ positions / history / stats
def positions(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    ps = list(s.scalars(select(OpenPosition).where(OpenPosition.account_id == a.id).order_by(OpenPosition.open_time.desc())))
    if not ps:
        return "No open positions.", rows(back(f"acc:open:{a.id}", "« Dashboard"))
    total = sum(p.profit + p.swap + p.commission for p in ps)
    lines = [f"#{p.ticket} {p.symbol} {p.direction} {p.volume} @ {p.open_price}  SL {p.sl or '-'} TP {p.tp or '-'}  P/L {p.profit:+.2f}" for p in ps[:15]]
    kb = [[B(f"Close #{p.ticket} {p.symbol}", f"pos:clsq:{a.id}:{p.ticket}")] for p in ps[:10]]
    kb += [[B("Close All Positions", f"pos:allq:{a.id}")], back(f"acc:open:{a.id}", "« Dashboard")]
    return f"OPEN POSITIONS ({len(ps)})  Floating P/L: {total:+.2f}\n\n" + "\n".join(lines), kb


def close_confirm(s: Session, user: User, account_id: str, ticket: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    return f"Close position #{ticket} at market?", rows([B("Yes, close it", f"pos:cls:{a.id}:{ticket}"), B("No", f"pos:list:{a.id}")])


def close_position(s: Session, user: User, account_id: str, ticket: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    cmd, msg = execution.queue_close(s, a, ticket, f"user_close:{a.id}:{ticket}:{utcnow():%Y%m%d%H%M}", source="USER")
    return (f"Close order sent for #{ticket}." if cmd else f"Could not close: {msg}"), rows([B("Open positions", f"pos:list:{a.id}")])


def close_all_confirm(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    n = s.scalar(select(func.count()).select_from(OpenPosition).where(OpenPosition.account_id == a.id)) or 0
    return (f"⚠ CLOSE ALL POSITIONS\n\nThis will close all {n} open position(s) on {_label(s, a)} at market price. "
            f"Trading status is not changed — pause trading separately if you do not want new trades."), rows([B("Yes, close everything", f"pos:all:{a.id}")], [B("Cancel", f"acc:open:{a.id}")])


def close_all(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    n = execution.close_all(s, a, "USER", f"{utcnow():%Y%m%d%H%M}")
    return f"Close orders sent for {n} position(s).", rows([B("Open positions", f"pos:list:{a.id}")])


def history(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    hs = list(s.scalars(select(TradeHistory).where(TradeHistory.account_id == a.id).order_by(TradeHistory.close_time.desc()).limit(12)))
    if not hs:
        return "No closed trades yet.", rows(back(f"acc:open:{a.id}", "« Dashboard"))
    lines = [f"{h.close_time:%m-%d %H:%M} {h.symbol} {h.direction} {h.volume}  {h.profit + h.swap + h.commission:+.2f}" for h in hs]
    return "TRADING HISTORY (latest)\n\n" + "\n".join(lines), rows(back(f"acc:open:{a.id}", "« Dashboard"))


def stats(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    hs = list(s.scalars(select(TradeHistory).where(TradeHistory.account_id == a.id)))
    pl = [h.profit + h.swap + h.commission for h in hs]
    wins, losses = [x for x in pl if x > 0], [x for x in pl if x < 0]
    pf = (sum(wins) / abs(sum(losses))) if losses else None
    text = (f"PERFORMANCE STATISTICS\n\nAccount: {_label(s, a)}\nBalance: {_money(a.balance, a.currency)}\nEquity: {_money(a.equity, a.currency)}\n\n"
            f"Closed trades: {len(pl)}\nWin rate: {(len(wins) / len(pl) * 100 if pl else 0):.1f}%\nNet result: {sum(pl):+.2f}\n"
            f"Profit factor: {'n/a' if pf is None else f'{pf:.2f}'}\nBest: {max(pl, default=0):+.2f}   Worst: {min(pl, default=0):+.2f}\n\n"
            f"Past performance does not guarantee future results.")
    return text, rows(back(f"acc:open:{a.id}", "« Dashboard"))


# ------------------------------------------------------------------------------ disconnect
def disconnect_confirm(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    n = s.scalar(select(func.count()).select_from(OpenPosition).where(OpenPosition.account_id == a.id)) or 0
    warn = f"\n\n⚠ You have {n} open position(s). They are NOT closed automatically; they stay open at your broker with their Stop Loss/Take Profit but will no longer be managed." if n else ""
    return (f"DISCONNECT {_label(s, a)}?\n\nTrading stops, your saved credentials are deleted and the terminal is wiped.{warn}\n"
            f"Consider changing your trading password afterwards."), rows([B("Yes, disconnect", f"acc:disc:{a.id}")], [B("Cancel", f"acc:open:{a.id}")])


def disconnect(s: Session, user: User, account_id: str) -> Screen:
    a = _acct(s, user, account_id)
    if a is None:
        return _no_account()
    accounts.disconnect_account(s, a)
    return "Account disconnected and credentials deleted.", rows(back())


# ------------------------------------------------------------------------------ subscription / help
def subscription(s: Session, user: User) -> Screen:
    ok, sub = subs.entitlement(s, user.id)
    last = subs.latest(s, user.id)
    if ok:
        left = sub.expiry_date - utcnow()
        text = f"SUBSCRIPTION\n\nStatus: ACTIVE\nType: {sub.type}\nExpires: {sub.expiry_date:%Y-%m-%d %H:%M} UTC ({left.days} days left)"
    elif last:
        text = f"SUBSCRIPTION\n\nStatus: {last.status}\nLast expiry: {last.expiry_date:%Y-%m-%d} UTC\n\nContact the administrator to renew."
    else:
        text = "SUBSCRIPTION\n\nNo subscription. Contact the administrator to activate one."
    pol = get_setting(s, "expiry_policy")
    desc = {"STOP_NEW_ONLY": "no new trades; open positions keep being managed by their exit rules",
            "BROKER_SIDE_ONLY": "no new trades; positions are left with broker-side SL/TP",
            "CLOSE_AFTER_GRACE": "no new trades; positions are closed after a grace period"}.get(pol, pol)
    text += f"\n\nIf a subscription expires: {desc}."
    req = subreq.open_request(s, user.id)
    if req is not None:
        return (text + f"\n\n⏳ Your request for {req.plan_label} (sent {req.created_at:%Y-%m-%d %H:%M} UTC) is waiting for the "
                       f"administrator's decision. You will be notified."), rows([B("Cancel my request", f"sub:can:{req.id}")], back())
    verb = "Extend / upgrade" if ok else "Request"
    return text + "\n\nPayment and approval are handled by the administrator.", rows(
        *[[B(f"{verb}: {label}", f"sub:req:{days}")] for days, label in subreq.PLANS], back())


def subscription_request(s: Session, user: User, days: int) -> Screen:
    req, msg = subreq.create_request(s, user, days)
    if req is None or msg != "sent":
        text, kb = subscription(s, user)
        return f"{msg}\n\n{text}", kb
    text, kb = subscription(s, user)
    return f"✅ Request sent to the administrator. You will be notified when it is approved or rejected.\n\n{text}", kb


def subscription_cancel(s: Session, user: User, req_id: str) -> Screen:
    subreq.cancel_request(s, user, req_id)
    return subscription(s, user)


def route_callback(s: Session, user: User, data: str) -> Screen:
    """Dispatch user callbacks. Returns the screen to display."""
    p = data.split(":")
    k = p[0]
    if k == "menu":
        return {"main": lambda: main_menu(s, user), "accts": lambda: accounts_list(s, user), "sub": lambda: subscription(s, user),
                "help": lambda: (texts.HELP, rows([B("Terms & risk disclosure", "tos:show")], back()))}.get(p[1], lambda: main_menu(s, user))()
    if k == "tos":
        if p[1] == "yes":
            user.tos_accepted_at, user.tos_version = utcnow(), texts.TERMS_VERSION
            return main_menu(s, user)
        if p[1] == "no":
            return "You must accept the terms to use the service.", rows([B("Review terms", "tos:show")])
        return terms_screen()
    if k == "sub":
        if p[1] == "req":
            return subscription_request(s, user, int(p[2]))
        if p[1] == "can":
            return subscription_cancel(s, user, p[2])
    if k == "pick":
        return pick_account(s, user, ":".join(p[1:]))
    if k == "lnk":
        return {"new": lambda: link_new(s, user), "plat": lambda: link_platform(s, user, p[2]),
                "brk": lambda: link_begin(s, user, p[2], p[3]), "go": lambda: link_continue(s, user, p[2]),
                "cancel": lambda: link_cancel(s, user, p[2])}[p[1]]()
    if k == "acc":
        return {"open": lambda: dashboard(s, user, p[2]), "discq": lambda: disconnect_confirm(s, user, p[2]),
                "disc": lambda: disconnect(s, user, p[2])}[p[1]]()
    if k == "tr":
        return {"start": lambda: trading_start(s, user, p[2]), "pause": lambda: trading_pause(s, user, p[2]),
                "live": lambda: trading_live_consent(s, user, p[2])}[p[1]]()
    if k == "ins":
        a = p[2] if len(p) > 2 else ""
        if p[1] == "srch":
            set_state(s, user.telegram_id, "ins_search", {"account_id": a})
            return "Send the instrument name (e.g. XAUUSD or EURUSD):", rows([B("Cancel", f"ins:menu:{a}")])
        return {"menu": lambda: instruments_menu(s, user, a), "cats": lambda: categories(s, user, a),
                "cat": lambda: category_page(s, user, a, p[3], int(p[4])), "sym": lambda: symbol_screen(s, user, a, p[3]),
                "set": lambda: set_strategy(s, user, a, p[3], p[4]), "tfm": lambda: timeframe_menu(s, user, a, p[3]),
                "tf": lambda: set_timeframe(s, user, a, p[3], p[4]), "tog": lambda: toggle_symbol(s, user, a, p[3]),
                "rm": lambda: remove_symbol(s, user, a, p[3])}[p[1]]()
    if k == "str":
        return {"all": lambda: apply_all_menu(s, user, p[2]), "allgo": lambda: apply_all(s, user, p[2], p[3])}[p[1]]()
    if k == "rsk":
        return {"menu": lambda: risk_menu(s, user, p[2]), "mode": lambda: risk_mode(s, user, p[2], p[3]),
                "edit": lambda: risk_edit_prompt(s, user, p[2], p[3])}[p[1]]()
    if k == "pos":
        return {"list": lambda: positions(s, user, p[2]), "clsq": lambda: close_confirm(s, user, p[2], p[3]),
                "cls": lambda: close_position(s, user, p[2], p[3]), "allq": lambda: close_all_confirm(s, user, p[2]),
                "all": lambda: close_all(s, user, p[2])}[p[1]]()
    if k == "his":
        return history(s, user, p[2])
    if k == "sta":
        return stats(s, user, p[2])
    return main_menu(s, user)
