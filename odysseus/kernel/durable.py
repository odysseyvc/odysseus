"""DBOS-Style Durable Step Checkpointing & Mid-Wait Resumption backed by UnifiedDB.

Every step of a multi-step run (tool call, approval wait, sleep timer) is journaled into
SQLite WAL so crashes or restarts during long approval pauses resume idempotently from
exact step index `k` rather than re-running side-effecting steps.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any, Callable

from ..journal import Journal
from .db import UnifiedDB

DURABLE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS durable_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'turn',
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    current_step INTEGER NOT NULL DEFAULT 0,
    waiting_approval_id TEXT NOT NULL DEFAULT '',
    wake_at TEXT NOT NULL DEFAULT '',
    wake_reason TEXT NOT NULL DEFAULT '',
    output_text TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_durable_runs_tenant_status ON durable_runs(tenant_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS durable_steps (
    run_id TEXT NOT NULL REFERENCES durable_runs(run_id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_kind TEXT NOT NULL,
    name TEXT NOT NULL,
    args_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT 'null',
    status TEXT NOT NULL DEFAULT 'done',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, step_index, name)
);
CREATE INDEX IF NOT EXISTS idx_durable_steps_tenant ON durable_steps(tenant_id, run_id, step_index ASC);
"""


class DurableRunJournal:
    """Crash-safe DBOS-style durable workflow & turn checkpoint journal on UnifiedDB."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(DURABLE_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    @staticmethod
    def _decode_run(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["metadata"] = json.loads(d.pop("metadata_json") or "{}")
        except ValueError:
            d["metadata"] = {}
        return d

    @staticmethod
    def _decode_step(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["args"] = json.loads(d.pop("args_json") or "{}")
        except ValueError:
            d["args"] = {}
        try:
            d["result"] = json.loads(d.pop("result_json") or "null")
        except ValueError:
            d["result"] = None
        return d

    def start_run(
        self,
        prompt: str,
        *,
        kind: str = "turn",
        run_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rid = str(run_id or ("run_" + secrets.token_hex(5))).strip()
        ts = self._stamp()
        mjson = json.dumps(metadata or {}, ensure_ascii=False, default=str)

        def _tx() -> None:
            self._db._conn.execute(
                "INSERT INTO durable_runs(run_id, tenant_id, kind, prompt, status, current_step, metadata_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'running', 0, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET status='running', updated_at=excluded.updated_at",
                (rid, self._tid, str(kind)[:32], str(prompt)[:4000], mjson, ts, ts),
            )

        self._db._write_tx(_tx)
        return self.get_run(rid) or {}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM durable_runs WHERE run_id = ? AND tenant_id = ?",
                (str(run_id), self._tid),
            ).fetchone()
        return self._decode_run(row) if row is not None else None

    def record_step(
        self,
        run_id: str,
        step_index: int,
        step_kind: str,
        name: str,
        args: dict[str, Any] | None,
        result: Any,
        *,
        status: str = "done",
    ) -> dict[str, Any]:
        ts = self._stamp()
        rid = str(run_id)
        sidx = int(step_index)
        sname = str(name)[:120]
        ajson = json.dumps(args or {}, ensure_ascii=False, default=str)
        rjson = json.dumps(result, ensure_ascii=False, default=str)

        def _tx() -> None:
            self._db._conn.execute(
                "INSERT INTO durable_steps(run_id, tenant_id, step_index, step_kind, name, args_json, result_json, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, step_index, name) DO UPDATE SET "
                "result_json=excluded.result_json, status=excluded.status, updated_at=excluded.updated_at",
                (rid, self._tid, sidx, str(step_kind)[:32], sname, ajson, rjson, str(status)[:24], ts, ts),
            )
            self._db._conn.execute(
                "UPDATE durable_runs SET current_step = MAX(current_step, ?), updated_at = ? WHERE run_id = ? AND tenant_id = ?",
                (sidx + 1, ts, rid, self._tid),
            )

        self._db._write_tx(_tx)
        return self.get_cached_step(rid, sidx, sname) or {}

    def get_cached_step(self, run_id: str, step_index: int, name: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM durable_steps WHERE run_id = ? AND tenant_id = ? AND step_index = ? AND name = ? AND status = 'done'",
                (str(run_id), self._tid, int(step_index), str(name)[:120]),
            ).fetchone()
        return self._decode_step(row) if row is not None else None

    def list_steps(self, run_id: str) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM durable_steps WHERE run_id = ? AND tenant_id = ? ORDER BY step_index ASC",
                (str(run_id), self._tid),
            ).fetchall()
        return [self._decode_step(r) for r in rows]

    def suspend_for_approval(
        self,
        run_id: str,
        step_index: int,
        approval_id: str,
        tool_name: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = self._stamp()
        rid = str(run_id)
        aid = str(approval_id).strip()
        sidx = int(step_index)
        ajson = json.dumps(args or {}, ensure_ascii=False, default=str)

        def _tx() -> None:
            self._db._conn.execute(
                "INSERT INTO durable_steps(run_id, tenant_id, step_index, step_kind, name, args_json, result_json, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'approval', ?, ?, ?, 'waiting_approval', ?, ?) "
                "ON CONFLICT(run_id, step_index, name) DO UPDATE SET status='waiting_approval', result_json=excluded.result_json, updated_at=excluded.updated_at",
                (rid, self._tid, sidx, str(tool_name)[:120], ajson, json.dumps({"approval_id": aid}), ts, ts),
            )
            self._db._conn.execute(
                "UPDATE durable_runs SET status = 'waiting_approval', current_step = ?, waiting_approval_id = ?, updated_at = ? "
                "WHERE run_id = ? AND tenant_id = ?",
                (sidx, aid, ts, rid, self._tid),
            )

        self._db._write_tx(_tx)
        self._journal.write("durable_suspend", run_id=rid, wait_kind="approval", step=sidx, approval_id=aid)
        return self.get_run(rid) or {}

    def resume_approval(self, approval_id: str, approved: bool) -> dict[str, Any] | None:
        aid = str(approval_id or "").strip()
        ts = self._stamp()
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM durable_runs WHERE tenant_id = ? AND waiting_approval_id = ? AND status = 'waiting_approval'",
                (self._tid, aid),
            ).fetchone()
        if row is None:
            return None
        run = self._decode_run(row)
        rid = run["run_id"]
        sidx = int(run["current_step"])
        step_status = "approved" if approved else "denied"
        new_run_status = "running" if approved else "denied"

        def _tx() -> None:
            self._db._conn.execute(
                "UPDATE durable_steps SET status = ?, result_json = ?, updated_at = ? "
                "WHERE run_id = ? AND tenant_id = ? AND step_index = ? AND step_kind = 'approval'",
                (step_status, json.dumps({"approval_id": aid, "approved": bool(approved)}), ts, rid, self._tid, sidx),
            )
            self._db._conn.execute(
                "UPDATE durable_runs SET status = ?, waiting_approval_id = '', updated_at = ? WHERE run_id = ? AND tenant_id = ?",
                (new_run_status, ts, rid, self._tid),
            )

        self._db._write_tx(_tx)
        self._journal.write("durable_resume", run_id=rid, step=sidx, approved=bool(approved))
        return self.get_run(rid)

    def suspend_for_timer(self, run_id: str, wake_at_iso: str, reason: str = "") -> dict[str, Any]:
        ts = self._stamp()
        rid = str(run_id)

        def _tx() -> None:
            self._db._conn.execute(
                "UPDATE durable_runs SET status = 'sleeping', wake_at = ?, wake_reason = ?, updated_at = ? WHERE run_id = ? AND tenant_id = ?",
                (str(wake_at_iso), str(reason)[:240], ts, rid, self._tid),
            )

        self._db._write_tx(_tx)
        self._journal.write("durable_sleep", run_id=rid, wake_at=str(wake_at_iso)[:40])
        return self.get_run(rid) or {}

    def due_sleeping_runs(self, now_iso: str = "") -> list[dict[str, Any]]:
        cutoff = str(now_iso or self._stamp())
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM durable_runs WHERE tenant_id = ? AND status = 'sleeping' AND wake_at != '' AND wake_at <= ? ORDER BY wake_at ASC",
                (self._tid, cutoff),
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def incomplete_runs(self) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM durable_runs WHERE tenant_id = ? AND status IN ('running', 'waiting_approval', 'sleeping') ORDER BY updated_at DESC",
                (self._tid,),
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def complete_run(self, run_id: str, *, status: str = "done", output: str = "") -> None:
        ts = self._stamp()

        def _tx() -> None:
            self._db._conn.execute(
                "UPDATE durable_runs SET status = ?, output_text = ?, waiting_approval_id = '', wake_at = '', updated_at = ? "
                "WHERE run_id = ? AND tenant_id = ?",
                (str(status)[:24], str(output)[:8000], ts, str(run_id), self._tid),
            )

        self._db._write_tx(_tx)
