"""Unified Brain Facade — Single Canonical Layer for Memory, Commitments, Voice, and Job Telemetry.

Collapses overlapping Odysseus subsystems into one clean product-level interface:
  * Unified Memory       fuses `UnifiedDB` hybrid FTS5+vector memories with `KnowledgeGraph`
                         temporal entity-relation facts into one ranked recall result.
  * Unified Commitments  merges multi-day `Goals`, `Workflows`, and open loops into one
                         prioritized commitment ledger for the owner and the Life Sweep.
  * Chief-of-Staff Voice crisp additive prompt craft that keeps chat replies short, human,
                         action-first, and directs rich matrices/itineraries to Canvas or `/p/<id>`.
  * Golden-Job Scorecard tracks real-world completion & satisfaction rates across the Top 8
                         everyday consumer jobs (the Instinct battleground).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from .db import UnifiedDB

GOLDEN_JOBS: tuple[str, ...] = (
    "inbox_triage",
    "scheduling",
    "booking_errands",
    "disruption_recovery",
    "bills_subscriptions",
    "realtime_pulse",
    "group_concierge",
    "live_voice_vision",
)

CHIEF_OF_STAFF_VOICE = """
Chief-of-Staff product craft:
- Text like a calm, sharp human Chief of Staff — never a verbose chatbot.
- Answer or act in the first 1-2 lines. Keep chat messages compact for a phone screen.
- When a task produces a multi-row comparison, itinerary, schedule matrix, or visual dashboard, render it into the Interactive Canvas (`canvas_render`) or a shareable page and give a 2-line executive takeaway in chat.
- For multi-step side effects (e.g. rebooking + emailing + calendar update), group them into a single 1-tap Action Bundle (`bundle_propose`) so the owner approves once instead of five separate popups.
- Never narrate internal tool lookups, routing, or retries. State outcomes, decisions, and clear next options only.
""".strip()


@dataclass
class UnifiedRecallHit:
    source: str     # "memory" | "knowledge_graph"
    text: str
    score: float
    meta: dict[str, Any]


class UnifiedBrain:
    """Single product-facing facade over UnifiedDB, KnowledgeGraph, Goals, Workflows, and Job Telemetry."""

    def __init__(
        self,
        db: UnifiedDB,
        *,
        tenant_id: str = "owner",
        knowledge: Any = None,
        goals: Any = None,
    ):
        self.db = db
        self.tenant_id = str(tenant_id)
        self.knowledge = knowledge
        self.goals = goals

    # --- 1. Unified Memory + Temporal Knowledge Graph --------------------------------------------

    def remember(
        self,
        text: str,
        *,
        kind: str = "fact",
        subject: str = "",
        predicate: str = "",
        obj: str = "",
        source: str = "owner",
    ) -> dict[str, Any]:
        """Persist a fact into UnifiedDB hybrid memory and (when structured) into KnowledgeGraph."""
        mid = self.db.save_memory(self.tenant_id, text, kind=kind)
        kg_result: dict[str, Any] | None = None
        if self.knowledge is not None and subject and predicate and obj:
            kg_result = self.knowledge.assert_fact(
                subject, predicate, obj, source=source
            )
        return {"memory_id": mid, "knowledge_graph": kg_result}

    def recall(self, query: str, *, limit: int = 8) -> list[UnifiedRecallHit]:
        """Fuse UnifiedDB hybrid (FTS5+vector) hits with KnowledgeGraph active entity relations."""
        hits: list[UnifiedRecallHit] = []
        seen_text: set[str] = set()

        # Temporal KnowledgeGraph facts first (structured entity relations)
        if self.knowledge is not None:
            kg_rows = self.knowledge.query(query, limit=limit)
            for idx, rel in enumerate(kg_rows or []):
                if isinstance(rel, dict) and rel.get("predicate") != "note":
                    s = str(rel.get("subject") or "")
                    p = str(rel.get("predicate") or "").replace("_", " ")
                    o = str(rel.get("object") or "")
                    txt = f"{s} {p} {o}".strip()
                    if not txt:
                        continue
                    key = txt.lower()
                    if key not in seen_text:
                        seen_text.add(key)
                        hits.append(UnifiedRecallHit(
                            source="knowledge_graph",
                            text=txt,
                            score=round(0.03 / (1.0 + idx * 0.25), 5),
                            meta=rel,
                        ))

        # Hybrid FTS5 + Vector memory search
        for row in self.db.search_memory(self.tenant_id, query, limit=limit):
            if row.get("kind") == "kg":
                continue
            txt = str(row.get("text") or "").strip()
            if not txt:
                continue
            key = txt.lower()
            if key not in seen_text:
                seen_text.add(key)
                hits.append(UnifiedRecallHit(
                    source="memory",
                    text=txt,
                    score=float(row.get("score") or 0.0) + 0.01,
                    meta={"id": row.get("id"), "kind": row.get("kind"), "updated_at": row.get("updated_at")},
                ))

        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    # --- 2. Unified Commitments (Goals + Workflows) ----------------------------------------------

    def active_commitments(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return one deduplicated list of active goals and scheduled/event workflows."""
        items: list[dict[str, Any]] = []
        seen_titles: set[str] = set()

        # Durable Workflows in UnifiedDB
        for wf in self.db.list_workflows(self.tenant_id, include_closed=False):
            title = str(wf.get("title") or "").strip()
            key = title.lower()
            if key and key not in seen_titles:
                seen_titles.add(key)
                items.append({
                    "id": wf["id"],
                    "source": "workflow",
                    "kind": wf.get("kind", "workflow"),
                    "title": title,
                    "status": wf.get("status", "active"),
                    "next_wake_at": wf.get("next_wake_at", ""),
                    "updated_at": wf.get("updated_at", ""),
                })

        # Persistent multi-day Goals (if GoalStore attached)
        if self.goals is not None and hasattr(self.goals, "list"):
            for g in self.goals.list(include_closed=False):
                title = str(g.get("title", "") if isinstance(g, dict) else getattr(g, "title", "")).strip()
                gid = str(g.get("id", "") if isinstance(g, dict) else getattr(g, "id", ""))
                status = str(g.get("status", "active") if isinstance(g, dict) else getattr(g, "status", "active"))
                wake = str(g.get("wake_at", "") if isinstance(g, dict) else getattr(g, "wake_at", ""))
                key = title.lower()
                if key and key not in seen_titles:
                    seen_titles.add(key)
                    items.append({
                        "id": gid,
                        "source": "goal",
                        "kind": "goal",
                        "title": title,
                        "status": status,
                        "next_wake_at": wake,
                        "updated_at": str(g.get("updated_at", "") if isinstance(g, dict) else getattr(g, "updated", "")),
                    })

        return items[:limit]

    # --- 3. Golden-Job Reliability Scorecard -----------------------------------------------------

    def record_job_outcome(
        self,
        job: str,
        *,
        success: bool,
        latency_s: float = 0.0,
        tools_used: int = 0,
        note: str = "",
    ) -> None:
        """Record an end-to-end outcome for one of the Top 8 Golden Daily Jobs."""
        jname = job if job in GOLDEN_JOBS else "other"
        self.db.audit(
            self.tenant_id,
            "golden_job",
            tool=jname,
            verdict="ok" if success else "fail",
            meta={"latency_s": round(float(latency_s), 2), "tools_used": int(tools_used), "note": note[:200]},
        )

    def golden_scorecard(self, *, days: int = 30) -> dict[str, Any]:
        """Compute live completion rate and latency across the Top 8 Golden Jobs."""
        cutoff = time.time() - max(1, int(days)) * 86400
        per_job: dict[str, dict[str, Any]] = {
            j: {"runs": 0, "ok": 0, "success_rate": None, "avg_latency_s": None, "_lat_sum": 0.0}
            for j in GOLDEN_JOBS
        }
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT tool, verdict, meta_json FROM audit_log "
                "WHERE tenant_id = ? AND kind = 'golden_job' AND ts >= ?",
                (self.tenant_id, cutoff),
            ).fetchall()
        total_runs = 0
        total_ok = 0
        for r in rows:
            j = str(r["tool"] or "")
            if j not in per_job:
                continue
            entry = per_job[j]
            entry["runs"] += 1
            total_runs += 1
            if str(r["verdict"]) == "ok":
                entry["ok"] += 1
                total_ok += 1
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except ValueError:
                meta = {}
            entry["_lat_sum"] += float(meta.get("latency_s") or 0.0)

        clean_jobs: dict[str, dict[str, Any]] = {}
        for j, e in per_job.items():
            runs = e["runs"]
            clean_jobs[j] = {
                "runs": runs,
                "ok": e["ok"],
                "success_rate": round(e["ok"] / runs, 3) if runs else None,
                "avg_latency_s": round(e["_lat_sum"] / runs, 2) if runs else None,
            }
        return {
            "window_days": days,
            "total_runs": total_runs,
            "overall_success_rate": round(total_ok / total_runs, 3) if total_runs else None,
            "jobs": clean_jobs,
        }
