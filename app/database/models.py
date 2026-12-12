"""SQLAlchemy models. All ids are UUID strings; users are keyed by numeric Telegram ID."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.database.session import utcnow


def _id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------- users & subscriptions
class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(64))
    first_name: Mapped[Optional[str]] = mapped_column(String(128))
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    tos_accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    tos_version: Mapped[Optional[str]] = mapped_column(String(16))
    live_consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class Subscription(Base):
    __tablename__ = "subscriptions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(32), default="STANDARD")
    start_date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expiry_date: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")  # ACTIVE|SUSPENDED|EXPIRED|CANCELLED
    note: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SubscriptionRequest(Base):
    """A user's request for a subscription/upgrade, decided by the administrator."""
    __tablename__ = "subscription_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    plan_days: Mapped[int] = mapped_column(Integer)
    plan_label: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(10), default="PENDING", index=True)  # PENDING|APPROVED|REJECTED|CANCELLED
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    decided_by: Mapped[Optional[int]] = mapped_column(BigInteger)
    __table_args__ = (
        Index("uq_subreq_open", "user_id", unique=True, sqlite_where=text("status = 'PENDING'")),
    )


class SubscriptionHistory(Base):
    __tablename__ = "subscription_history"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    subscription_id: Mapped[str] = mapped_column(ForeignKey("subscriptions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    action: Mapped[str] = mapped_column(String(32))
    old_expiry: Mapped[Optional[datetime]] = mapped_column(DateTime)
    new_expiry: Mapped[Optional[datetime]] = mapped_column(DateTime)
    actor_telegram_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# --------------------------------------------------------------------- brokers & accounts
class Broker(Base):
    __tablename__ = "brokers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    platforms: Mapped[list] = mapped_column(JSON, default=list)
    server_hint: Mapped[Optional[str]] = mapped_column(String(255))
    credential_hint: Mapped[Optional[str]] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class TradingAccount(Base):
    __tablename__ = "trading_accounts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    broker_id: Mapped[str] = mapped_column(ForeignKey("brokers.id"))
    platform: Mapped[str] = mapped_column(String(3))  # MT4 | MT5
    label: Mapped[Optional[str]] = mapped_column(String(64))
    login_masked: Mapped[Optional[str]] = mapped_column(String(32))
    login_hash: Mapped[Optional[str]] = mapped_column(String(64))
    server_name: Mapped[Optional[str]] = mapped_column(String(128))
    # PENDING_LINK|CONNECTING|ACTIVE|DISCONNECTED|AUTH_FAILED|UNAVAILABLE|REVOKED
    status: Mapped[str] = mapped_column(String(20), default="PENDING_LINK", index=True)
    trading_status: Mapped[str] = mapped_column(String(12), default="OFF")  # OFF|ACTIVE|PAUSED|SUSPENDED
    suspend_reason: Mapped[Optional[str]] = mapped_column(String(255))
    is_demo: Mapped[Optional[bool]] = mapped_column(Boolean)
    margin_mode: Mapped[str] = mapped_column(String(10), default="UNKNOWN")  # HEDGING|NETTING|UNKNOWN
    currency: Mapped[Optional[str]] = mapped_column(String(8))
    balance: Mapped[Optional[float]] = mapped_column(Float)
    equity: Mapped[Optional[float]] = mapped_column(Float)
    margin: Mapped[Optional[float]] = mapped_column(Float)
    margin_free: Mapped[Optional[float]] = mapped_column(Float)
    leverage: Mapped[Optional[int]] = mapped_column(Integer)
    last_account_update: Mapped[Optional[datetime]] = mapped_column(DateTime)
    magic_number: Mapped[int] = mapped_column(Integer, unique=True)
    terminal_id: Mapped[Optional[str]] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    user: Mapped[User] = relationship()
    broker: Mapped[Broker] = relationship()

    __table_args__ = (
        Index("uq_account_login_active", "login_hash", unique=True,
              sqlite_where=(status != "REVOKED") & (login_hash.isnot(None))),
    )


class EncryptedCredential(Base):
    __tablename__ = "encrypted_credentials"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), unique=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    key_id: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    rotated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


# --------------------------------------------------------------------- VPS infrastructure
class VpsServer(Base):
    __tablename__ = "vps_servers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    host: Mapped[Optional[str]] = mapped_column(String(64))
    hostname: Mapped[Optional[str]] = mapped_column(String(128))
    os: Mapped[Optional[str]] = mapped_column(String(128))
    cpu_cores: Mapped[Optional[int]] = mapped_column(Integer)
    ram_mb: Mapped[Optional[int]] = mapped_column(Integer)
    storage_gb: Mapped[Optional[int]] = mapped_column(Integer)
    max_terminals: Mapped[int] = mapped_column(Integer, default=0)
    approval_status: Mapped[str] = mapped_column(String(20), default="PENDING_APPROVAL")  # PENDING_APPROVAL|APPROVED|PAUSED|REJECTED
    health_status: Mapped[str] = mapped_column(String(12), default="OFFLINE")  # ONLINE|OFFLINE
    last_heartbeat: Mapped[Optional[datetime]] = mapped_column(DateTime)
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    agent_version: Mapped[Optional[str]] = mapped_column(String(32))
    resources: Mapped[dict] = mapped_column(JSON, default=dict)
    secret_version: Mapped[int] = mapped_column(Integer, default=1)
    full_alert_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    offline_alert_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[Optional[str]] = mapped_column(String(255))


class VpsEnrollmentToken(Base):
    __tablename__ = "vps_enrollment_tokens"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    server_name: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    used_by_server_id: Mapped[Optional[str]] = mapped_column(String(36))


class TerminalInstance(Base):
    __tablename__ = "terminal_instances"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    server_id: Mapped[str] = mapped_column(ForeignKey("vps_servers.id"), index=True)
    slot_number: Mapped[int] = mapped_column(Integer)
    platform: Mapped[str] = mapped_column(String(3))
    broker_id: Mapped[str] = mapped_column(ForeignKey("brokers.id"))
    # RESERVED|CONNECTING|ACTIVE|DISCONNECTED|UNAVAILABLE|STOPPING|RELEASED|FAILED
    status: Mapped[str] = mapped_column(String(14), default="RESERVED", index=True)
    account_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    pending_id: Mapped[Optional[str]] = mapped_column(String(36))
    user_id: Mapped[Optional[str]] = mapped_column(String(36))
    reserved_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    released_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_status_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(String(255))
    desired_state: Mapped[str] = mapped_column(String(10), default="STOPPED")  # RUNNING|STOPPED
    connect_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    __table_args__ = (
        # one live reservation per pending request (retries/double taps cannot stack reservations)
        Index("uq_terminal_reserved_pending", "pending_id", unique=True, sqlite_where=text("status = 'RESERVED'")),
    )


class TerminalAssignment(Base):
    __tablename__ = "terminal_assignments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    terminal_id: Mapped[str] = mapped_column(ForeignKey("terminal_instances.id"), index=True)
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reason: Mapped[Optional[str]] = mapped_column(String(64))


class PendingConnection(Base):
    __tablename__ = "pending_connections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(3))
    broker_id: Mapped[str] = mapped_column(ForeignKey("brokers.id"))
    label: Mapped[Optional[str]] = mapped_column(String(64))
    preferences: Mapped[dict] = mapped_column(JSON, default=dict)
    # WAITING_FOR_SERVER|SLOT_RESERVED|COMPLETED|CANCELLED|EXPIRED
    status: Mapped[str] = mapped_column(String(20), default="WAITING_FOR_SERVER", index=True)
    terminal_id: Mapped[Optional[str]] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    __table_args__ = (
        # at most one open request per user + platform + broker
        Index("uq_pending_open", "user_id", "platform", "broker_id", unique=True,
              sqlite_where=text("status IN ('WAITING_FOR_SERVER','SLOT_RESERVED')")),
    )


# --------------------------------------------------------------------- instruments & strategies
class Instrument(Base):
    """Canonical instrument catalogue used to map symbols across brokers."""
    __tablename__ = "instruments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    category: Mapped[str] = mapped_column(String(24), default="OTHER")
    description: Mapped[Optional[str]] = mapped_column(String(128))


class AccountInstrument(Base):
    """Symbols the connected account can trade, with broker-reported specification."""
    __tablename__ = "account_instruments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    broker_symbol: Mapped[str] = mapped_column(String(48))
    canonical_symbol: Mapped[str] = mapped_column(String(48))
    category: Mapped[str] = mapped_column(String(24), default="OTHER")
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("account_id", "broker_symbol", name="uq_account_symbol"),)


