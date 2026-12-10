"""Shared test builders."""
import time

import numpy as np
import pandas as pd

from app.database.models import (AccountInstrument, Broker, RiskConfig, TerminalInstance, TradingAccount, User, VpsServer)
from app.database.session import utcnow
from sqlalchemy import select


def make_user(s, tid=1000, tos=True):
    u = User(telegram_id=tid, username=f"u{tid}", tos_accepted_at=utcnow() if tos else None)
    s.add(u)
    s.flush()
    return u


def make_server(s, name="VPS-1", cap=2, approved=True, online=True, templates=None):
    v = VpsServer(name=name, max_terminals=cap, approval_status="APPROVED" if approved else "PENDING_APPROVAL",
                  health_status="ONLINE" if online else "OFFLINE", last_heartbeat=utcnow(), resources={"templates": templates or []})
    s.add(v)
    s.flush()
    return v


def make_active_account(s, user, server, login="12345678", platform="MT5", demo=True, equity=10000.0, magic=5000001):
    broker = s.scalar(select(Broker).where(Broker.code == "exness"))
    term = TerminalInstance(server_id=server.id, slot_number=1, platform=platform, broker_id=broker.id, status="ACTIVE",
                            desired_state="RUNNING", user_id=user.id)
    s.add(term)
    s.flush()
    acct = TradingAccount(user_id=user.id, broker_id=broker.id, platform=platform, label="t", login_masked="****" + login[-4:],
                          login_hash=f"h{login}{magic}", server_name="Exness-Trial", status="ACTIVE", trading_status="ACTIVE",
                          is_demo=demo, margin_mode="HEDGING", currency="USD", balance=equity, equity=equity, margin=0.0,
                          margin_free=equity, magic_number=magic, terminal_id=term.id)
    s.add(acct)
    s.flush()
    term.account_id = acct.id
    s.add(RiskConfig(account_id=acct.id, peak_equity=equity, day_start_equity=equity, day_start_date=utcnow().strftime("%Y-%m-%d")))
    return acct, term


EURUSD_SPEC = {"digits": 5, "point": 0.00001, "tick_size": 0.00001, "tick_value": 1.0, "contract_size": 100000, "min_lot": 0.01,
               "max_lot": 100, "lot_step": 0.01, "stops_level_points": 10, "margin_per_lot": 1000.0, "trade_allowed": True}


def add_instrument(s, acct, symbol="EURUSD", spec=None):
    s.add(AccountInstrument(account_id=acct.id, broker_symbol=symbol, canonical_symbol=symbol, category="FOREX", spec=spec or EURUSD_SPEC))


def candles(n=400, start=1.10, drift=0.0, noise=0.0004, seed=1, tf_seconds=300, t0=1_700_000_000):
    rng = np.random.default_rng(seed)
    close = start + np.cumsum(rng.normal(drift, noise, n))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) + np.abs(rng.normal(0, noise / 2, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0, noise / 2, n))
    return pd.DataFrame({"time": t0 + np.arange(n) * tf_seconds, "open": open_, "high": high, "low": low, "close": close,
                         "volume": rng.integers(100, 200, n).astype(float), "spread": np.full(n, 8.0)})
