"""Transactional Action Bundles with Cryptographic Pinning & Saga Rollback (`ActionBundleEngine`).

Solves approval fatigue AND partial-failure hazards for complex multi-step real-world errands:
  * Single 1-tap approval  compiles N tool steps into ONE code-rendered Impact Diff card
                           (total USD, external recipients, reversibility count) instead of N prompts.
  * SHA-256 plan pinning   hashes the exact canonical JSON of every `(tool, args)` step; execution
                           re-verifies the digest and refuses on any mutation or tamper.
  * Saga compensation      if step k fails mid-flight, automatically executes registered rollback
                           compensations in reverse order (k-1 .. 0) — e.g. voiding a virtual card
                           or deleting a tentative calendar event — and logs every step in UnifiedDB.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime
from typing import Any, Awaitable, Callable

from ..gate import ASK
from ..journal import Journal
from ..redact import redact_secrets
from .db import UnifiedDB
from .registry import REACH, READ, CapabilityRegistry, CapabilitySpec

BUNDLE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS action_bundles (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    total_usd REAL NOT NULL DEFAULT 0.0,
    steps_json TEXT NOT NULL,
    results_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bundles_tenant ON action_bundles(tenant_id, updated_at DESC);
"""

MAX_BUNDLE_STEPS = 12
ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def bundle_digest(title: str, steps: list[dict[str, Any]]) -> str:
    canonical = json.dumps({"title": title, "steps": steps}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ActionBundleEngine:
    """Proposes, cryptographically pins, executes, and saga-rolls-back multi-step Action Bundles."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        executor: ToolExecutor | None = None,
        *,
        receipts: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._executor = executor
        self._receipts = receipts
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(BUNDLE_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def propose(self, title: str, raw_steps: list[dict[str, Any]]) -> dict[str, Any]:
        clean_title = " ".join(str(title or "").split())[:140]
        if not clean_title:
            raise ValueError("Action bundle requires a title.")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError("Action bundle requires at least one step.")
        if len(raw_steps) > MAX_BUNDLE_STEPS:
            raise ValueError(f"At most {MAX_BUNDLE_STEPS} steps per bundle.")

        steps: list[dict[str, Any]] = []
        total_usd = 0.0
        for idx, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict) or not str(raw.get("tool") or "").strip():
                raise ValueError(f"Step {idx} must include a non-empty `tool` name.")
            usd = max(0.0, float(raw.get("estimated_usd") or 0.0))
            total_usd += usd
            step = {
                "id": str(raw.get("id") or f"s{idx}"),
                "tool": str(raw["tool"]).strip(),
                "arguments": raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {},
                "estimated_usd": round(usd, 2),
                "compensate_tool": str(raw.get("compensate_tool") or "").strip(),
                "compensate_args": raw.get("compensate_args") if isinstance(raw.get("compensate_args"), dict) else {},
                "summary": " ".join(str(raw.get("summary") or raw.get("description") or raw["tool"]).split())[:140],
            }
            steps.append(step)

        bid = "bnd_" + secrets.token_hex(4)
        digest = bundle_digest(clean_title, steps)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO action_bundles(id, tenant_id, title, sha256, status, total_usd, steps_json, results_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'proposed', ?, ?, '[]', ?, ?)",
                (bid, self._tid, clean_title, digest, round(total_usd, 2), json.dumps(steps, ensure_ascii=False), ts, ts),
            )
            self._db._conn.commit()
        self._journal.write("bundle", action="propose", id=bid, steps=len(steps), total_usd=round(total_usd, 2))
        return self.get(bid) or {}

    def get(self, bundle_id: str) -> dict[str, Any] | None:
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM action_bundles WHERE id = ? AND tenant_id = ?",
                (str(bundle_id or "").strip(), self._tid),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["steps"] = json.loads(d.pop("steps_json") or "[]")
        d["results"] = json.loads(d.pop("results_json") or "[]")
        return d

    def list_recent(self, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM action_bundles WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                (self._tid, max(1, min(50, int(limit)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["steps"] = json.loads(d.pop("steps_json") or "[]")
            d["results"] = json.loads(d.pop("results_json") or "[]")
            out.append(d)
        return out

    async def rollback(self, bundle_id: str) -> tuple[bool, str]:
        """Manually trigger reverse-order Saga Rollback on a completed Action Bundle (1-tap Undo)."""
        b = self.get(bundle_id)
        if b is None:
            return False, f"No action bundle with id {bundle_id!r}."
        if b["status"] != "completed":
            return False, f"Bundle `{b['id']}` cannot be undone (status: {b['status']})."
        if self._executor is None:
            return False, "No bundle executor is configured."
        reversible = [s for s in b["steps"] if s.get("compensate_tool")]
        if not reversible:
            return False, f"Bundle `{b['id']}` has no reversible rollback steps."
        rollback_log: list[dict[str, Any]] = []
        rollback_ok = True
        for done_step in reversed(reversible):
            ctool = done_step["compensate_tool"]
            try:
                cok, cout = await self._executor(ctool, done_step.get("compensate_args") or {})
            except Exception as e:
                cok, cout = False, f"{type(e).__name__}: {e}"
            rollback_log.append({"for_step": done_step["id"], "tool": ctool, "ok": cok, "output": str(cout)[:300]})
            if self._receipts is not None:
                try:
                    self._receipts.record(
                        ctool, done_step.get("compensate_args") or {}, str(cout)[:800],
                        status="rolled_back" if cok else "failed",
                        action_summary=f"Rollback {done_step['id']} ({b['id']})",
                        verification_reason="ok" if cok else "rollback_failed",
                        evidence={"bundle_id": b["id"], "for_step": done_step["id"]},
                    )
                except Exception:
                    pass
            if not cok:
                rollback_ok = False
        final_status = "rolled_back" if rollback_ok else "partial_rollback_failed"
        all_res = list(b["results"]) + [{"manual_rollback": rollback_log}]
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE action_bundles SET status = ?, results_json = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (final_status, json.dumps(all_res, ensure_ascii=False), self._stamp(), b["id"], self._tid),
            )
            self._db._conn.commit()
        self._journal.write("bundle", action="manual_rollback", id=b["id"], status=final_status, rollbacks=len(rollback_log))
        self._db.audit(self._tid, "bundle_undo", tool=b["id"], verdict=final_status, meta={"rollbacks": len(rollback_log)})
        ok_n = sum(1 for r in rollback_log if r["ok"])
        return rollback_ok, f"Undid {ok_n}/{len(rollback_log)} step(s) for `{b['title']}` ({final_status})."

    def describe_bundle(self, args: dict[str, Any]) -> str:
        b = self.get(str(args.get("bundle_id") or ""))
        if b is None:
            return f"Execute Action Bundle `{args.get('bundle_id')}`?\n\n(Will be refused: bundle not found.)"
        steps = b["steps"]
        rev = sum(1 for s in steps if s.get("compensate_tool"))
        lines = [
            f"Execute Action Bundle: {b['title']} ({b['id']})?",
            f"Steps: {len(steps)} | Reversible via Saga rollback: {rev}/{len(steps)} | Est. max spend: ${b['total_usd']:.2f}",
            f"SHA-256 pin: {b['sha256'][:16]}...",
            "",
        ]
        for i, s in enumerate(steps, start=1):
            raw_args = redact_secrets(json.dumps(s.get("arguments") or {}, ensure_ascii=False, sort_keys=True))
            if len(raw_args) > 220:
                raw_args = raw_args[:217] + "..."
            comp = ""
            if s.get("compensate_tool"):
                comp_args = redact_secrets(json.dumps(s.get("compensate_args") or {}, ensure_ascii=False, sort_keys=True))
                if len(comp_args) > 120:
                    comp_args = comp_args[:117] + "..."
                comp = f" [rollback: {s['compensate_tool']} args={comp_args}]"
            else:
                comp = " [irreversible]"
            lines.append(f"{i}. {s['summary']} (`{s['tool']}` args={raw_args}){comp}")
        return "\n".join(lines)

    async def execute(self, bundle_id: str, expected_sha256: str = "") -> tuple[bool, str]:
        b = self.get(bundle_id)
        if b is None:
            return False, f"No action bundle with id {bundle_id!r}."
        if b["status"] not in ("proposed",):
            return False, f"Bundle `{b['id']}` cannot be executed (current status: {b['status']})."
        recomputed = bundle_digest(b["title"], b["steps"])
        if recomputed != b["sha256"] or (expected_sha256 and expected_sha256 != b["sha256"]):
            self._journal.write("bundle", action="tamper_refused", id=b["id"])
            return False, f"Refused: bundle `{b['id']}` failed SHA-256 cryptographic pin verification."
        if self._executor is None:
            return False, "No bundle executor is configured."

        executed: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        failed_step: dict[str, Any] | None = None

        for step in b["steps"]:
            try:
                ok, out = await self._executor(step["tool"], step["arguments"])
            except Exception as e:
                ok, out = False, f"{type(e).__name__}: {e}"
            results.append({"step_id": step["id"], "tool": step["tool"], "ok": ok, "output": str(out)[:500]})
            if self._receipts is not None:
                try:
                    self._receipts.record(
                        step["tool"], step["arguments"], str(out)[:800],
                        status="verified" if ok else "failed",
                        action_summary=f"Bundle {b['id']} step {step['id']}: {step['summary']}",
                        verification_reason="ok" if ok else "bundle_step_failed",
                        evidence={"bundle_id": b["id"], "step_id": step["id"]},
                    )
                except Exception:
                    pass
            if ok:
                executed.append(step)
            else:
                failed_step = {"step": step, "error": str(out)[:400]}
                break

        rollback_log: list[dict[str, Any]] = []
        if failed_step is not None:
            # Saga Rollback: run compensating actions in reverse order for already-completed steps
            rollback_ok = True
            for done_step in reversed(executed):
                ctool = done_step.get("compensate_tool")
                if not ctool:
                    continue
                try:
                    cok, cout = await self._executor(ctool, done_step.get("compensate_args") or {})
                except Exception as e:
                    cok, cout = False, f"{type(e).__name__}: {e}"
                rollback_log.append({"for_step": done_step["id"], "tool": ctool, "ok": cok, "output": str(cout)[:300]})
                if self._receipts is not None:
                    try:
                        self._receipts.record(
                            ctool, done_step.get("compensate_args") or {}, str(cout)[:800],
                            status="rolled_back" if cok else "failed",
                            action_summary=f"Saga rollback {done_step['id']} ({b['id']})",
                            verification_reason="ok" if cok else "rollback_failed",
                            evidence={"bundle_id": b["id"], "for_step": done_step["id"]},
                        )
                    except Exception:
                        pass
                if not cok:
                    rollback_ok = False
            final_status = "rolled_back" if rollback_ok else "partial_rollback_failed"
            all_res = results + [{"rollback": rollback_log}]
        else:
            final_status = "completed"
            all_res = results

        with self._db._lock:
            self._db._conn.execute(
                "UPDATE action_bundles SET status = ?, results_json = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (final_status, json.dumps(all_res, ensure_ascii=False), self._stamp(), b["id"], self._tid),
            )
            self._db._conn.commit()
        self._journal.write("bundle", action="execute", id=b["id"], status=final_status, steps_done=len(executed), rollbacks=len(rollback_log))

        if failed_step is not None:
            rb_summary = f" Rolled back {sum(1 for r in rollback_log if r['ok'])}/{len(rollback_log)} compensating step(s)." if rollback_log else ""
            return False, (
                f"Bundle `{b['id']}` failed at step `{failed_step['step']['id']}` ({failed_step['step']['tool']}): "
                f"{failed_step['error']}.{rb_summary} Status: {final_status}."
            )
        return True, f"Bundle `{b['id']}` ({b['title']}) completed all {len(executed)} step(s) cleanly."

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _propose(args: dict[str, Any]) -> dict[str, Any]:
            try:
                b = self.propose(args.get("title", ""), args.get("steps") or [])
            except (ValueError, TypeError) as e:
                return _err(str(e))
            return _ok(
                f"Prepared dry-run Action Bundle `{b['id']}` (sha256={b['sha256'][:16]}..., est. ${b['total_usd']:.2f}).\n\n"
                + self.describe_bundle({"bundle_id": b["id"]})
                + "\n\nCall bundle_execute with this bundle_id to ask the owner for one-tap approval."
            )

        async def _execute(args: dict[str, Any]) -> dict[str, Any]:
            ok, msg = await self.execute(str(args.get("bundle_id") or ""), str(args.get("sha256") or ""))
            return _ok(msg) if ok else _err(msg)

        async def _status(args: dict[str, Any]) -> dict[str, Any]:
            b = self.get(str(args.get("bundle_id") or ""))
            if b is None:
                return _err(f"No action bundle with id {args.get('bundle_id')!r}.")
            return _ok(f"[{b['id']}] {b['title']} — {b['status']} (${b['total_usd']:.2f}, {len(b['steps'])} steps)\nResults: {json.dumps(b['results'], ensure_ascii=False)[:1500]}")

        registry.register(CapabilitySpec(
            name="bundle_propose",
            description="Compile a multi-step action plan into a dry-run, SHA-256 pinned Action Bundle with optional Saga rollback compensations. Changes nothing yet.",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short plan title."},
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "tool": {"type": "string"},
                                "arguments": {"type": "object"},
                                "summary": {"type": "string"},
                                "estimated_usd": {"type": "number"},
                                "compensate_tool": {"type": "string", "description": "Optional rollback tool if a later step fails."},
                                "compensate_args": {"type": "object"},
                            },
                            "required": ["tool"],
                        },
                    },
                },
                "required": ["title", "steps"],
            },
            handler=_propose,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="bundle_execute",
            description="Execute a previously proposed SHA-256 pinned Action Bundle in one atomic approval tap, with automatic Saga rollback if any step fails.",
            schema={
                "type": "object",
                "properties": {
                    "bundle_id": {"type": "string"},
                    "sha256": {"type": "string", "description": "Optional expected SHA-256 digest."},
                },
                "required": ["bundle_id"],
            },
            handler=_execute,
            risk=REACH,
            floor=True,
            never_cover=True,
            decide=ASK,
            describe=self.describe_bundle,
        ))
        registry.register(CapabilitySpec(
            name="bundle_status",
            description="Inspect the status and step/rollback results of an Action Bundle.",
            schema={"type": "object", "properties": {"bundle_id": {"type": "string"}}, "required": ["bundle_id"]},
            handler=_status,
            risk=READ,
        ))


PROMPT = (
    "Transactional Action Bundles. When a task requires 2 or more coordinated mutating actions (for example issuing a virtual "
    "card + booking + adding a calendar event + notifying a guest), first compile them with bundle_propose (including rollback "
    "compensations like card_close or calendar_delete), then call bundle_execute so the owner approves the entire pinned plan in one tap."
)