class Strategy(Base):
    __tablename__ = "strategies"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="DRAFT")  # DRAFT|TESTING|ACTIVE|DISABLED
    backtest_status: Mapped[str] = mapped_column(String(12), default="NOT_RUN")  # NOT_RUN|PASSED|FAILED
    current_version: Mapped[str] = mapped_column(String(16), default="1.0.0")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class StrategyVersion(Base):
    __tablename__ = "strategy_versions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    strategy_id: Mapped[str] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), index=True)
    version: Mapped[str] = mapped_column(String(16))
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("strategy_id", "version", name="uq_strategy_version"),)


class UserStrategyConfig(Base):
    """Per account + instrument strategy selection (different strategy on each instrument)."""
    __tablename__ = "user_strategy_configs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    broker_symbol: Mapped[str] = mapped_column(String(48))
    strategy_id: Mapped[str] = mapped_column(String(48))  # strategy id or "AUTO"
    timeframe: Mapped[str] = mapped_column(String(4), default="M5")
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (UniqueConstraint("account_id", "broker_symbol", name="uq_cfg_account_symbol"),)


class RiskConfig(Base):
    __tablename__ = "risk_configs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), unique=True)
    size_mode: Mapped[str] = mapped_column(String(8), default="FIXED")  # FIXED|PERCENT|AUTO
    fixed_lot: Mapped[float] = mapped_column(Float, default=0.01)
    risk_percent: Mapped[float] = mapped_column(Float, default=0.5)
    auto_risk_percent: Mapped[float] = mapped_column(Float, default=0.5)
    max_risk_per_trade_pct: Mapped[float] = mapped_column(Float, default=1.0)
    max_total_open_risk_pct: Mapped[float] = mapped_column(Float, default=3.0)
    max_positions: Mapped[int] = mapped_column(Integer, default=5)
    max_orders_per_symbol: Mapped[int] = mapped_column(Integer, default=3)
    max_daily_loss_pct: Mapped[float] = mapped_column(Float, default=3.0)
    max_drawdown_pct: Mapped[float] = mapped_column(Float, default=10.0)
    max_spread_points: Mapped[float] = mapped_column(Float, default=40.0)
    max_slippage_points: Mapped[int] = mapped_column(Integer, default=10)
    min_free_margin_pct: Mapped[float] = mapped_column(Float, default=50.0)  # free margin as % of equity
    max_total_lots: Mapped[float] = mapped_column(Float, default=1.0)
    peak_equity: Mapped[Optional[float]] = mapped_column(Float)
    day_start_equity: Mapped[Optional[float]] = mapped_column(Float)
    day_start_date: Mapped[Optional[str]] = mapped_column(String(10))


