"""Unified Multi-Tenant Durable Workflow & Event Bus Engine.

Replaces fragmented per-user scheduler/watcher/batch/goal loops with ONE shared, crash-safe,
concurrency-bounded workflow engine backed by `UnifiedDB` (`odysseus/kernel/db.py`):

  * Multi-tenant single loop  one `run_forever()` loop serves all users on the node
  * Unified primitives        handles time-scheduled routines, multi-day goals, event watches,
                              and recurring triggers in one transactional table
  * Budget & backpressure     bounded concurrency (`asyncio.Semaphore`) + per-workflow `max_usd`
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from ..journal import Journal
from .db import UnifiedDB

REPEAT_DELTAS = {
    "half-hourly": timedelta(minutes=30),
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
}


def next_wake_after(current_iso: str, repeat: str, now: datetime) -> str:
    rep = (repeat or "once").strip().lower()
    if rep == "once":
        return ""
    try:
        dt = datetime.fromisoformat(current_iso.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        dt = now
    if rep == "weekdays":
        dt = dt + timedelta(days=1)
        while dt.weekday() >= 5:
            dt = dt + timedelta(days=1)
        return dt.replace(microsecond=0).isoformat()
    delta = REPEAT_DELTAS.get(rep)
    if delta is None:
        return ""
    while dt <= now:
        dt = dt + delta
    return dt.replace(microsecond=0).isoformat()


class WorkflowEngine:
    """Shared durable multi-tenant workflow scheduler and event bus."""

    def __init__(
        self,
        db: UnifiedDB,
        journal: Journal,
        *,
        on_trigger: Callable[[dict[str, Any], str], Awaitable[float | None]] | None = None,
        now: Callable[[], datetime] = datetime.now,
        max_concurrency: int = 8,
    ):
        self._db = db
        self._journal = journal
        self._on_trigger = on_trigger
        self._now = now
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    def schedule_workflow(
        self,
        tenant_id: str,
        *,
        kind: str,
        title: str,
        wake_at: str = "",
        repeat: str = "once",
        match_kind: str = "",
        match_pattern: str = "",
        max_usd: float = 0.0,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        status = "scheduled" if wake_at else ("watching" if match_kind else "active")
        wf = self._db.upsert_workflow(
            tenant_id,
            kind=kind,
            title=title,
            status=status,
            next_wake_at=wake_at,
            repeat=repeat,
            match_kind=match_kind,
            match_pattern=match_pattern,
            max_usd=max_usd,
            payload=payload,
        )
        self._journal.write("workflow", action="create", tenant=str(tenant_id), id=wf["id"], wf_kind=kind, status=status)
        return wf

    async def _dispatch(self, wf: dict[str, Any], reason: str) -> bool:
        if wf.get("max_usd", 0.0) > 0 and wf.get("spent_usd", 0.0) >= wf["max_usd"]:
            self._db.upsert_workflow(
                wf["tenant_id"],
                workflow_id=wf["id"],
                kind=wf["kind"],
                title=wf["title"],
                status="paused",
                next_wake_at="",
                repeat=wf["repeat"],
                match_kind=wf["match_kind"],
                match_pattern=wf["match_pattern"],
                max_usd=wf["max_usd"],
                spent_usd=wf["spent_usd"],
                payload={**wf.get("payload", {}), "pause_reason": "workflow budget reached"},
            )
            self._journal.write("workflow", action="budget_paused", id=wf["id"], tenant=wf["tenant_id"])
            return False

        cost = 0.0
        async with self._sem:
            if self._on_trigger is not None:
                res = await self._on_trigger(wf, reason)
                cost = float(res or 0.0)

        nxt = next_wake_after(wf.get("next_wake_at", ""), wf.get("repeat", "once"), self._now())
        new_status = "scheduled" if nxt else ("watching" if wf.get("match_kind") and wf.get("repeat") == "every" else "active")
        self._db.upsert_workflow(
            wf["tenant_id"],
            workflow_id=wf["id"],
            kind=wf["kind"],
            title=wf["title"],
            status=new_status,
            next_wake_at=nxt,
            repeat=wf["repeat"],
            match_kind=wf["match_kind"],
            match_pattern=wf["match_pattern"],
            max_usd=wf["max_usd"],
            spent_usd=round(float(wf.get("spent_usd") or 0.0) + cost, 6),
            payload=wf.get("payload", {}),
        )
        self._db.audit(wf["tenant_id"], "workflow_trigger", tool=wf["kind"], verdict=new_status, cost_usd=cost, meta={"id": wf["id"], "reason": reason[:120]})
        return True

    async def publish_event(self, tenant_id: str, event_kind: str, text: str, sender: str = "") -> int:
        """Match and dispatch all waiting workflows for one tenant against an incoming event."""
        hay = f"{sender} {text}".lower()
        candidates = self._db.matching_event_workflows(tenant_id, event_kind)
        matched: list[dict[str, Any]] = []
        for wf in candidates:
            pat = (wf.get("match_pattern") or "").strip().lower()
            if not pat or pat in hay:
                matched.append(wf)
        if not matched:
            return 0
        results = await asyncio.gather(*(self._dispatch(wf, f"event:{event_kind}") for wf in matched))
        return sum(1 for ok in results if ok)

    async def tick(self) -> int:
        """Fire all due time-scheduled workflows across all tenants concurrently."""
        now_iso = self._now().replace(microsecond=0).isoformat()
        due = self._db.due_workflows(now_iso)
        if not due:
            return 0
        results = await asyncio.gather(*(self._dispatch(wf, f"due:{now_iso}") for wf in due))
        return sum(1 for ok in results if ok)

    async def run_forever(self, interval_s: float = 30.0) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._journal.write("error", where="workflow_engine.tick", error=type(e).__name__)
            await asyncio.sleep(interval_s)
