"""Broker catalogue (extensible: add rows to ``BROKER_SEEDS`` or the ``brokers`` table, no code changes elsewhere)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Broker

BROKER_SEEDS = [
    {
        "code": "exness", "name": "Exness", "platforms": ["MT4", "MT5"],
        "server_hint": "Copy the exact server name from your Exness Personal Area (My Accounts > account > "
                       "Trading terminal / 'Server'). Real and demo accounts use different servers.",
        "credential_hint": "Use the account's MT4/MT5 *trading password* (the one you set when you opened the "
                           "trading account). Never send your Exness Personal Area password.",
    },
    {
        "code": "deriv", "name": "Deriv", "platforms": ["MT5"],
        "server_hint": "Copy the exact server name from your Deriv MT5 account details in Trader's Hub. "
                       "Real and demo MT5 accounts use different servers.",
        "credential_hint": "Use the dedicated Deriv MT5 login ID and MT5 password. These are different from "
                           "your main Deriv login. Never send your main Deriv password.",
    },
]


def seed_brokers(s: Session) -> None:
    for seed in BROKER_SEEDS:
        existing = s.scalar(select(Broker).where(Broker.code == seed["code"]))
        if existing is None:
            s.add(Broker(**seed))
    s.flush()


def list_brokers(s: Session, platform: str | None = None) -> list[Broker]:
    rows = s.scalars(select(Broker).where(Broker.enabled.is_(True)).order_by(Broker.name)).all()
    return [b for b in rows if platform is None or platform in (b.platforms or [])]
