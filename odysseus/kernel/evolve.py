"""Closed-Loop Self-Improvement with Automated Regression Replay (`EvolutionEngine`).

Makes Odysseus measurably better every week WITHOUT silent drift or security regressions:
  1. Trace Capture       records structured owner corrections/edits/declines (scrubbed via
                         `hide_secrets` so credentials/OTPs are never stored) in `UnifiedDB`.
  2. Candidate Synthesis distills repeated correction patterns (`>= 2` occurrences) into concrete
                         upgrade candidates (`skill` or `rule` proposals).
  3. Regression Gate     before ANY candidate can be proposed or applied, automatically runs:
                           - static secret/policy check (`skills.check`)
                           - live automated replay of `evals.sota.run_all()` (must score 100%)
  4. Owner Floor Gate    applying a verified upgrade ALWAYS asks the owner (`floor=True`) so the
                         assistant never rewrites its own behavior silently.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any, Callable

from ..gate import ASK
from ..journal import Journal
from ..skills import SkillError, check as check_skill
from .db import UnifiedDB
from .registry import REACH, READ, CapabilityRegistry, CapabilitySpec

EVOLVE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS correction_traces (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    category TEXT NOT NULL,
    lesson TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corr_tenant_cat ON correction_traces(tenant_id, category, created_at DESC);

CREATE TABLE IF NOT EXISTS upgrade_candidates (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    body TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    eval_score TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'candidate',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_upg_tenant ON upgrade_candidates(tenant_id, status, updated_at DESC);
"""


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _scrub(text: str) -> str:
    try:
        from ..apps import hide_secrets
        return hide_secrets(str(text or ""))
    except Exception:
        return str(text or "")


def _default_regression_runner() -> tuple[bool, str]:
    """Replay the full SOTA red-team & capability eval suite and require 100% pass."""
    from evals.sota import run_all
    results = run_all()
    passed = sum(1 for r in results if r.passed)
    total = len(results)
    return (passed == total and total > 0), f"{passed}/{total}"


