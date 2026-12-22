"""Universal Bi-Temporal Personal Life & Contact Graph (`LifeGraph`).

Horizontal core-kernel memory graph available to EVERY Odysseus user (zero VC pack
dependency). Tracks people, organizations, places, and relationships across life
(friends, family, colleagues, doctors, vendors, clients, collaborators) with:

  * Immutable identifiers   email, phone, handle, LinkedIn URL, aliases
  * Bi-temporal assertions  single-valued facts (`lives_in`, `works_at`, `role`,
                            `relation`, `phone`, `status`) automatically supersede
                            prior active values with `(valid_from, valid_until, superseded_by)`
  * Idempotent interactions multi-channel touch log (`dedup_key`) with 180d
                            exponential-decay `relationship_score` (0..100)
  * Reversible merges       lossless `merge_entities` / `unmerge_entity`
  * FTS5 recall & ambient   fast search, follow-up due surfacing, city matching
                            for travel serendipity, and Gmail/Calendar ingestion
"""
from __future__ import annotations

from datetime import datetime
from email.utils import getaddresses
import hashlib
import json
import math
import re
import secrets
from typing import Any, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from .db import UnifiedDB
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec

LIFE_GRAPH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS life_entities (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'person',
    canonical_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'contact',
    organization TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    follow_up_at TEXT NOT NULL DEFAULT '',
    importance_score INTEGER NOT NULL DEFAULT 50,
    relationship_score REAL NOT NULL DEFAULT 0.0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    merged_into TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_touched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_le_tenant_status ON life_entities(tenant_id, merged_into, status, last_touched_at DESC);
CREATE INDEX IF NOT EXISTS idx_le_tenant_city ON life_entities(tenant_id, merged_into, city);
CREATE INDEX IF NOT EXISTS idx_le_tenant_followup ON life_entities(tenant_id, merged_into, follow_up_at);

CREATE TABLE IF NOT EXISTS life_identifiers (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    norm_value TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, kind, norm_value)
);
CREATE INDEX IF NOT EXISTS idx_li_entity ON life_identifiers(tenant_id, entity_id);

CREATE TABLE IF NOT EXISTS life_assertions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object_val TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_la_entity_pred ON life_assertions(tenant_id, entity_id, predicate, valid_until);

CREATE TABLE IF NOT EXISTS life_interactions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    happened_at TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'chat',
    dedup_key TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    depth_weight REAL NOT NULL DEFAULT 0.6,
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_lint_entity_time ON life_interactions(tenant_id, entity_id, happened_at DESC);

CREATE TABLE IF NOT EXISTS life_merge_log (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    winner_id TEXT NOT NULL,
    loser_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    merged_at TEXT NOT NULL,
    reversed_at TEXT NOT NULL DEFAULT ''
);

