"""Living Temporal Knowledge Graph + Self-Distilling Procedural Skills.

Moves beyond flat bullet-list memory to a structured, time-aware Knowledge Graph + automatic
skill distillation backed by `UnifiedDB`:

  * Temporal Knowledge Graph (`KnowledgeGraph`):
      - Stores typed entities (`person`, `company`, `place`, `preference`, `project`, `commitment`)
        and temporal relation edges `(subject, predicate, object, valid_from, valid_until, superseded_by)`.
      - Automatic contradiction superseding: asserting `(owner, prefers_dentist, Dr. Patel)`
        automatically closes the prior `(owner, prefers_dentist, Dr. Lee)` edge with `valid_until = now`
        while preserving full history when asked "who was my previous dentist?".
      - Hybrid graph + FTS5/vector recall (`kg_query`) scoped strictly per `tenant_id`.
  * Self-Distilling Skills (`SkillDistiller`):
      - Records successful multi-step tool trajectories (`record_trajectory`).
      - Once a novel multi-step pattern succeeds >=2 times (or explicitly requested), synthesizes a
        verified candidate `SKILL.md` draft (validated against secret patterns via `skills.check`) for
        1-tap owner approval — so Odysseus gets measurably faster and smarter every week.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from ..skills import SkillError, check as check_skill
from .db import UnifiedDB
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec

KG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kg_edges (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    subject_type TEXT NOT NULL DEFAULT 'entity',
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    object_type TEXT NOT NULL DEFAULT 'entity',
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL DEFAULT '',
    ingested_at TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'owner',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_kg_tenant_sub ON kg_edges(tenant_id, subject, predicate);
CREATE INDEX IF NOT EXISTS idx_kg_tenant_active ON kg_edges(tenant_id, valid_until);

CREATE TABLE IF NOT EXISTS skill_trajectories (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    pattern_key TEXT NOT NULL,
    intent TEXT NOT NULL,
    tools_json TEXT NOT NULL,
    outcome TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traj_tenant_key ON skill_trajectories(tenant_id, pattern_key);
"""

# Single-valued predicates where a new fact automatically supersedes the previous active edge
SINGLE_VALUED_PREFIXES = ("prefers_", "current_", "home_", "primary_", "default_", "works_at", "lives_in", "timezone")


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split())


