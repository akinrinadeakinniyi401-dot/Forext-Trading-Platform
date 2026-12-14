"""Agent configuration (JSON file written by the installer; never contains broker passwords)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def agent_home() -> Path:
    return Path(os.environ.get("AGENT_HOME", r"C:\ProgramData\TradingAgent"))


@dataclass
class AgentConfig:
    backend_url: str
    server_id: str
    agent_secret: str
    terminals_root: str = r"C:\TradingAgent\terminals"
    templates_root: str = r"C:\TradingAgent\templates"
    diagnostics_root: str = r"C:\TradingAgent\diagnostics"
    poll_seconds: float = 3.0
    request_timeout: float = 25.0
    max_start_failures: int = 3
    templates: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None = None) -> "AgentConfig":
        p = path or agent_home() / "config.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path | None = None) -> None:
        p = path or agent_home() / "config.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.__dict__, indent=2), encoding="utf-8")