# --------------------------------------------------------------------- trading records
class TradeCommand(Base):
    __tablename__ = "trade_commands"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String(36))
    terminal_id: Mapped[str] = mapped_column(String(36), index=True)
    server_id: Mapped[str] = mapped_column(String(36), index=True)
    strategy_id: Mapped[Optional[str]] = mapped_column(String(48))
    kind: Mapped[str] = mapped_column(String(16))  # OPEN|MODIFY|CLOSE|PARTIAL_CLOSE|CANCEL_PENDING|LOOKUP
    symbol: Mapped[Optional[str]] = mapped_column(String(48))
    direction: Mapped[Optional[str]] = mapped_column(String(4))
    volume: Mapped[Optional[float]] = mapped_column(Float)
    sl: Mapped[Optional[float]] = mapped_column(Float)
    tp: Mapped[Optional[float]] = mapped_column(Float)
    ticket: Mapped[Optional[str]] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(10), default="STRATEGY")  # STRATEGY|USER|ADMIN|SYSTEM
    # QUEUED|DISPATCHED|EXECUTED|FAILED|EXPIRED|UNKNOWN|CANCELLED
    status: Mapped[str] = mapped_column(String(12), default="QUEUED", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    dispatched_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    dispatch_count: Mapped[int] = mapped_column(Integer, default=0)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    result: Mapped[Optional[dict]] = mapped_column(JSON)
    error: Mapped[Optional[str]] = mapped_column(String(255))


class TradeExecution(Base):
    __tablename__ = "trade_executions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    command_id: Mapped[str] = mapped_column(ForeignKey("trade_commands.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    ticket: Mapped[Optional[str]] = mapped_column(String(32))
    deal_ticket: Mapped[Optional[str]] = mapped_column(String(32))
    symbol: Mapped[Optional[str]] = mapped_column(String(48))
    direction: Mapped[Optional[str]] = mapped_column(String(4))
    volume: Mapped[Optional[float]] = mapped_column(Float)
    price: Mapped[Optional[float]] = mapped_column(Float)
    sl: Mapped[Optional[float]] = mapped_column(Float)
    tp: Mapped[Optional[float]] = mapped_column(Float)
    slippage_points: Mapped[Optional[float]] = mapped_column(Float)
    executed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OpenPosition(Base):
    __tablename__ = "open_positions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    ticket: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(48))
    direction: Mapped[str] = mapped_column(String(4))
    volume: Mapped[float] = mapped_column(Float)
    open_price: Mapped[float] = mapped_column(Float)
    sl: Mapped[Optional[float]] = mapped_column(Float)
    tp: Mapped[Optional[float]] = mapped_column(Float)
    open_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    profit: Mapped[float] = mapped_column(Float, default=0.0)
    swap: Mapped[float] = mapped_column(Float, default=0.0)
    commission: Mapped[float] = mapped_column(Float, default=0.0)
    magic: Mapped[Optional[int]] = mapped_column(Integer)
    comment: Mapped[Optional[str]] = mapped_column(String(64))
    strategy_id: Mapped[Optional[str]] = mapped_column(String(48))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("account_id", "ticket", name="uq_open_account_ticket"),)


