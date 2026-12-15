"""Lazy On-Demand Runner Pool — Zero Eager Idle Workers at Startup.

Replaces pre-allocating 8+ background/batch runners per tenant during boot with a
drop-in sequence compatible with `Batches` (`for r in pool`, `len(pool)`) that
materializes individual runners strictly when a batch job actually runs.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Iterator


class LazyRunnerSlot:
    """Callable batch-worker slot that instantiates its backing runner only on first invoke."""

    def __init__(self, pool: LazyRunnerPool, index: int):
        self._pool = pool
        self._index = index

    @property
    def runner(self) -> Any | None:
        return getattr(self._pool._instances[self._index], "runner", self._pool._instances[self._index]) if self._pool._instances[self._index] is not None else None

    async def __call__(self, prompt: str) -> Any:
        worker = self._pool.materialize(self._index)
        return await worker(prompt)


class LazyRunnerPool:
    """On-demand capped pool of worker callables (`make_routine_runner(...)`) with 0 boot cost."""

    def __init__(self, factory: Callable[[], Any], *, max_size: int = 8):
        self._factory = factory
        self._max_size = max(1, int(max_size))
        self._instances: list[Any | None] = [None] * self._max_size
        self._slots: list[LazyRunnerSlot] = [LazyRunnerSlot(self, i) for i in range(self._max_size)]
        self._ledger: Any = None
        self._wall: Any = None

    def set_limits(self, ledger: Any, wall: Any) -> None:
        self._ledger = ledger
        self._wall = wall
        for r in self.active_runners():
            if hasattr(r, "within"):
                r.within(ledger, wall)

    def materialize(self, index: int) -> Any:
        inst = self._instances[index]
        if inst is None:
            inst = self._factory()
            runner = getattr(inst, "runner", inst)
            if self._ledger is not None and hasattr(runner, "within"):
                runner.within(self._ledger, self._wall)
            self._instances[index] = inst
        return inst

    def active_count(self) -> int:
        return sum(1 for inst in self._instances if inst is not None)

    def active_runners(self) -> list[Any]:
        out: list[Any] = []
        for inst in self._instances:
            if inst is not None:
                out.append(getattr(inst, "runner", inst))
        return out

    def acquire(self) -> LazyRunnerSlot:
        for i, inst in enumerate(self._instances):
            if inst is None:
                self.materialize(i)
                return self._slots[i]
        return self._slots[0]

    async def close_all(self) -> None:
        closers = []
        for i, inst in enumerate(self._instances):
            if inst is None:
                continue
            runner = getattr(inst, "runner", inst)
            close_fn = getattr(runner, "close", None)
            if callable(close_fn):
                closers.append(close_fn())
            self._instances[i] = None
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)

    def __len__(self) -> int:
        return self._max_size

    def __getitem__(self, idx: int) -> LazyRunnerSlot:
        return self._slots[idx]

    def __iter__(self) -> Iterator[LazyRunnerSlot]:
        return iter(self._slots)