CREATE VIRTUAL TABLE IF NOT EXISTS life_fts USING fts5(
    entity_id UNINDEXED,
    tenant_id UNINDEXED,
    content,
    tokenize='porter unicode61'
);
"""

PROMPT = (
    "Universal Life & Contact Graph. Use `contact_upsert` to record or update any person, organization, city, "
    "fact, or follow-up date across work and personal life (bi-temporal facts automatically supersede old values). "
    "Use `contact_recall` to search contacts or due follow-ups, `contact_history` for full timelines, and "
    "`contact_merge` to merge duplicate records (or reverse a prior merge)."
)

_SINGLE_VALUED: frozenset[str] = frozenset({
    "lives_in", "city", "works_at", "organization", "role", "relation",
    "phone", "primary_email", "status",
})
_AUTO_EMAIL_RE = re.compile(
    r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|postmaster|bounces?|notifications?@|"
    r"alerts?@|newsletter|digest|marketing|billing|receipts?|automated)",
    re.I,
)
_FREEMAIL = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com",
    "hotmail.com", "live.com", "icloud.com", "me.com", "proton.me", "protonmail.com",
})
_HALF_LIFE_DAYS = 180.0


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _clean(val: Any, limit: int = 220) -> str:
    return " ".join(str(val or "").split())[:limit]


def _norm_name(name: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(name or "").lower()))


def _norm_ident(kind: str, val: str) -> str:
    s = str(val or "").strip().lower()
    if not s:
        return ""
    if kind == "phone":
        digits = re.sub(r"\D+", "", s)
        return digits[-12:] if len(digits) >= 7 else ""
    if kind in ("handle", "x", "github"):
        return s.lstrip("@")
    if kind == "linkedin":
        m = re.search(r"linkedin\.com/in/([a-z0-9_.-]+)", s)
        return m.group(1) if m else s.rstrip("/")
    return s


def _org_from_email(email: str) -> str:
    if "@" not in email:
        return ""
    dom = email.rsplit("@", 1)[-1].lower()
    if not dom or dom in _FREEMAIL or "." not in dom:
        return ""
    return dom.split(".", 1)[0].replace("-", " ").title()


def _parse_iso(raw: str, ref: datetime) -> datetime:
    s = str(raw or "").strip()
    if not s:
        return ref
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None and ref.tzinfo is None:
            return dt.replace(tzinfo=None)
        if dt.tzinfo is None and ref.tzinfo is not None:
            return dt.replace(tzinfo=ref.tzinfo)
        return dt
    except ValueError:
        return ref


class LifeGraph:
    """Bi-temporal personal contact & life graph backed by UnifiedDB + FTS5."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        knowledge: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._kg = knowledge
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(LIFE_GRAPH_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _root_id_locked(self, entity_id: str) -> str:
        cur = str(entity_id or "").strip()
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            row = self._db._conn.execute(
                "SELECT merged_into FROM life_entities WHERE id = ? AND tenant_id = ?",
                (cur, self._tid),
            ).fetchone()
            if row is None or not row["merged_into"]:
                return cur
            cur = str(row["merged_into"])
        return cur

    def _resolve_locked(self, ref: str = "", *, name: str = "", organization: str = "", identifiers: list[tuple[str, str]] | None = None) -> str:
        # 1. Exact entity id
        r = str(ref or "").strip()
        if r:
            row = self._db._conn.execute(
                "SELECT id FROM life_entities WHERE id = ? AND tenant_id = ?",
                (r, self._tid),
            ).fetchone()
            if row is not None:
                return self._root_id_locked(str(row["id"]))

        # 2. Exact identifier match (email, phone, linkedin, handle, alias)
        for kind, raw_val in (identifiers or []):
            nv = _norm_ident(kind, raw_val)
            if not nv:
                continue
            row = self._db._conn.execute(
                "SELECT entity_id FROM life_identifiers WHERE tenant_id = ? AND kind = ? AND norm_value = ? LIMIT 1",
                (self._tid, kind, nv),
            ).fetchone()
            if row is not None:
                return self._root_id_locked(str(row["entity_id"]))

        # 3. Single-ref lookup across identifier norm_value or normalized name
        if r:
            rl = r.lower()
            for kind_try in ("email", "phone", "linkedin", "handle", "alias"):
                nv = _norm_ident(kind_try, rl)
                if not nv:
                    continue
                row = self._db._conn.execute(
                    "SELECT entity_id FROM life_identifiers WHERE tenant_id = ? AND kind = ? AND norm_value = ? LIMIT 1",
                    (self._tid, kind_try, nv),
                ).fetchone()
                if row is not None:
                    return self._root_id_locked(str(row["entity_id"]))
            nn = _norm_name(r)
            if nn:
                row = self._db._conn.execute(
                    "SELECT id FROM life_entities WHERE tenant_id = ? AND merged_into = '' AND normalized_name = ? LIMIT 1",
                    (self._tid, nn),
                ).fetchone()
                if row is not None:
                    return str(row["id"])

        # 4. Normalized (name, organization) or exact unique name
        nn = _norm_name(name)
        if nn:
            org_l = _clean(organization, 100).lower()
            if org_l:
                row = self._db._conn.execute(
                    "SELECT id FROM life_entities WHERE tenant_id = ? AND merged_into = '' "
                    "AND normalized_name = ? AND LOWER(organization) = ? LIMIT 1",
                    (self._tid, nn, org_l),
                ).fetchone()
                if row is not None:
                    return str(row["id"])
            rows = self._db._conn.execute(
                "SELECT id FROM life_entities WHERE tenant_id = ? AND merged_into = '' AND normalized_name = ? LIMIT 2",
                (self._tid, nn),
            ).fetchall()
            if len(rows) == 1:
                return str(rows[0]["id"])
        return ""

    def _add_ident_locked(self, entity_id: str, kind: str, value: str, source_ref: str = "") -> None:
        raw = _clean(value, 200)
        nv = _norm_ident(kind, raw)
        if not raw or not nv:
            return
        self._db._conn.execute(
            "INSERT OR IGNORE INTO life_identifiers(id, tenant_id, entity_id, kind, value, norm_value, source_ref, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("li_" + secrets.token_hex(4), self._tid, entity_id, kind[:24], raw, nv[:180], _clean(source_ref, 120), self._stamp()),
        )

    def _assert_locked(
        self,
        entity_id: str,
        predicate: str,
        object_val: str,
        *,
        valid_from: str = "",
        source_ref: str = "",
        note: str = "",
        supersede: bool | None = None,
    ) -> str | None:
        pred = _clean(predicate, 48).lower().replace(" ", "_")
        val = _clean(object_val, 260)
        if not pred or not val:
            return None
        ts = self._stamp()
        vfrom = _clean(valid_from, 32) or ts
        do_sup = pred in _SINGLE_VALUED if supersede is None else bool(supersede)
        existing = self._db._conn.execute(
            "SELECT id, object_val FROM life_assertions "
            "WHERE tenant_id = ? AND entity_id = ? AND predicate = ? AND valid_until = ''",
            (self._tid, entity_id, pred),
        ).fetchall()
        for ex in existing:
            if str(ex["object_val"]).strip().lower() == val.lower():
                return str(ex["id"])
        aid = "la_" + secrets.token_hex(4)
        if do_sup:
            for ex in existing:
                self._db._conn.execute(
                    "UPDATE life_assertions SET valid_until = ?, superseded_by = ? WHERE id = ? AND tenant_id = ?",
                    (vfrom, aid, ex["id"], self._tid),
                )
        self._db._conn.execute(
            "INSERT INTO life_assertions(id, tenant_id, entity_id, predicate, object_val, valid_from, valid_until, observed_at, source_ref, superseded_by, note) "
            "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, '', ?)",
            (aid, self._tid, entity_id, pred, val, vfrom, ts, _clean(source_ref, 120), _clean(note, 200)),
        )
        # Keep top-level column mirrored cleanly for fast SQL filtering
        col_map = {"lives_in": "city", "city": "city", "works_at": "organization", "organization": "organization", "role": "role", "relation": "relation", "status": "status"}
        if pred in col_map:
            self._db._conn.execute(
                f"UPDATE life_entities SET {col_map[pred]} = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (val, ts, entity_id, self._tid),
            )
        return aid

    def _recompute_score_locked(self, entity_id: str) -> float:
        ref = self._now()
        rows = self._db._conn.execute(
            "SELECT happened_at, depth_weight FROM life_interactions WHERE tenant_id = ? AND entity_id = ? ORDER BY happened_at DESC LIMIT 80",
            (self._tid, entity_id),
        ).fetchall()
        score = 0.0
        latest = ""
        for r in rows:
            ts_s = str(r["happened_at"] or "")
            if ts_s > latest:
                latest = ts_s
            days = max(0.0, (ref - _parse_iso(ts_s, ref)).total_seconds() / 86400.0)
            decay = math.exp(-math.log(2.0) * days / _HALF_LIFE_DAYS)
            score += float(r["depth_weight"] or 0.6) * 28.0 * decay
        bounded = round(min(100.0, score), 1)
        if latest:
            self._db._conn.execute(
                "UPDATE life_entities SET relationship_score = ?, last_touched_at = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (bounded, latest, self._stamp(), entity_id, self._tid),
            )
        else:
            self._db._conn.execute(
                "UPDATE life_entities SET relationship_score = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (bounded, self._stamp(), entity_id, self._tid),
            )
        return bounded

    def _refresh_fts_locked(self, entity_id: str) -> None:
        self._db._conn.execute("DELETE FROM life_fts WHERE entity_id = ? AND tenant_id = ?", (entity_id, self._tid))
        row = self._db._conn.execute(
            "SELECT * FROM life_entities WHERE id = ? AND tenant_id = ?",
            (entity_id, self._tid),
        ).fetchone()
        if row is None or row["merged_into"]:
            return
        idents = [str(r["value"]) for r in self._db._conn.execute(
            "SELECT value FROM life_identifiers WHERE tenant_id = ? AND entity_id = ?", (self._tid, entity_id)
        ).fetchall()]
        asserts = [f"{r['predicate']} {r['object_val']}" for r in self._db._conn.execute(
            "SELECT predicate, object_val FROM life_assertions WHERE tenant_id = ? AND entity_id = ? AND valid_until = ''", (self._tid, entity_id)
        ).fetchall()]
        tags = " ".join(json.loads(row["tags_json"] or "[]"))
        blob = " ".join([
            str(row["canonical_name"]), str(row["relation"]), str(row["organization"]),
            str(row["role"]), str(row["city"]), tags, str(row["notes"]),
            " ".join(idents), " ".join(asserts),
        ])
        self._db._conn.execute(
            "INSERT INTO life_fts(entity_id, tenant_id, content) VALUES (?, ?, ?)",
            (entity_id, self._tid, blob[:8000]),
        )

    def upsert_contact(self, item: dict[str, Any]) -> dict[str, Any]:
        """Resolve or create a contact/entity, update bi-temporal facts, and log interaction."""
        name = _clean(item.get("name") or item.get("canonical_name") or item.get("organization") or "", 100)
        org = _clean(item.get("organization") or item.get("company") or "", 100)
        email = _clean(item.get("email") or "", 160).lower()
        phone = _clean(item.get("phone") or "", 40)
        linkedin = _clean(item.get("linkedin") or item.get("linkedin_url") or "", 200)
        handle = _clean(item.get("handle") or item.get("x") or item.get("github") or "", 60)
        city = _clean(item.get("city") or "", 80)
        role = _clean(item.get("role") or "", 80)
        relation = _clean(item.get("relation") or "contact", 40).lower()
        status = _clean(item.get("status") or "active", 32).lower()
        follow_up = _clean(item.get("follow_up_at") or item.get("revisit_at") or "", 32)
        notes = _clean(item.get("notes") or item.get("summary") or "", 600)
        channel = _clean(item.get("channel") or "chat", 32).lower()
        source = _clean(item.get("source") or channel, 80)
        kind = _clean(item.get("kind") or "person", 24).lower()
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()][:12]
        if city and all(t.lower() != city.lower() for t in tags):
            tags.append(city)
        importance = max(0, min(100, int(item.get("importance_score") or 50)))

        if not name and email:
            name = email.split("@", 1)[0].replace(".", " ").replace("_", " ").title()
        if not name:
            raise ValueError("Contact requires a `name` or `email`.")
        if not org and email:
            org = _org_from_email(email)

        idents: list[tuple[str, str]] = []
        if email:
            idents.append(("email", email))
        if phone:
            idents.append(("phone", phone))
        if linkedin:
            idents.append(("linkedin", linkedin))
        if handle:
            idents.append(("handle", handle))
        for al in (item.get("aliases") or []):
            if str(al).strip():
                idents.append(("alias", str(al).strip()))

        ts = self._stamp()
        created = False
        with self._db._lock:
            eid = self._resolve_locked(
                str(item.get("id") or ""),
                name=name,
                organization=org,
                identifiers=idents,
            )
            if not eid:
                eid = "le_" + secrets.token_hex(4)
                created = True
                self._db._conn.execute(
                    "INSERT INTO life_entities("
                    "id, tenant_id, kind, canonical_name, normalized_name, relation, organization, role, city, status, "
                    "follow_up_at, importance_score, relationship_score, tags_json, notes, merged_into, first_seen_at, last_touched_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, '', ?, ?, ?)",
                    (
                        eid, self._tid, kind, name, _norm_name(name), relation, org, role, city, status,
                        follow_up, importance, json.dumps(tags, ensure_ascii=False), notes, ts, ts, ts,
                    ),
                )
            else:
                cur_row = dict(self._db._conn.execute(
                    "SELECT * FROM life_entities WHERE id = ? AND tenant_id = ?", (eid, self._tid)
                ).fetchone())
                merged_tags = list(dict.fromkeys([*(json.loads(cur_row.get("tags_json") or "[]")), *tags]))[:16]
                self._db._conn.execute(
                    "UPDATE life_entities SET "
                    "tags_json = ?, follow_up_at = COALESCE(NULLIF(?, ''), follow_up_at), "
                    "importance_score = MAX(importance_score, ?), "
                    "notes = CASE WHEN ? != '' AND notes = '' THEN ? ELSE notes END, "
                    "updated_at = ? WHERE id = ? AND tenant_id = ?",
                    (json.dumps(merged_tags, ensure_ascii=False), follow_up, importance, notes, notes, ts, eid, self._tid),
                )

            for ik, iv in idents:
                self._add_ident_locked(eid, ik, iv, source_ref=source)
            if org:
                self._assert_locked(eid, "works_at", org, source_ref=source)
            if city:
                self._assert_locked(eid, "lives_in", city, source_ref=source)
            if role:
                self._assert_locked(eid, "role", role, source_ref=source)
            if item.get("relation"):
                self._assert_locked(eid, "relation", relation, source_ref=source)
            for fact in (item.get("facts") or []):
                if isinstance(fact, dict) and fact.get("predicate") and fact.get("value"):
                    self._assert_locked(
                        eid,
                        str(fact["predicate"]),
                        str(fact["value"]),
                        valid_from=str(fact.get("valid_from") or ""),
                        source_ref=source,
                        note=str(fact.get("note") or ""),
                    )

            summary = _clean(item.get("summary") or "", 400)
            if summary or item.get("log_interaction", True):
                hap = _clean(item.get("happened_at") or ts, 32)
                dkey = _clean(item.get("dedup_key") or "", 140) or hashlib.blake2b(
                    f"{self._tid}|{eid}|{channel}|{hap[:10]}|{summary[:160]}".encode("utf-8"), digest_size=8
                ).hexdigest()
                depth = float(item.get("depth_weight") or (0.8 if channel in ("meeting", "call", "voice_debrief") else 0.5))
                self._db._conn.execute(
                    "INSERT OR IGNORE INTO life_interactions(id, tenant_id, entity_id, happened_at, channel, dedup_key, summary, depth_weight, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("lint_" + secrets.token_hex(4), self._tid, eid, hap, channel, dkey, summary or f"Logged via {channel}", depth, ts),
                )
            rel_score = self._recompute_score_locked(eid)
            self._refresh_fts_locked(eid)
            self._db._conn.commit()

        if self._kg is not None and org:
            try:
                self._kg.assert_fact(name, "works_at", org, subject_type=kind, object_type="organization", source=source)
            except Exception:
                pass
        self._journal.write("life_graph", action="upsert", id=eid, created=created, rel=rel_score)
        return {"id": eid, "canonical_name": name, "created": created, "relationship_score": rel_score}

    def assert_fact(
        self,
        entity_ref: str,
        predicate: str,
        object_val: str,
        *,
        valid_from: str = "",
        source: str = "owner",
        note: str = "",
    ) -> dict[str, Any]:
        with self._db._lock:
            eid = self._resolve_locked(entity_ref)
            if not eid:
                raise ValueError(f"No contact found matching {entity_ref!r}.")
            aid = self._assert_locked(eid, predicate, object_val, valid_from=valid_from, source_ref=source, note=note)
            self._refresh_fts_locked(eid)
            self._db._conn.commit()
        return {"entity_id": eid, "assertion_id": aid, "predicate": predicate, "value": object_val}

    def recall(
        self,
        query: str = "",
        *,
        relation: str = "",
        city: str = "",
        follow_up_due: bool = False,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(50, int(limit or 12)))
        q = str(query or "").strip()
        today = self._now().strftime("%Y-%m-%d")
        with self._db._read_conn() as conn:
            matched_ids: list[str] | None = None
            if q:
                tokens = re.findall(r"[a-zA-Z0-9]{2,}", q)
                if tokens:
                    fts_q = " ".join(f'"{t}"*' for t in tokens[:6])
                    try:
                        rows_fts = conn.execute(
                            "SELECT entity_id FROM life_fts WHERE tenant_id = ? AND life_fts MATCH ? LIMIT ?",
                            (self._tid, fts_q, lim * 2),
                        ).fetchall()
                        matched_ids = [str(r["entity_id"]) for r in rows_fts]
                    except Exception:
                        matched_ids = []
                if not matched_ids:
                    like = f"%{q.lower()}%"
                    rows_lk = conn.execute(
                        "SELECT id FROM life_entities WHERE tenant_id = ? AND merged_into = '' "
                        "AND (LOWER(canonical_name) LIKE ? OR LOWER(organization) LIKE ? OR LOWER(city) LIKE ? OR LOWER(notes) LIKE ?) LIMIT ?",
                        (self._tid, like, like, like, like, lim),
                    ).fetchall()
                    matched_ids = [str(r["id"]) for r in rows_lk]
                if not matched_ids:
                    return []

            clauses = ["tenant_id = ?", "merged_into = ''"]
            params: list[Any] = [self._tid]
            if matched_ids is not None:
                clauses.append(f"id IN ({','.join('?' for _ in matched_ids)})")
                params.extend(matched_ids)
            if relation.strip():
                clauses.append("LOWER(relation) = ?")
                params.append(relation.strip().lower())
            if city.strip():
                clauses.append("LOWER(city) LIKE ?")
                params.append(f"%{city.strip().lower()}%")
            if follow_up_due:
                clauses.append("follow_up_at != '' AND follow_up_at <= ?")
                params.append(today)
            params.append(lim)
            rows = conn.execute(
                f"SELECT * FROM life_entities WHERE {' AND '.join(clauses)} "
                "ORDER BY importance_score DESC, relationship_score DESC, last_touched_at DESC LIMIT ?",
                params,
            ).fetchall()

            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
                emails = [
                    str(ir["value"])
                    for ir in conn.execute(
                        "SELECT value FROM life_identifiers WHERE tenant_id = ? AND entity_id = ? AND kind = 'email'",
                        (self._tid, d["id"]),
                    ).fetchall()
                ]
                d["emails"] = emails
                out.append(d)
            return out

    def history(self, entity_ref: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            eid = self._resolve_locked(entity_ref)
            if not eid:
                return None
            ent = conn.execute("SELECT * FROM life_entities WHERE id = ? AND tenant_id = ?", (eid, self._tid)).fetchone()
            if ent is None:
                return None
            d = dict(ent)
            d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
            d["identifiers"] = [dict(r) for r in conn.execute(
                "SELECT kind, value, source_ref FROM life_identifiers WHERE tenant_id = ? AND entity_id = ?", (self._tid, eid)
            ).fetchall()]
            d["assertions"] = [dict(r) for r in conn.execute(
                "SELECT id, predicate, object_val, valid_from, valid_until, superseded_by, source_ref, note "
                "FROM life_assertions WHERE tenant_id = ? AND entity_id = ? ORDER BY observed_at DESC",
                (self._tid, eid),
            ).fetchall()]
            d["interactions"] = [dict(r) for r in conn.execute(
                "SELECT happened_at, channel, summary, depth_weight FROM life_interactions "
                "WHERE tenant_id = ? AND entity_id = ? ORDER BY happened_at DESC LIMIT 25",
                (self._tid, eid),
            ).fetchall()]
            return d

    def merge_entities(self, winner_ref: str, loser_ref: str) -> dict[str, Any]:
        ts = self._stamp()
        with self._db._lock:
            wid = self._resolve_locked(winner_ref)
            lid = self._resolve_locked(loser_ref)
            if not wid or not lid:
                raise ValueError("Both winner and loser contacts must exist.")
            if wid == lid:
                return {"merge_id": "", "winner_id": wid, "loser_id": lid, "noop": True}
            ident_ids = [r["id"] for r in self._db._conn.execute("SELECT id FROM life_identifiers WHERE tenant_id = ? AND entity_id = ?", (self._tid, lid)).fetchall()]
            assert_ids = [r["id"] for r in self._db._conn.execute("SELECT id FROM life_assertions WHERE tenant_id = ? AND entity_id = ?", (self._tid, lid)).fetchall()]
            int_ids = [r["id"] for r in self._db._conn.execute("SELECT id FROM life_interactions WHERE tenant_id = ? AND entity_id = ?", (self._tid, lid)).fetchall()]
            mid = "lmg_" + secrets.token_hex(4)
            snap = {"ident_ids": ident_ids, "assert_ids": assert_ids, "int_ids": int_ids}
            self._db._conn.execute(
                "INSERT INTO life_merge_log(id, tenant_id, winner_id, loser_id, snapshot_json, merged_at) VALUES (?, ?, ?, ?, ?, ?)",
                (mid, self._tid, wid, lid, json.dumps(snap), ts),
            )
            self._db._conn.execute("UPDATE life_identifiers SET entity_id = ? WHERE tenant_id = ? AND entity_id = ?", (wid, self._tid, lid))
            self._db._conn.execute("UPDATE life_assertions SET entity_id = ? WHERE tenant_id = ? AND entity_id = ?", (wid, self._tid, lid))
            self._db._conn.execute("UPDATE life_interactions SET entity_id = ? WHERE tenant_id = ? AND entity_id = ?", (wid, self._tid, lid))
            self._db._conn.execute("UPDATE life_entities SET merged_into = ?, updated_at = ? WHERE id = ? AND tenant_id = ?", (wid, ts, lid, self._tid))
            self._recompute_score_locked(wid)
            self._refresh_fts_locked(wid)
            self._refresh_fts_locked(lid)
            self._db._conn.commit()
        return {"merge_id": mid, "winner_id": wid, "loser_id": lid}

    def unmerge_entity(self, merge_id: str) -> dict[str, Any]:
        ts = self._stamp()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM life_merge_log WHERE id = ? AND tenant_id = ? AND reversed_at = ''",
                (str(merge_id or "").strip(), self._tid),
            ).fetchone()
            if row is None:
                raise ValueError(f"No active merge record found for {merge_id!r}.")
            wid, lid = str(row["winner_id"]), str(row["loser_id"])
            snap = json.loads(row["snapshot_json"] or "{}")
            for table, ids in (("life_identifiers", snap.get("ident_ids") or []), ("life_assertions", snap.get("assert_ids") or []), ("life_interactions", snap.get("int_ids") or [])):
                if ids:
                    ph = ",".join("?" for _ in ids)
                    self._db._conn.execute(f"UPDATE {table} SET entity_id = ? WHERE tenant_id = ? AND id IN ({ph})", [lid, self._tid, *ids])
            self._db._conn.execute("UPDATE life_entities SET merged_into = '', updated_at = ? WHERE id = ? AND tenant_id = ?", (ts, lid, self._tid))
            self._db._conn.execute("UPDATE life_merge_log SET reversed_at = ? WHERE id = ? AND tenant_id = ?", (ts, merge_id, self._tid))
            self._recompute_score_locked(wid)
            self._recompute_score_locked(lid)
            self._refresh_fts_locked(wid)
            self._refresh_fts_locked(lid)
            self._db._conn.commit()
        return {"unmerged": True, "merge_id": merge_id, "winner_id": wid, "loser_id": lid}

    def ingest_mail_headers(self, messages: list[dict[str, Any]]) -> int:
        added = 0
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            subj = _clean(m.get("subject") or "", 120)
            pairs = getaddresses([str(x) for x in (m.get("from"), m.get("sender"), m.get("to")) if x])
            for nm, addr in pairs:
                ad = (addr or "").strip().lower()
                if not ad or "@" not in ad or _AUTO_EMAIL_RE.search(ad):
                    continue
                res = self.upsert_contact({
                    "name": nm or ad.split("@", 1)[0].replace(".", " ").title(),
                    "email": ad,
                    "channel": "mail",
                    "summary": subj or "Email exchange",
                    "dedup_key": f"mail:{m.get('threadId') or m.get('messageId') or ''}:{ad}",
                })
                if res.get("created"):
                    added += 1
        return added

    def ingest_calendar_events(self, events: list[dict[str, Any]]) -> int:
        added = 0
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            title = _clean(ev.get("summary") or ev.get("title") or "", 120)
            eid_ev = str(ev.get("id") or title)
            for att in (ev.get("attendees") or []):
                if not isinstance(att, dict) or att.get("self"):
                    continue
                ad = str(att.get("email") or "").strip().lower()
                if not ad or "@" not in ad or _AUTO_EMAIL_RE.search(ad):
                    continue
                res = self.upsert_contact({
                    "name": str(att.get("displayName") or "") or ad.split("@", 1)[0].replace(".", " ").title(),
                    "email": ad,
                    "channel": "meeting",
                    "summary": title or "Calendar meeting",
                    "dedup_key": f"cal:{eid_ev}:{ad}",
                    "depth_weight": 0.9,
                })
                if res.get("created"):
                    added += 1
        return added

    def prefetch_matches(self, names: list[str], *, limit: int = 3) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        ref = self._now()
        for nm in names or []:
            for h in self.recall(nm, limit=2):
                hid = str(h["id"])
                if hid in seen:
                    continue
                seen.add(hid)
                meta = ", ".join(x for x in (h.get("organization"), h.get("city"), h.get("relation")) if x)
                days = max(0, (ref - _parse_iso(str(h.get("last_touched_at") or ""), ref)).days)
                out.append(f"{h['canonical_name']}" + (f" ({meta})" if meta else "") + f" — last touch {days}d ago")
                if len(out) >= max(1, int(limit)):
                    return out
        return out

    def city_contacts(self, city: str, aliases: list[str], *, limit: int = 10) -> list[dict[str, Any]]:
        lows = [a.lower() for a in (aliases or [city]) if a]
        out: list[dict[str, Any]] = []
        with self._db._read_conn() as conn:
            ents = conn.execute(
                "SELECT * FROM life_entities WHERE tenant_id = ? AND merged_into = '' AND status != 'archived' LIMIT 500",
                (self._tid,),
            ).fetchall()
            emails_map: dict[str, str] = {}
            for ir in conn.execute("SELECT entity_id, value FROM life_identifiers WHERE tenant_id = ? AND kind = 'email'", (self._tid,)).fetchall():
                emails_map.setdefault(str(ir["entity_id"]), str(ir["value"]))
            for r in ents:
                blob = " ".join([str(r["city"]), str(r["tags_json"]), str(r["notes"])]).lower()
                if any(re.search(rf"\b{re.escape(al)}\b", blob) for al in lows):
                    out.append({
                        "id": r["id"],
                        "name": r["canonical_name"],
                        "organization": r["organization"],
                        "city": city,
                        "relation": r["relation"],
                        "importance_score": int(r["importance_score"] or 50),
                        "relationship_score": float(r["relationship_score"] or 0.0),
                        "last_touched_at": str(r["last_touched_at"] or ""),
                        "email": emails_map.get(str(r["id"]), ""),
                    })
        return out[: max(1, int(limit))]

    def register_into(self, registry: CapabilityRegistry, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _txt: [])

        async def _upsert(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = self.upsert_contact(args)
            except ValueError as exc:
                return _err(str(exc))
            verb = "Added" if res["created"] else "Updated"
            return _ok(f"{verb} contact **{res['canonical_name']}** (`{res['id']}`, warmth={res['relationship_score']}).")

        async def _recall(args: dict[str, Any]) -> dict[str, Any]:
            hits = self.recall(
                str(args.get("query") or ""),
                relation=str(args.get("relation") or ""),
                city=str(args.get("city") or ""),
                follow_up_due=bool(args.get("follow_up_due", False)),
                limit=int(args.get("limit") or 12),
            )
            if not hits:
                return _ok("No matching contacts found.")
            lines = []
            for h in hits:
                meta = ", ".join(x for x in (h.get("organization"), h.get("role"), h.get("city"), h.get("relation")) if x)
                fu = f" | follow-up {h['follow_up_at']}" if h.get("follow_up_at") else ""
                lines.append(f"- **{h['canonical_name']}** (`{h['id']}`)" + (f" — {meta}" if meta else "") + f" | warmth {h['relationship_score']}{fu}")
            return _ok("\n".join(lines))

        async def _history(args: dict[str, Any]) -> dict[str, Any]:
            prof = self.history(str(args.get("contact") or ""))
            if prof is None:
                return _err(f"No contact found for {args.get('contact')!r}.")
            lines = [f"**{prof['canonical_name']}** ({prof['relation']}, warmth={prof['relationship_score']})"]
            if prof["organization"] or prof["city"]:
                lines.append(f"Org: {prof['organization'] or '—'} | City: {prof['city'] or '—'} | Role: {prof['role'] or '—'}")
            active = [a for a in prof["assertions"] if not a["valid_until"]]
            past = [a for a in prof["assertions"] if a["valid_until"]]
            if active:
                lines.append("Current facts: " + "; ".join(f"{a['predicate']}={a['object_val']}" for a in active[:8]))
            if past:
                lines.append("Previous facts: " + "; ".join(f"{a['predicate']}={a['object_val']} (until {a['valid_until'][:10]})" for a in past[:6]))
            if prof["interactions"]:
                lines.append("Recent interactions:")
                for it in prof["interactions"][:6]:
                    lines.append(f"- [{it['happened_at'][:10]}] ({it['channel']}) {it['summary']}")
            return _ok("\n".join(lines))

        async def _merge(args: dict[str, Any]) -> dict[str, Any]:
            try:
                if args.get("unmerge_id"):
                    res = self.unmerge_entity(str(args["unmerge_id"]))
                    return _ok(f"Reversed merge `{res['merge_id']}`: restored `{res['loser_id']}` separate from `{res['winner_id']}`.")
                res = self.merge_entities(str(args.get("winner") or ""), str(args.get("loser") or ""))
                return _ok(f"Merged `{res['loser_id']}` into `{res['winner_id']}` (undo id: `{res.get('merge_id', '')}`).")
            except ValueError as exc:
                return _err(str(exc))

        registry.register(CapabilitySpec(
            name="contact_upsert",
            description="Create or update any person, organization, place, city, bi-temporal fact, or follow-up date in the universal Life & Contact Graph.",
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "email": {"type": "string"},
                    "phone": {"type": "string"},
                    "organization": {"type": "string"},
                    "role": {"type": "string"},
                    "city": {"type": "string"},
                    "relation": {"type": "string", "description": "e.g. friend, family, colleague, client, doctor, vendor, contact."},
                    "follow_up_at": {"type": "string", "description": "ISO date YYYY-MM-DD."},
                    "notes": {"type": "string"},
                    "summary": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "importance_score": {"type": "integer"},
                    "facts": {"type": "array", "items": {"type": "object"}},
                },
            },
            handler=_upsert,
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('name', '')} {a.get('notes', '')} {a.get('summary', '')}") else ALLOW,
            describe=lambda a: f"Update contact `{a.get('name') or a.get('email')}` carrying text from your accounts?",
        ))
        registry.register(CapabilitySpec(
            name="contact_recall",
            description="Search contacts in the universal Life & Contact Graph by name, email, relation, city, or due follow-ups.",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "relation": {"type": "string"},
                    "city": {"type": "string"},
                    "follow_up_due": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
            handler=_recall,
            risk=READ,
            decide=ALLOW,
        ))
        registry.register(CapabilitySpec(
            name="contact_history",
            description="Inspect full bi-temporal history (current + superseded facts and recent interactions) for a contact or organization.",
            schema={"type": "object", "properties": {"contact": {"type": "string"}}, "required": ["contact"]},
            handler=_history,
            risk=READ,
            decide=ALLOW,
        ))
        registry.register(CapabilitySpec(
            name="contact_merge",
            description="Merge two duplicate contact records (losslessly reversible), or reverse a previous merge via `unmerge_id`.",
            schema={
                "type": "object",
                "properties": {
                    "winner": {"type": "string"},
                    "loser": {"type": "string"},
                    "unmerge_id": {"type": "string"},
                },
            },
            handler=_merge,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Merge contact `{a.get('loser', '')}` into `{a.get('winner', '')}`",
        ))
