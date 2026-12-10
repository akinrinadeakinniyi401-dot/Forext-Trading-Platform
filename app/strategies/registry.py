"""Strategy registry: code definitions + DB records (status, backtest status, versions)."""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy.orm import Session

from app.database.models import Strategy as StrategyRow
from app.database.models import StrategyVersion
from app.strategies.base import Strategy
from app.strategies.breakout import BreakoutTrading
from app.strategies.momentum import MomentumScalping
from app.strategies.retest import RetestTrading
from app.strategies.selector import AUTO_ID
from app.strategies.trend import TrendFollowing

STRATEGIES: dict[str, Strategy] = {s.id: s for s in (MomentumScalping(), TrendFollowing(), BreakoutTrading(), RetestTrading())}


def register(strategy: Strategy) -> None:
    """Add a new strategy module at runtime (future owner-provided strategies)."""
    STRATEGIES[strategy.id] = strategy


def get_strategy(strategy_id: str) -> Optional[Strategy]:
    return STRATEGIES.get(strategy_id)


def sync_registry(s: Session) -> None:
    """Create DB rows for code-defined strategies (never overwrite admin-set status)."""
    for strat in STRATEGIES.values():
        row = s.get(StrategyRow, strat.id)
        if row is None:
            s.add(StrategyRow(id=strat.id, name=strat.name, description=strat.description, status=strat.status,
                              current_version=strat.version))
        if not s.query(StrategyVersion).filter_by(strategy_id=strat.id, version=strat.version).first():
            s.add(StrategyVersion(strategy_id=strat.id, version=strat.version,
                                  spec={"params": strat.default_params, **strat.spec,
                                        "platforms": list(strat.supported_platforms),
                                        "timeframes": list(strat.supported_timeframes)}))
    s.flush()


def usable(db_status: str, backtest_status: str, live: bool) -> tuple[bool, str]:
    """DRAFT/TESTING/ACTIVE strategies may run on demo. Live needs ACTIVE and a PASSED backtest."""
    if db_status == "DISABLED":
        return False, "strategy is disabled"
    if live:
        if db_status != "ACTIVE":
            return False, f"status {db_status} is not approved for live trading"
        if backtest_status != "PASSED":
            return False, "backtest not passed"
    return True, "ok"


def status_map(s: Session) -> dict[str, tuple[str, str]]:
    return {r.id: (r.status, r.backtest_status) for r in s.query(StrategyRow).all()}


def validate_overrides(strategy_id: str, overrides: dict[str, Any]) -> dict[str, Any]:
    strat = STRATEGIES[strategy_id]
    clean: dict[str, Any] = {}
    for k, v in overrides.items():
        if k not in strat.default_params:
            raise ValueError(f"Unknown parameter {k}")
        base = strat.default_params[k]
        clean[k] = type(base)(v) if not isinstance(base, (list, dict)) else v
    return clean


def all_choices() -> list[tuple[str, str]]:
    return [(AUTO_ID, "Automatic Strategy Selection")] + [(s.id, s.name) for s in STRATEGIES.values()]