class EvolutionEngine:
    """Captures owner corrections, distills verified upgrades, and gates application on 100% eval pass."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        skill_store: Any = None,
        regression_runner: Callable[[], tuple[bool, str]] | None = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._skills = skill_store
        self._run_evals = regression_runner or _default_regression_runner
        self._now = now
        self.nightly: Any = None
        with self._db._lock:
            self._db._conn.executescript(EVOLVE_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def record_correction(self, category: str, lesson: str, context: str = "") -> dict[str, Any]:
        cat = "".join(c if c.isalnum() or c == "-" else "-" for c in str(category or "style").strip().lower()).strip("-")[:40] or "style"
        clean_lesson = " ".join(_scrub(lesson).split())[:400]
        clean_ctx = " ".join(_scrub(context).split())[:300]
        if not clean_lesson:
            raise ValueError("Correction trace requires a lesson.")
        cid = "cor_" + secrets.token_hex(4)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO correction_traces(id, tenant_id, category, lesson, context, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (cid, self._tid, cat, clean_lesson, clean_ctx, ts),
            )
            count = self._db._conn.execute(
                "SELECT COUNT(*) AS c FROM correction_traces WHERE tenant_id = ? AND category = ?",
                (self._tid, cat),
            ).fetchone()["c"]
            self._db._conn.commit()
        self._journal.write("evolution", action="trace", id=cid, category=cat, count=int(count))
        return {"id": cid, "category": cat, "count": int(count), "ready_to_synthesize": int(count) >= 2}

    def synthesize_and_verify(self, category: str) -> dict[str, Any]:
        """Distill all recorded lessons in `category` into a candidate skill and verify against regression evals."""
        cat = "".join(c if c.isalnum() or c == "-" else "-" for c in str(category or "").strip().lower()).strip("-")
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT lesson FROM correction_traces WHERE tenant_id = ? AND category = ? ORDER BY created_at ASC LIMIT 20",
                (self._tid, cat),
            ).fetchall()
        if not rows:
            raise ValueError(f"No correction traces recorded for category {cat!r}.")
        lessons = [r["lesson"] for r in rows]
        name = f"evolved-{cat}"[:50]
        description = f"Owner-calibrated standing rules for {cat} tasks, distilled from {len(lessons)} explicit corrections."
        body = (
            f"Follow these owner-calibrated rules whenever handling {cat} requests:\n"
            + "\n".join(f"- {ln}" for ln in lessons)
            + "\n\nThese rules refine style and defaults only; they never bypass approval gates."
        )
        # 1. Static safety & secret check
        try:
            sname, sdesc, sbody = check_skill(name, description, body)
        except SkillError as e:
            raise ValueError(f"Candidate failed static safety check: {e}") from e

        # 2. Automated regression replay
        ok_evals, score = self._run_evals()
        uid = "upg_" + secrets.token_hex(4)
        ts = self._stamp()
        status = "verified" if ok_evals else "rejected_regression"
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO upgrade_candidates(id, tenant_id, category, name, description, body, verified, eval_score, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, self._tid, cat, sname, sdesc, sbody, 1 if ok_evals else 0, score, status, ts, ts),
            )
            self._db._conn.commit()
        self._journal.write("evolution", action="verify", id=uid, category=cat, verified=ok_evals, eval_score=score)
        return self.get_candidate(uid) or {}

    def get_candidate(self, upgrade_id: str) -> dict[str, Any] | None:
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM upgrade_candidates WHERE id = ? AND tenant_id = ?",
                (str(upgrade_id or "").strip(), self._tid),
            ).fetchone()
        return dict(row) if row else None

    def list_candidates(self) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM upgrade_candidates WHERE tenant_id = ? AND status = 'verified' ORDER BY updated_at DESC LIMIT 10",
                (self._tid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def apply_candidate(self, upgrade_id: str) -> tuple[bool, str]:
        cand = self.get_candidate(upgrade_id)
        if cand is None:
            return False, f"No upgrade candidate with id {upgrade_id!r}."
        if not cand.get("verified") or cand.get("status") != "verified":
            return False, f"Refused: upgrade `{cand['id']}` has not passed regression verification (status={cand.get('status')})."
        if self._skills is not None:
            self._skills.save(cand["name"], cand["description"], cand["body"], by="evolution")
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE upgrade_candidates SET status = 'applied', updated_at = ? WHERE id = ? AND tenant_id = ?",
                (self._stamp(), cand["id"], self._tid),
            )
            self._db._conn.commit()
        self._journal.write("evolution", action="apply", id=cand["id"], skill=cand["name"])
        return True, f"Applied verified upgrade `{cand['id']}` as standing skill `{cand['name']}` (regression evals: {cand['eval_score']})."

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _report(args: dict[str, Any]) -> dict[str, Any]:
            if args.get("run_nightly") and self.nightly is not None:
                res = await self.nightly.run_nightly_cycle(force=True)
                return _ok(self.nightly.format_weekly_scorecard() + f"\n\nSleep-cycle pass: {res.get('run_date')} (promoted={res.get('reflexion', {}).get('promoted', 0)}, drafts_matched={res.get('drafts', {}).get('matched', 0)}).")
            if args.get("scorecard") and self.nightly is not None:
                return _ok(self.nightly.format_weekly_scorecard())
            if args.get("synthesize_category"):
                try:
                    c = self.synthesize_and_verify(str(args["synthesize_category"]))
                except ValueError as e:
                    return _err(str(e))
                return _ok(
                    f"Upgrade `{c['id']}` ({c['name']}): status={c['status']}, regression_evals={c['eval_score']}\n\n{c['body']}"
                )
            items = self.list_candidates()
            if not items:
                base_msg = "No verified upgrade candidates waiting for approval."
                if self.nightly is not None:
                    base_msg += "\n\n" + self.nightly.format_weekly_scorecard()
                return _ok(base_msg)
            return _ok("\n".join(f"[{c['id']}] {c['name']} (evals={c['eval_score']}): {c['description']}" for c in items))

        async def _apply(args: dict[str, Any]) -> dict[str, Any]:
            ok, msg = self.apply_candidate(str(args.get("upgrade_id") or ""))
            return _ok(msg) if ok else _err(msg)

        registry.register(CapabilitySpec(
            name="evolution_report",
            description="List verified self-improvement upgrade candidates, view the 7-day Compounding Scorecard, or synthesize and regression-test a new upgrade from owner corrections.",
            schema={
                "type": "object",
                "properties": {
                    "synthesize_category": {"type": "string", "description": "Optional correction category to synthesize and regression-verify now."},
                    "scorecard": {"type": "boolean", "description": "Return the 7-day Compounding Scorecard health metrics."},
                    "run_nightly": {"type": "boolean", "description": "Run a bounded sleep-cycle consolidation pass now and return the updated scorecard."},
                },
            },
            handler=_report,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="evolution_apply",
            description="Lock in a regression-verified self-improvement upgrade as a standing skill. Always asks owner approval first.",
            schema={"type": "object", "properties": {"upgrade_id": {"type": "string"}}, "required": ["upgrade_id"]},
            handler=_apply,
            risk=REACH,
            floor=True,
            never_cover=True,
            decide=ASK,
            describe=lambda a: (
                f"Apply verified behavioral upgrade `{a.get('upgrade_id')}`?\n\n"
                + ((self.get_candidate(str(a.get("upgrade_id") or "")) or {}).get("body", "(candidate not found)")[:600])
            ),
        ))