class KnowledgeGraph:
    """Multi-tenant temporal entity-relation graph with automatic superseding on top of UnifiedDB."""

    def __init__(self, db: UnifiedDB, tenant_id: str, journal: Journal, now: Callable[[], datetime] = datetime.now):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(KG_SCHEMA_SQL)
            kg_cols = {r["name"] for r in self._db._conn.execute("PRAGMA table_info(kg_edges)").fetchall()}
            if "ingested_at" not in kg_cols:
                self._db._conn.execute("ALTER TABLE kg_edges ADD COLUMN ingested_at TEXT NOT NULL DEFAULT ''")
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def assert_fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        *,
        subject_type: str = "entity",
        object_type: str = "entity",
        supersede: bool | None = None,
        source: str = "owner",
        note: str = "",
        event_time: str = "",
    ) -> dict[str, Any]:
        sub = _norm(subject)
        pred = _norm(predicate).lower().replace(" ", "_")
        val = _norm(obj)
        if not sub or not pred or not val:
            raise ValueError("Knowledge graph fact requires subject, predicate, and object.")
        eid = "kg_" + secrets.token_hex(4)
        ts = self._stamp()
        vfrom = str(event_time or ts).strip()
        should_supersede = supersede if supersede is not None else pred.startswith(SINGLE_VALUED_PREFIXES)
        superseded_ids: list[str] = []

        with self._db._lock:
            if should_supersede:
                old_rows = self._db._conn.execute(
                    "SELECT id FROM kg_edges WHERE tenant_id = ? AND lower(subject) = lower(?) AND predicate = ? AND valid_until = ''",
                    (self._tid, sub, pred),
                ).fetchall()
                for r in old_rows:
                    superseded_ids.append(r["id"])
                    self._db._conn.execute(
                        "UPDATE kg_edges SET valid_until = ?, superseded_by = ? WHERE id = ? AND tenant_id = ?",
                        (vfrom, eid, r["id"], self._tid),
                    )
            self._db._conn.execute(
                "INSERT INTO kg_edges(id, tenant_id, subject, subject_type, predicate, object, object_type, valid_from, ingested_at, source, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (eid, self._tid, sub, subject_type[:32], pred[:64], val[:300], object_type[:32], vfrom, ts, source[:64], _norm(note)[:240]),
            )
            self._db._conn.commit()

        # Mark superseded KG mirror rows inactive and mirror new fact into UnifiedDB hybrid memory
        for old_eid in superseded_ids:
            self._db.supersede_memory(self._tid, old_eid)
        self._db.save_memory(self._tid, f"{sub} {pred.replace('_', ' ')} {val}" + (f" ({note})" if note else ""), kind="kg", memory_id=eid)
        self._journal.write("kg", action="assert", id=eid, superseded=len(superseded_ids))
        return {"id": eid, "subject": sub, "predicate": pred, "object": val, "valid_from": vfrom, "ingested_at": ts, "superseded": superseded_ids}

    def query_as_of(
        self,
        entity_or_query: str,
        *,
        as_of_event_time: str = "",
        as_of_ingested_time: str = "",
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Bi-temporal point-in-time query over valid event window and knowledge ingestion time."""
        q = _norm(entity_or_query).lower()
        if not q:
            return []
        like = f"%{q}%"
        clauses = ["tenant_id = ?", "(lower(subject) LIKE ? OR lower(object) LIKE ? OR lower(predicate) LIKE ?)"]
        params: list[Any] = [self._tid, like, like, like]
        if as_of_event_time:
            et = str(as_of_event_time)
            clauses.append("valid_from <= ?")
            clauses.append("(valid_until = '' OR valid_until > ?)")
            params.extend([et, et])
        if as_of_ingested_time:
            it = str(as_of_ingested_time)
            clauses.append("(ingested_at = '' OR ingested_at <= ?)")
            params.append(it)
        params.append(int(limit))
        sql = f"SELECT * FROM kg_edges WHERE {' AND '.join(clauses)} ORDER BY valid_from DESC LIMIT ?"
        with self._db._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def query(self, entity_or_query: str, *, include_history: bool = False, limit: int = 12) -> list[dict[str, Any]]:
        q = _norm(entity_or_query).lower()
        if not q:
            return []
        like = f"%{q}%"
        with self._db._lock:
            if include_history:
                rows = self._db._conn.execute(
                    "SELECT * FROM kg_edges WHERE tenant_id = ? AND (lower(subject) LIKE ? OR lower(object) LIKE ? OR lower(predicate) LIKE ?) "
                    "ORDER BY valid_from DESC LIMIT ?",
                    (self._tid, like, like, like, int(limit)),
                ).fetchall()
            else:
                rows = self._db._conn.execute(
                    "SELECT * FROM kg_edges WHERE tenant_id = ? AND valid_until = '' "
                    "AND (lower(subject) LIKE ? OR lower(object) LIKE ? OR lower(predicate) LIKE ?) "
                    "ORDER BY valid_from DESC LIMIT ?",
                    (self._tid, like, like, like, int(limit)),
                ).fetchall()
        edges = [dict(r) for r in rows]
        if len(edges) < limit:
            # Supplement with hybrid semantic + FTS5 recall from UnifiedDB, excluding superseded edges when include_history=False
            seen_ids = {e["id"] for e in edges}
            superseded_ids: set[str] = set()
            if not include_history:
                with self._db._lock:
                    sup_rows = self._db._conn.execute(
                        "SELECT id FROM kg_edges WHERE tenant_id = ? AND valid_until != ''",
                        (self._tid,),
                    ).fetchall()
                superseded_ids = {r["id"] for r in sup_rows}
            for hit in self._db.search_memory(self._tid, entity_or_query, limit=limit):
                if hit["id"] not in seen_ids and hit["id"] not in superseded_ids:
                    edges.append({"id": hit["id"], "subject": hit["kind"], "predicate": "note", "object": hit["text"], "valid_from": hit["updated_at"], "valid_until": ""})
                    seen_ids.add(hit["id"])
        return edges[:limit]

    def format_edges(self, edges: list[dict[str, Any]]) -> str:
        if not edges:
            return "No matching facts in the knowledge graph."
        lines = []
        for e in edges:
            hist = f" [superseded {e['valid_until']}]" if e.get("valid_until") else ""
            lines.append(f"- [{e['id']}] {e['subject']} --{e['predicate']}--> {e['object']} (since {e['valid_from'][:10]}){hist}")
        return "\n".join(lines)

    # --- Self-Distilling Procedural Skills --------------------------------------------------------

    def record_trajectory(self, intent: str, tools_used: list[str], outcome: str) -> dict[str, Any] | None:
        """Record a successful multi-step tool sequence; returns a distilled SKILL.md candidate once seen >= 2 times."""
        clean_tools = [str(t).strip() for t in (tools_used or []) if str(t).strip()][:12]
        if len(clean_tools) < 2:
            return None
        key = "->".join(clean_tools)
        tid = "tr_" + secrets.token_hex(4)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO skill_trajectories(id, tenant_id, pattern_key, intent, tools_json, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, self._tid, key, _norm(intent)[:240], json.dumps(clean_tools), _norm(outcome)[:400], ts),
            )
            count = self._db._conn.execute(
                "SELECT COUNT(*) AS c FROM skill_trajectories WHERE tenant_id = ? AND pattern_key = ?",
                (self._tid, key),
            ).fetchone()["c"]
            self._db._conn.commit()
        if int(count) >= 2:
            return self.distill_candidate(intent, clean_tools, outcome)
        return None

    def distill_candidate(self, intent: str, tools_used: list[str], outcome: str) -> dict[str, Any] | None:
        """Synthesize a structured, secret-checked SKILL.md candidate ready for 1-tap owner approval."""
        clean_tools = [str(t).strip() for t in (tools_used or []) if str(t).strip()][:12]
        slug_base = "-".join(_norm(intent).lower().split()[:4])
        name = "".join(c if c.isalnum() or c == "-" else "-" for c in slug_base).strip("-") or "workflow-skill"
        desc = f"Automated multi-step workflow distilled from repeated successful runs: {_norm(intent)[:180]}."
        sig = " -> ".join(clean_tools)
        steps = "\n".join(
            f"{i}. Execute `{t}` cleanly and verify its post-condition/output before proceeding."
            for i, t in enumerate(clean_tools, start=1)
        )
        batch_hint = ""
        if any(t in ("run_code", "render_pdf", "build_deck", "edit_artifact") for t in clean_tools):
            batch_hint = "\n\nCode Mode tip: batch intermediate parsing/filtering in one sandbox script and return only the distilled summary or final artifact."
        body = (
            f"Distilled procedure for: {_norm(intent)}\n"
            f"Pipeline: `{sig}`\n\n"
            f"Steps:\n{steps}\n\n"
            f"Expected outcome: {_norm(outcome)}"
            f"{batch_hint}\n"
            "Always respect approval gates and verify details with the owner if anything is ambiguous."
        )
        try:
            sname, sdesc, sbody = check_skill(name, desc, body)
        except SkillError:
            return None
        return {"name": sname, "description": sdesc, "body": sbody, "tools": clean_tools}

    def register_into(self, registry: CapabilityRegistry, tainted_fn: Callable[[str], list[str]] | None = None) -> None:
        tcheck = tainted_fn or (lambda _txt: [])
        registry.register(CapabilitySpec(
            name="kg_assert",
            description=(
                "Record a structured temporal fact or relationship in the owner's Knowledge Graph "
                "(subject, predicate, object). Single-valued preferences/roles automatically supersede older values while keeping history."
            ),
            schema={
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "Entity name (e.g. 'Owner', 'Alice Chen', 'Kyoto Trip')."},
                    "predicate": {"type": "string", "description": "Relationship or attribute (e.g. 'prefers_airline', 'works_at', 'owes_deliverable')."},
                    "object": {"type": "string", "description": "Target value or entity."},
                    "supersede": {"type": "boolean", "description": "Optional override: true replaces previous active edge for (subject, predicate)."},
                    "note": {"type": "string", "description": "Optional short context note."},
                },
                "required": ["subject", "predicate", "object"],
            },
            handler=lambda a: self._handle_assert(a),
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('subject', '')} {a.get('predicate', '')} {a.get('object', '')}") else ALLOW,
            describe=lambda a: (
                f"Save this relationship to your Knowledge Graph?\n\n"
                f"{a.get('subject')} --{a.get('predicate')}--> {a.get('object')}\n\n"
                "Asking because outside material was read in this task."
            ),
        ))
        registry.register(CapabilitySpec(
            name="kg_query",
            description="Query the owner's Temporal Knowledge Graph and hybrid semantic memory for entities, relationships, preferences, or historical changes.",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Entity name, topic, or question."},
                    "include_history": {"type": "boolean", "description": "Set true to include superseded historical facts."},
                },
                "required": ["query"],
            },
            handler=lambda a: self._handle_query(a),
            risk=READ,
        ))

    async def _handle_assert(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            res = self.assert_fact(
                args.get("subject", ""),
                args.get("predicate", ""),
                args.get("object", ""),
                supersede=args.get("supersede"),
                note=str(args.get("note") or ""),
            )
        except ValueError as e:
            return _err(str(e))
        sup = f" (superseded {len(res['superseded'])} older fact(s))" if res["superseded"] else ""
        return _ok(f"Recorded [{res['id']}]: {res['subject']} --{res['predicate']}--> {res['object']}{sup}.")

    async def _handle_query(self, args: dict[str, Any]) -> dict[str, Any]:
        edges = self.query(args.get("query", ""), include_history=bool(args.get("include_history")))
        return _ok(self.format_edges(edges))


PROMPT = (
    "Temporal Knowledge Graph. Use kg_assert to record lasting structured relationships, commitments, and preferences "
    "(e.g. Owner --prefers_airline--> ANA; changing a preference automatically supersedes the old one while keeping history). "
    "Use kg_query (with include_history=true for past changes) whenever recalling people, preferences, or commitments."
)