class TradeHistory(Base):
    __tablename__ = "trade_history"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    ticket: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(48))
    direction: Mapped[str] = mapped_column(String(4))
    volume: Mapped[float] = mapped_column(Float)
    open_price: Mapped[Optional[float]] = mapped_column(Float)
    close_price: Mapped[Optional[float]] = mapped_column(Float)
    open_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    close_time: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    profit: Mapped[float] = mapped_column(Float, default=0.0)
    swap: Mapped[float] = mapped_column(Float, default=0.0)
    commission: Mapped[float] = mapped_column(Float, default=0.0)
    strategy_id: Mapped[Optional[str]] = mapped_column(String(48))
    comment: Mapped[Optional[str]] = mapped_column(String(64))
    __table_args__ = (UniqueConstraint("account_id", "ticket", name="uq_hist_account_ticket"),)


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id", ondelete="CASCADE"), index=True)
    balance: Mapped[float] = mapped_column(Float)
    equity: Mapped[float] = mapped_column(Float)
    margin: Mapped[Optional[float]] = mapped_column(Float)
    free_margin: Mapped[Optional[float]] = mapped_column(Float)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


# --------------------------------------------------------------------- system
class SystemEvent(Base):
    __tablename__ = "system_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    level: Mapped[str] = mapped_column(String(8), default="INFO")
    category: Mapped[str] = mapped_column(String(24), index=True)
    message: Mapped[str] = mapped_column(String(500))
    account_id: Mapped[Optional[str]] = mapped_column(String(36))
    server_id: Mapped[Optional[str]] = mapped_column(String(36))
    data: Mapped[Optional[dict]] = mapped_column(JSON)


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_logs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[Optional[str]] = mapped_column(String(128))
    details: Mapped[Optional[dict]] = mapped_column(JSON)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ConversationState(Base):
    __tablename__ = "conversation_states"
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state: Mapped[Optional[str]] = mapped_column(String(48))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    dedupe_key: Mapped[Optional[str]] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(10), default="PENDING", index=True)  # PENDING|RUNNING|DONE|DEAD
    run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    locked_by: Mapped[Optional[str]] = mapped_column(String(48))
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
