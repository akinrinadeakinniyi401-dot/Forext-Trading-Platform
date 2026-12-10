"""Managed lifecycle tasks: every loop is tracked, restarts after crashes, and stops cleanly."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from app.core.logging import get_logger

log = get_logger("supervisor")


@dataclass
class LoopState:
    name: str
    interval: float
    last_run: Optional[float] = None
    last_error: Optional[str] = None
    runs: int = 0
    errors: int = 0
    task: Optional[asyncio.Task] = field(default=None, repr=False)


class Supervisor:
    def __init__(self) -> None:
        self._loops: dict[str, LoopState] = {}
        self._fns: dict[str, Callable[[], Awaitable[None]]] = {}
        self._stop = asyncio.Event()

    def add(self, name: str, fn: Callable[[], Awaitable[None]], interval: float) -> None:
        self._loops[name] = LoopState(name=name, interval=interval)
        self._fns[name] = fn

    async def _run(self, name: str) -> None:
        st, fn = self._loops[name], self._fns[name]
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await fn()
                st.runs += 1
                st.last_run = time.time()
                backoff = 1.0
                delay = st.interval
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                st.errors += 1
                st.last_error = f"{type(exc).__name__}: {exc}"[:200]
                log.error("loop %s failed: %s", name, st.last_error, exc_info=True)
                delay = min(backoff, 60.0)
                backoff *= 2
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        self._stop.clear()
        for name, st in self._loops.items():
            st.task = asyncio.create_task(self._run(name), name=f"loop:{name}")
        log.info("supervisor started %d loops", len(self._loops))

    async def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        tasks = [st.task for st in self._loops.values() if st.task]
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        log.info("supervisor stopped")

    def status(self) -> dict[str, dict]:
        now = time.time()
        return {n: {"runs": s.runs, "errors": s.errors, "last_error": s.last_error,
                    "seconds_since_run": None if s.last_run is None else round(now - s.last_run, 1)}
                for n, s in self._loops.items()}
