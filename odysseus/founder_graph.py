"""SOTA Founder Intelligence Graph (`FounderIntelligenceGraph`).

Replaces flat founder spreadsheets with a bi-temporal, event-sourced identity and relationship graph
backed by `UnifiedDB` (SQLite-WAL + FTS5 + semantic embeddings) and synced into `KnowledgeGraph`:

  * Immutable Alias & Identifier Graph (`founder_identifiers`): resolves across emails, LinkedIn URLs,
    X/GitHub handles, domain aliases, and fuzzy/transliterated `(name, company)` pairs without losing
    raw source provenance.
  * Bi-Temporal Assertions (`founder_assertions`): tracks career trajectory (`current_company`, `role`,
    `status`, `worked_at`, `pedigree`) with `(valid_from, valid_until, observed_at, source_ref)`.
  * Idempotent Multi-Channel Interactions (`founder_interactions`): ingest from Friday Reviews, Gmail,
    WhatsApp chats, voice debriefs, Granola calls, decks, and Scout with zero duplicates (`dedup_key`).
  * Reversible Merge / Unmerge (`founder_merge_log`): safely merges duplicate founder identities and
    supports 1-call lossless reversal.
  * Affinity-Grade Relationship Scoring & Async Resurfacing: computes exponential decay relationship
    strength (`half-life = 180d`), surfaces `warmest_path`, performs optional public Exa enrichment, and
    alerts concisely on due `revisit_at` dates or public breakout deltas.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import re
import secrets
import time
from typing import Any, Awaitable, Callable

from .brief import PUBLIC_MAIL, _domain, _local
from .capture import NOT_PERSONAL, _MACHINE, _sender
from .gate import ALLOW, ASK
from .journal import Journal
from .kernel.db import UnifiedDB, cosine_sim, hash_embed
from .kernel.registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from .scout_scoring import COHORT_PEDIGREE_RE, PEDIGREE_RE

FOUNDER_GRAPH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS founder_entities (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    current_company TEXT NOT NULL DEFAULT '',
    current_domain TEXT NOT NULL DEFAULT '',
    current_role TEXT NOT NULL DEFAULT 'Founder',
    status TEXT NOT NULL DEFAULT 'watching',
    revisit_at TEXT NOT NULL DEFAULT '',
    pedigree_score INTEGER NOT NULL DEFAULT 0,
    momentum_score INTEGER NOT NULL DEFAULT 0,
    relationship_score REAL NOT NULL DEFAULT 0.0,
    warmest_path TEXT NOT NULL DEFAULT '',
    attio_person_id TEXT NOT NULL DEFAULT '',
    attio_company_id TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    embedding_json TEXT NOT NULL DEFAULT '[]',
    enrichment_json TEXT NOT NULL DEFAULT '{}',
    last_enriched_at TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT NOT NULL DEFAULT '',
    merged_into TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_touched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fe_tenant_status ON founder_entities(tenant_id, merged_into, status, last_touched_at DESC);
CREATE INDEX IF NOT EXISTS idx_fe_tenant_revisit ON founder_entities(tenant_id, merged_into, revisit_at);

CREATE TABLE IF NOT EXISTS founder_identifiers (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    founder_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    norm_value TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    source_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, kind, norm_value)
);
CREATE INDEX IF NOT EXISTS idx_fi_founder ON founder_identifiers(tenant_id, founder_id);

CREATE TABLE IF NOT EXISTS founder_assertions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    founder_id TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object_val TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    superseded_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_fa_founder_pred ON founder_assertions(tenant_id, founder_id, predicate, valid_until);

CREATE TABLE IF NOT EXISTS founder_interactions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    founder_id TEXT NOT NULL,
    happened_at TEXT NOT NULL,
    team_member TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'chat',
    source_ref TEXT NOT NULL DEFAULT '',
    dedup_key TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT 'met',
    introducer TEXT NOT NULL DEFAULT '',
    depth_weight REAL NOT NULL DEFAULT 0.6,
    summary TEXT NOT NULL DEFAULT '',
    raw_excerpt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_fint_founder_time ON founder_interactions(tenant_id, founder_id, happened_at DESC);

CREATE TABLE IF NOT EXISTS founder_merge_log (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    winner_id TEXT NOT NULL,
    loser_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    moved_identifiers_json TEXT NOT NULL DEFAULT '[]',
    moved_assertions_json TEXT NOT NULL DEFAULT '[]',
    moved_interactions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    reverted_at TEXT NOT NULL DEFAULT ''
);

CREATE VIRTUAL TABLE IF NOT EXISTS founder_fts USING fts5(
    founder_id UNINDEXED,
    tenant_id UNINDEXED,
    text,
    tokenize='porter unicode61'
);
"""

PROMPT = (
    "Founder Intelligence Graph (`founder_capture`, `founder_recall`, `founder_history`, `founder_merge`, `founder_enrich`, `founder_export`): "
    "Automatically record founders surfaced from emails (such as Friday Reviews or inbound decks) and WhatsApp/voice notes via `founder_capture` "
    "so they are deduplicated into the canonical bi-temporal graph without polluting Attio; promote curated companies/deals to Attio only when asked "
    "or entering active diligence. Always check `founder_recall` alongside Attio before meetings or passes."
)

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_DOMAIN_RE = re.compile(r"([a-z0-9][a-z0-9\-]{1,62}\.[a-z]{2,12})", re.I)
_SINGLE_VALUED_ASSERTIONS = frozenset({"current_company", "current_domain", "role", "status", "location", "stage"})
_VALID_STATUSES = frozenset({"watching", "met", "diligence", "revisit", "passed", "invested"})

_DEPTH_WEIGHTS: dict[str, float] = {
    "granola": 0.90,
    "calendar": 0.85,
    "voice_debrief": 0.85,
    "voice": 0.80,
    "diligence": 0.90,
    "met": 0.80,
    "invested": 1.00,
    "deck": 0.70,
    "pitched": 0.75,
    "whatsapp_chat": 0.65,
    "chat": 0.65,
    "gmail": 0.55,
    "email": 0.55,
    "friday_review_email": 0.50,
    "friday_review": 0.50,
    "assessed": 0.45,
    "follow_up": 0.60,
    "intro_requested": 0.65,
    "passed": 0.45,
    "inbound": 0.35,
    "watching": 0.20,
    "scout": 0.15,
}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _clean(s: Any, max_len: int = 300) -> str:
    return " ".join(str(s or "").split())[:max_len]


def _norm_name(name: Any) -> str:
    txt = re.sub(r"^(?:dr|mr|ms|mrs|prof)\.?\s+", "", str(name or "").strip().lower())
    txt = re.sub(r"[^a-z0-9\s]", " ", txt)
    return " ".join(txt.split())


def _norm_company(company: Any) -> str:
    txt = re.sub(r"\b(inc|ltd|llc|corp|pvt|labs?|ai|technologies|techsolutions|aerospace|robotics|systems|bio)\b", " ", str(company or "").lower())
    txt = re.sub(r"[^a-z0-9\s]", " ", txt)
    return " ".join(txt.split())


def _norm_domain(val: Any) -> str:
    s = str(val or "").strip().lower()
    if "@" in s:
        s = s.rsplit("@", 1)[-1]
    s = re.sub(r"^https?://", "", s).split("/", 1)[0].split(":", 1)[0]
    s = re.sub(r"^www\.", "", s)
    return s if "." in s and " " not in s else ""


def _norm_url(val: Any, kind: str) -> str:
    s = str(val or "").strip().lower().rstrip("/")
    if not s:
        return ""
    if kind == "email":
        return s if "@" in s and "." in s.split("@", 1)[-1] else ""
    if kind == "linkedin":
        m = re.search(r"linkedin\.com/(?:in|pub)/([a-z0-9\-_%]+)", s)
        return m.group(1) if m else s.lstrip("@")
    if kind == "x":
        s = re.sub(r"^https?://(?:www\.)?(?:x|twitter)\.com/", "", s).split("?", 1)[0].split("/", 1)[0]
        return s.lstrip("@")
    if kind == "github":
        s = re.sub(r"^https?://(?:www\.)?github\.com/", "", s).split("?", 1)[0].split("/", 1)[0]
        return s.lstrip("@")
    if kind == "domain":
        return _norm_domain(s)
    return " ".join(s.split())


def _trigrams(s: str) -> set[str]:
    padded = f"  {s}  "
    if len(padded) < 3:
        return {padded}
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def _trigram_sim(a: str, b: str) -> float:
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = _trigrams(na), _trigrams(nb)
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _fts_query(q: str) -> str:
    toks = _TOKEN_RE.findall(str(q or "").lower())
    return " OR ".join(f'"{t}"' for t in toks[:10])


def _parse_dt_days_ago(iso_str: str, now_dt: datetime) -> float:
    raw = str(iso_str or "").strip()
    if not raw:
        return 0.0
    try:
        clean = raw.replace("Z", "")[:19]
        if len(clean) == 10:
            dt = datetime.strptime(clean, "%Y-%m-%d")
        else:
            dt = datetime.fromisoformat(clean)
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        ref = now_dt.replace(tzinfo=None)
        return max(0.0, (ref - dt).total_seconds() / 86400.0)
    except ValueError:
        return 30.0


_FOUNDER_CUE_RE = re.compile(
    r"\b(founder|co-?founder|ceo|cto|pitch|deck|pre-?seed|seed|series\s+[ab]|"
    r"rais(?:e|ing)|intro|introducing|building|stealth|demo|beta|friday\s+review|weekly\s+review)\b",
    re.I,
)
_MEETING_FOUNDER_RE = re.compile(
    r"\b(intro|pitch|founder|sync|chat|catch\s*up|coffee|diligence|demo|seed|check-?in)\b",
    re.I,
)


def _identity_sets(my_email: str = "", my_emails: set[str] | tuple[str, ...] | list[str] | None = None) -> tuple[set[str], set[str]]:
    mine_set = {str(e).strip().lower() for e in (my_emails or ()) if str(e).strip()}
    if str(my_email or "").strip():
        mine_set.add(str(my_email).strip().lower())
    home_domains = {_domain(e) for e in mine_set if _domain(e) and _domain(e) not in PUBLIC_MAIL}
    return mine_set, home_domains


def extract_ambient_mail_candidates(
    messages: list[dict[str, Any]],
    *,
    my_email: str = "",
    my_emails: set[str] | tuple[str, ...] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically filter Gmail messages for high-signal founder/pitch/intro senders."""
    mine_set, home_domains = _identity_sets(my_email, my_emails)
    out: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    for m in messages or ():
        if not isinstance(m, dict):
            continue
        labels = {str(x).upper() for x in (m.get("labelIds") or [])}
        if NOT_PERSONAL & labels:
            continue
        headers = {str(k).lower() for k in (m.get("headers") or {})}
        if "list-unsubscribe" in headers:
            continue
        name, email = _sender(m.get("sender") or m.get("from"))
        dom = _domain(email)
        if not email or email in mine_set or (dom and dom in home_domains):
            continue
        if _MACHINE.match(email.split("@", 1)[0]):
            continue
        subject = _clean(m.get("subject") or "", 140)
        snippet = _clean(m.get("snippet") or m.get("preview") or m.get("body") or "", 260)
        blob = f"{subject} {snippet}".strip()
        # Require either a startup/founder/intro cue OR a direct person writing from a company domain
        is_corp = bool(dom and dom not in PUBLIC_MAIL)
        if not _FOUNDER_CUE_RE.search(blob) and not (is_corp and name):
            continue
        msg_id = str(m.get("messageId") or m.get("id") or m.get("threadId") or email)
        sref = f"ambient:mail:{msg_id}"
        if sref in seen_refs:
            continue
        seen_refs.add(sref)
        company = dom.split(".", 1)[0].title() if is_corp else ""
        stamp = _clean(m.get("messageTimestamp") or m.get("date") or "", 32)
        out.append({
            "name": name or email.split("@", 1)[0].replace(".", " ").title(),
            "company": company,
            "domain": dom if is_corp else "",
            "email": email,
            "channel": "gmail_ambient",
            "verdict": "met" if "intro" in blob.lower() or "pitch" in blob.lower() or "deck" in blob.lower() else "watching",
            "status": "watching",
            "summary": _clean(f"Email: {subject} — {snippet}", 300),
            "source_ref": sref,
            "date": stamp[:10] if len(stamp) >= 10 and stamp[:4].isdigit() else "",
        })
    return out


def extract_ambient_calendar_candidates(
    events: list[dict[str, Any]],
    *,
    my_email: str = "",
    my_emails: set[str] | tuple[str, ...] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract external attendees from ended 1:1 or group meetings into founder candidates."""
    mine_set, home_domains = _identity_sets(my_email, my_emails)
    out: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    for ev in events or ():
        if not isinstance(ev, dict) or str(ev.get("status") or "").lower() == "cancelled":
            continue
        attendees = [a for a in (ev.get("attendees") or []) if isinstance(a, dict) and a.get("email") and not a.get("resource")]
        if not attendees or len(attendees) > 12:
            continue
        ev_homes = set(home_domains)
        if not ev_homes:
            org_em = str((ev.get("organizer") or {}).get("email") or "").lower()
            org_d = _domain(org_em)
            if org_d and org_d not in PUBLIC_MAIL:
                ev_homes.add(org_d)
        summary = _clean(ev.get("summary") or "(meeting)", 120)
        start_raw = str((ev.get("start") or {}).get("dateTime") if isinstance(ev.get("start"), dict) else "")
        ev_id = str(ev.get("id") or summary)
        for att in attendees:
            email = str(att.get("email") or "").strip().lower()
            if not email or att.get("self") or email in mine_set:
                continue
            dom = _domain(email)
            if dom and dom in ev_homes:
                continue
            if _MACHINE.match(email.split("@", 1)[0]) or str(att.get("responseStatus") or "").lower() == "declined":
                continue
            is_corp = bool(dom and dom not in PUBLIC_MAIL)
            if not is_corp and len(attendees) > 3 and not _MEETING_FOUNDER_RE.search(summary):
                continue
            sref = f"ambient:cal:{ev_id}:{email}"
            if sref in seen_refs:
                continue
            seen_refs.add(sref)
            disp = _clean(att.get("displayName") or email.split("@", 1)[0].replace(".", " ").title(), 80)
            out.append({
                "name": disp,
                "company": dom.split(".", 1)[0].title() if is_corp else "",
                "domain": dom if is_corp else "",
                "email": email,
                "channel": "calendar_ambient",
                "verdict": "met",
                "status": "met",
                "summary": f'Met on calendar: "{summary}"',
            "source_ref": sref,
            "date": start_raw[:10] if len(start_raw) >= 10 else "",
        })
    return out


_FR_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*•]|\d+[.)])\s+([A-Z][A-Za-z'’.\-]+(?:\s+[A-Z][A-Za-z'’.\-]+){1,3})\s*(?:\(([^)]+)\)|—\s*([^—\n]+?)|-\s*([^-\n]+?))\s*(?:[—\-:|]\s*(.+))?$",
    re.M,
)


def extract_friday_review_founders(
    text: str,
    *,
    source_ref: str = "friday_review",
    default_date: str = "",
) -> list[dict[str, Any]]:
    """Parse structured Weekly / Friday Review lines into deduplicated founder capture dicts."""
    src = str(text or "")
    out: list[dict[str, Any]] = []
    idx = 0
    for raw_line in src.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" in line and not line.startswith(("-", "*")):
            cols = [c.strip() for c in line.split("|") if c.strip()]
            if len(cols) >= 3 and re.match(r"^[A-Z][a-zA-Z'’-]+(?:\s+[A-Z][a-zA-Z'’-]+){0,2}$", cols[1]):
                idx += 1
                team, name, company = cols[0], cols[1], cols[2]
                rest = " ".join(cols[3:])
                st = _infer_verdict(rest)
                out.append({
                    "name": name,
                    "company": company,
                    "team_member": team,
                    "status": st,
                    "verdict": st,
                    "channel": "friday_review_email",
                    "summary": _clean(rest or line, 280),
                    "source_ref": f"{source_ref}#row{idx}",
                    "date": default_date,
                })
                continue
        m = _FR_LINE_RE.match(line)
        if not m:
            continue
        idx += 1
        name = _clean(m.group(1), 80)
        company = _clean(m.group(2) or m.group(3) or m.group(4) or "", 100)
        rest = _clean(m.group(5) or "", 280)
        st = _infer_verdict(rest or line)
        intro_m = re.search(r"\bintro(?:duced)?\s+(?:by|via)\s+([A-Z][a-zA-Z'’-]+(?:\s+[A-Z][a-zA-Z'’-]+){0,2})", rest)
        out.append({
            "name": name,
            "company": company,
            "status": st,
            "verdict": st,
            "introducer": intro_m.group(1).strip() if intro_m else "",
            "channel": "friday_review_email",
            "summary": rest or line[:220],
            "source_ref": f"{source_ref}#row{idx}",
            "date": default_date,
        })
    return out


def _infer_verdict(text: str) -> str:
    low = str(text or "").lower()
    for word, st in (
        ("invested", "invested"),
        ("diligence", "diligence"),
        ("pass", "passed"),
        ("revisit", "revisit"),
        ("met", "met"),
    ):
        if word in low:
            return st
    return "met"


class FounderIntelligenceGraph:
    """Bi-temporal event-sourced founder entity, interaction, and relationship intelligence engine."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        knowledge: Any = None,
        exa: Any = None,
        attio: Any = None,
        apps: Any = None,
        stealth_radar: Any = None,
        second_call: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._kg = knowledge
        self._exa = exa
        self._attio = attio
        self._apps = apps
        self._stealth_radar = stealth_radar
        self._second_call = second_call
        self._now = now
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        with self._db._lock:
            self._db._conn.executescript(FOUNDER_GRAPH_SCHEMA_SQL)
            self._db._conn.commit()

    def _embed_text(self, text: str) -> list[float]:
        embed_fn = getattr(self._db, "_embed", None)
        if callable(embed_fn):
            try:
                vec = embed_fn(text)
                if isinstance(vec, list) and vec:
                    return vec
            except Exception:
                pass
        return hash_embed(text)

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _root_id(self, founder_id: str) -> str:
        cur = str(founder_id or "").strip()
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            row = self._db._conn.execute(
                "SELECT merged_into FROM founder_entities WHERE id = ? AND tenant_id = ?",
                (cur, self._tid),
            ).fetchone()
            if row is None or not row["merged_into"]:
                return cur
            cur = str(row["merged_into"])
        return cur

    def _add_identifier_locked(self, founder_id: str, kind: str, value: str, *, source_ref: str = "", confidence: float = 1.0) -> None:
        raw = _clean(value, 240)
        if not raw:
            return
        norm = _norm_url(raw, kind)
        if not norm:
            return
        iid = "fi_" + secrets.token_hex(4)
        ts = self._stamp()
        self._db._conn.execute(
            "INSERT OR IGNORE INTO founder_identifiers(id, tenant_id, founder_id, kind, value, norm_value, confidence, source_ref, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (iid, self._tid, founder_id, kind[:24], raw, norm[:200], float(confidence), _clean(source_ref, 160), ts),
        )

    def _assert_locked(
        self,
        founder_id: str,
        predicate: str,
        object_val: str,
        *,
        valid_from: str = "",
        source_ref: str = "",
        confidence: float = 1.0,
        note: str = "",
        supersede: bool | None = None,
    ) -> str | None:
        pred = _clean(predicate, 64).lower().replace(" ", "_")
        val = _clean(object_val, 300)
        if not pred or not val:
            return None
        ts = self._stamp()
        vfrom = _clean(valid_from, 32) or ts
        should_sup = pred in _SINGLE_VALUED_ASSERTIONS if supersede is None else bool(supersede)

        # Skip redundant identical active assertion
        existing = self._db._conn.execute(
            "SELECT id, object_val FROM founder_assertions WHERE tenant_id = ? AND founder_id = ? AND predicate = ? AND valid_until = ''",
            (self._tid, founder_id, pred),
        ).fetchall()
        for ex in existing:
            if str(ex["object_val"]).strip().lower() == val.lower():
                return str(ex["id"])

        aid = "fa_" + secrets.token_hex(4)
        if should_sup:
            for ex in existing:
                self._db._conn.execute(
                    "UPDATE founder_assertions SET valid_until = ?, superseded_by = ? WHERE id = ? AND tenant_id = ?",
                    (vfrom, aid, ex["id"], self._tid),
                )
        self._db._conn.execute(
            "INSERT INTO founder_assertions(id, tenant_id, founder_id, predicate, object_val, valid_from, valid_until, observed_at, source_ref, confidence, note) "
            "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)",
            (aid, self._tid, founder_id, pred, val, vfrom, ts, _clean(source_ref, 160), float(confidence), _clean(note, 200)),
        )
        return aid

    def _refresh_fts_locked(self, founder_id: str) -> None:
        row = self._db._conn.execute(
            "SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?",
            (founder_id, self._tid),
        ).fetchone()
        self._db._conn.execute(
            "DELETE FROM founder_fts WHERE founder_id = ? AND tenant_id = ?",
            (founder_id, self._tid),
        )
        if row is None or row["merged_into"]:
            return
        ids = self._db._conn.execute(
            "SELECT value FROM founder_identifiers WHERE tenant_id = ? AND founder_id = ?",
            (self._tid, founder_id),
        ).fetchall()
        asserts = self._db._conn.execute(
            "SELECT predicate, object_val FROM founder_assertions WHERE tenant_id = ? AND founder_id = ?",
            (self._tid, founder_id),
        ).fetchall()
        ints = self._db._conn.execute(
            "SELECT team_member, verdict, introducer, summary FROM founder_interactions WHERE tenant_id = ? AND founder_id = ? ORDER BY happened_at DESC LIMIT 12",
            (self._tid, founder_id),
        ).fetchall()
        tags = " ".join(json.loads(row["tags_json"] or "[]"))
        blob = " ".join(
            [
                str(row["canonical_name"]),
                str(row["current_company"]),
                str(row["current_domain"]),
                str(row["status"]),
                str(row["warmest_path"]),
                tags,
                *(str(r["value"]) for r in ids),
                *(f"{r['predicate']} {r['object_val']}" for r in asserts),
                *(f"{r['team_member']} {r['verdict']} {r['introducer']} {r['summary']}" for r in ints),
            ]
        )
        self._db._conn.execute(
            "INSERT INTO founder_fts(founder_id, tenant_id, text) VALUES (?, ?, ?)",
            (founder_id, self._tid, " ".join(blob.split())[:8000]),
        )

    def _recompute_relationship_locked(self, founder_id: str) -> tuple[float, str]:
        ints = self._db._conn.execute(
            "SELECT team_member, channel, verdict, introducer, depth_weight, happened_at FROM founder_interactions "
            "WHERE tenant_id = ? AND founder_id = ? ORDER BY happened_at DESC",
            (self._tid, founder_id),
        ).fetchall()
        now_dt = self._now()
        if not ints:
            self._db._conn.execute(
                "UPDATE founder_entities SET relationship_score = 0.0 WHERE id = ? AND tenant_id = ?",
                (founder_id, self._tid),
            )
            return 0.0, ""

        total_w = 0.0
        team_scores: dict[str, float] = {}
        intros: list[str] = []
        for row in ints:
            age_days = _parse_dt_days_ago(str(row["happened_at"] or ""), now_dt)
            decay = math.exp(-math.log(2.0) * age_days / 180.0)
            w = float(row["depth_weight"] or 0.5) * decay
            total_w += w
            tm = _clean(row["team_member"], 60)
            if tm:
                team_scores[tm] = team_scores.get(tm, 0.0) + w
            intr = _clean(row["introducer"], 80)
            if intr and intr not in intros:
                intros.append(intr)

        score = round(min(100.0, 100.0 * (1.0 - math.exp(-total_w / 1.4))), 1)
        path_parts: list[str] = []
        if team_scores:
            best_tm = max(team_scores.items(), key=lambda kv: kv[1])[0]
            path_parts.append(f"Team: {best_tm}")
        if intros:
            path_parts.append(f"Intro: {intros[0]}")
        warmest = " | ".join(path_parts)
        last_touched = max(str(r["happened_at"] or "") for r in ints)
        self._db._conn.execute(
            "UPDATE founder_entities SET relationship_score = ?, warmest_path = CASE WHEN ? != '' THEN ? ELSE warmest_path END, "
            "last_touched_at = CASE WHEN ? > last_touched_at THEN ? ELSE last_touched_at END, updated_at = ? "
            "WHERE id = ? AND tenant_id = ?",
            (score, warmest, warmest, last_touched, last_touched, self._stamp(), founder_id, self._tid),
        )
        return score, warmest

    def _lookup_exact_locked(self, identifiers: list[tuple[str, str]]) -> str | None:
        for kind, raw in identifiers:
            norm = _norm_url(raw, kind)
            if not norm:
                continue
            row = self._db._conn.execute(
                "SELECT founder_id FROM founder_identifiers WHERE tenant_id = ? AND kind = ? AND norm_value = ?",
                (self._tid, kind, norm),
            ).fetchone()
            if row is not None:
                return self._root_id(str(row["founder_id"]))
        return None

    def _candidate_matches_locked(self, name: str, company: str = "", domain: str = "", email: str = "") -> list[tuple[str, float, str, bool]]:
        """Return candidate `(founder_id, sim_score, name, shared_context)` sorted best-first."""
        nname = _norm_name(name)
        ncomp = _norm_company(company)
        ndom = _norm_domain(domain or email)
        if not nname:
            return []
        q_emb = hash_embed(f"{name} {company}".strip())

        # Collect candidates via FTS blocking plus active rows (capped cleanly)
        cand_ids: set[str] = set()
        fts_q = _fts_query(name)
        if fts_q:
            try:
                frows = self._db._conn.execute(
                    "SELECT founder_id FROM founder_fts WHERE tenant_id = ? AND text MATCH ? LIMIT 25",
                    (self._tid, fts_q),
                ).fetchall()
                cand_ids.update(str(r["founder_id"]) for r in frows)
            except Exception:
                pass
        recent = self._db._conn.execute(
            "SELECT id FROM founder_entities WHERE tenant_id = ? AND merged_into = '' ORDER BY updated_at DESC LIMIT 200",
            (self._tid,),
        ).fetchall()
        cand_ids.update(str(r["id"]) for r in recent)
        if not cand_ids:
            return []

        placeholders = ",".join("?" for _ in cand_ids)
        rows = self._db._conn.execute(
            f"SELECT id, canonical_name, current_company, current_domain, embedding_json FROM founder_entities "
            f"WHERE tenant_id = ? AND merged_into = '' AND id IN ({placeholders})",
            [self._tid, *cand_ids],
        ).fetchall()

        scored: list[tuple[str, float, str, bool]] = []
        for r in rows:
            cname = str(r["canonical_name"])
            ccomp = _norm_company(r["current_company"])
            cdom = _norm_domain(r["current_domain"])
            tri = _trigram_sim(nname, cname)
            try:
                emb = json.loads(r["embedding_json"] or "[]")
            except ValueError:
                emb = []
            cos = cosine_sim(q_emb, emb) if emb else tri
            shared_ctx = False
            if ndom and cdom and ndom == cdom:
                shared_ctx = True
            elif ncomp and ccomp and (ncomp == ccomp or ncomp in ccomp or ccomp in ncomp):
                shared_ctx = True
            bonus = 0.14 if shared_ctx else 0.0
            score = min(1.0, 0.72 * tri + 0.28 * cos + bonus)
            if score >= 0.72:
                scored.append((str(r["id"]), round(score, 3), cname, shared_ctx))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:5]

    async def _adjudicate_borderline(
        self,
        name: str,
        company: str,
        cand_name: str,
        cand_company: str,
    ) -> bool:
        if self._second_call is None:
            return False
        prompt = (
            "Are these two founder references the SAME human person? Reply with ONLY YES or NO.\n"
            f"Reference A: name={name!r}, company={company or 'unknown'!r}\n"
            f"Reference B: name={cand_name!r}, company={cand_company or 'unknown'!r}"
        )
        try:
            res = self._second_call(prompt)
            if asyncio.iscoroutine(res):
                res = await asyncio.wait_for(res, timeout=6.0)
            ans = str(res or "").strip().upper()
            return ans.startswith("YES")
        except Exception:
            return False

    def capture(self, item: dict[str, Any]) -> dict[str, Any]:
        """Synchronously capture/resolve one founder and optional interaction (for batch/non-LLM paths)."""
        return self._capture_sync(item)[0]

    def _capture_sync(self, item: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Core capture logic returning ``(result_dict, kg_edges_to_sync)``."""
        name = _clean(item.get("name") or item.get("founder"), 120)
        if not name:
            raise ValueError("Founder `name` is required.")
        company = _clean(item.get("company") or item.get("current_company"), 140)
        domain = _norm_domain(item.get("domain") or item.get("company_domain") or item.get("website") or "")
        email = _norm_url(item.get("email") or "", "email")
        if not domain and email:
            cand_d = email.split("@", 1)[-1]
            if cand_d not in {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "proton.me"}:
                domain = cand_d
        linkedin = _norm_url(item.get("linkedin") or item.get("linkedin_url") or "", "linkedin")
        x_handle = _norm_url(item.get("x_handle") or item.get("twitter") or "", "x")
        github = _norm_url(item.get("github") or item.get("github_url") or "", "github")
        role = _clean(item.get("role") or "Founder", 80)
        status_raw = _clean(item.get("status") or item.get("verdict") or "", 40).lower()
        status = status_raw if status_raw in _VALID_STATUSES else ""
        revisit_at = _clean(item.get("revisit_at"), 32)
        team_member = _clean(item.get("team_member") or item.get("who") or "", 80)
        channel = _clean(item.get("channel") or "chat", 40).lower()
        verdict = _clean(item.get("verdict") or status or "met", 40).lower()
        introducer = _clean(item.get("introducer") or "", 100)
        summary = _clean(item.get("summary") or item.get("note") or "", 500)
        source_ref = _clean(item.get("source_ref") or "", 160)
        happened_at = _clean(item.get("date") or item.get("happened_at") or "", 32) or self._stamp()
        prior_companies = [c for c in (item.get("prior_companies") or ()) if _clean(c, 80)]
        tags = [_clean(t, 40) for t in (item.get("tags") or ()) if _clean(t, 40)]

        ident_pairs: list[tuple[str, str]] = []
        if email:
            ident_pairs.append(("email", email))
        if linkedin:
            ident_pairs.append(("linkedin", linkedin))
        if x_handle:
            ident_pairs.append(("x", x_handle))
        if github:
            ident_pairs.append(("github", github))
        nname = _norm_name(name)
        ncomp = _norm_company(company)
        if nname and (domain or ncomp):
            ident_pairs.append(("name_company", f"{nname}@{domain or ncomp}"))

        created = False
        resolved_by = "new"
        possible_duplicates: list[dict[str, Any]] = []
        kg_sync: list[tuple[str, str, str, str]] = []

        with self._db._lock:
            fid = self._lookup_exact_locked(ident_pairs)
            if fid is not None:
                resolved_by = "identifier"
            else:
                cands = self._candidate_matches_locked(name, company=company, domain=domain, email=email)
                if cands:
                    top_id, top_sim, top_name, shared_ctx = cands[0]
                    if top_sim >= 0.90 and shared_ctx:
                        fid = top_id
                        resolved_by = f"hybrid({top_sim:.2f})"
                    else:
                        possible_duplicates = [{"id": cid, "name": cn, "similarity": sim} for cid, sim, cn, _ in cands[:2]]

            ts = self._stamp()
            if fid is None:
                fid = "fnd_" + secrets.token_hex(4)
                created = True
                emb_json = json.dumps(self._embed_text(f"{name} {company} {domain}".strip()))
                self._db._conn.execute(
                    "INSERT INTO founder_entities("
                    "id, tenant_id, canonical_name, normalized_name, current_company, current_domain, current_role, status, "
                    "revisit_at, pedigree_score, momentum_score, relationship_score, warmest_path, tags_json, embedding_json, "
                    "first_seen_at, last_touched_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, '', ?, ?, ?, ?, ?)",
                    (
                        fid, self._tid, name, nname, company, domain, role, status or "watching",
                        revisit_at, 0, json.dumps(tags), emb_json, happened_at, happened_at, ts,
                    ),
                )
            else:
                row = self._db._conn.execute(
                    "SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?",
                    (fid, self._tid),
                ).fetchone()
                if row is not None:
                    cur_tags = json.loads(row["tags_json"] or "[]")
                    merged_tags = sorted(set(cur_tags) | set(tags))
                    new_comp = company or str(row["current_company"])
                    new_dom = domain or str(row["current_domain"])
                    new_stat = status or str(row["status"])
                    new_rev = revisit_at or str(row["revisit_at"])
                    new_emb = json.dumps(self._embed_text(f"{row['canonical_name']} {new_comp} {new_dom}".strip()))
                    self._db._conn.execute(
                        "UPDATE founder_entities SET current_company = ?, current_domain = ?, status = ?, revisit_at = ?, "
                        "tags_json = ?, embedding_json = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                        (new_comp, new_dom, new_stat, new_rev, json.dumps(merged_tags), new_emb, ts, fid, self._tid),
                    )

            for kind, val in ident_pairs:
                self._add_identifier_locked(fid, kind, val, source_ref=source_ref)
            if nname:
                self._add_identifier_locked(fid, "alias", name, source_ref=source_ref, confidence=0.7)

            if company:
                self._assert_locked(fid, "current_company", company, valid_from=happened_at, source_ref=source_ref)
                kg_sync.append((name, "founded", company, f"Captured via {channel}"))
            if domain:
                self._assert_locked(fid, "current_domain", domain, valid_from=happened_at, source_ref=source_ref)
            if role:
                self._assert_locked(fid, "role", role, valid_from=happened_at, source_ref=source_ref)
            if status:
                self._assert_locked(fid, "status", status, valid_from=happened_at, source_ref=source_ref)
            for pc in prior_companies:
                self._assert_locked(fid, "worked_at", _clean(pc, 100), valid_from=happened_at, source_ref=source_ref, supersede=False)

            interaction_added = False
            if summary or verdict or team_member or source_ref:
                dedup_seed = "|".join([
                    fid,
                    happened_at[:10],
                    team_member.lower(),
                    channel,
                    source_ref.lower() if source_ref else _norm_name(summary[:120]),
                ])
                depth = _DEPTH_WEIGHTS.get(verdict, _DEPTH_WEIGHTS.get(channel, 0.55))
                cur = self._db._conn.execute(
                    "INSERT OR IGNORE INTO founder_interactions("
                    "id, tenant_id, founder_id, happened_at, team_member, channel, source_ref, dedup_key, verdict, "
                    "introducer, depth_weight, summary, raw_excerpt, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "fint_" + secrets.token_hex(4), self._tid, fid, happened_at, team_member, channel,
                        source_ref, dedup_seed, verdict, introducer, depth, summary, _clean(item.get("raw_excerpt"), 600), ts,
                    ),
                )
                interaction_added = cur.rowcount > 0
                if interaction_added:
                    if introducer:
                        kg_sync.append((introducer, "introduced", name, company or verdict))
                    if team_member:
                        kg_sync.append((team_member, "met", name, f"{happened_at[:10]}: {verdict}"))

            rel_score, warmest = self._recompute_relationship_locked(fid)
            self._refresh_fts_locked(fid)
            self._db._conn.commit()
            proj = dict(self._db._conn.execute("SELECT * FROM founder_entities WHERE id = ?", (fid,)).fetchone())

        return (
            {
                "id": fid,
                "name": proj["canonical_name"],
                "company": proj["current_company"],
                "domain": proj["current_domain"],
                "status": proj["status"],
                "created": created,
                "resolved_by": resolved_by,
                "interaction_added": interaction_added,
                "relationship_score": rel_score,
                "warmest_path": warmest,
                "possible_duplicates": possible_duplicates,
            },
            [{"sub": s, "pred": p, "obj": o, "note": nt} for s, p, o, nt in kg_sync],
        )

    def _sync_kg_edges(self, edges: list[dict[str, Any]]) -> None:
        if self._kg is None or not edges:
            return
        for e in edges:
            try:
                existing = self._kg.query(e["sub"], limit=20)
                if any(
                    str(row.get("subject", "")).lower() == e["sub"].lower()
                    and str(row.get("predicate", "")).lower() == e["pred"].lower()
                    and str(row.get("object", "")).lower() == e["obj"].lower()
                    for row in existing
                ):
                    continue
                self._kg.assert_fact(e["sub"], e["pred"], e["obj"], source="founder_graph", note=e.get("note", ""))
            except Exception:
                pass

    async def capture_async(self, item: dict[str, Any], *, auto_enrich: bool = False) -> dict[str, Any]:
        """Async capture supporting optional borderline LLM resolution and background enrichment."""
        res, kg_edges = await asyncio.to_thread(self._capture_sync, item)
        if res.get("created") and res.get("possible_duplicates") and self._second_call is not None:
            top = res["possible_duplicates"][0]
            with self._db._read_conn() as conn:
                cand_row = conn.execute("SELECT canonical_name, current_company FROM founder_entities WHERE id = ? AND tenant_id = ?", (top["id"], self._tid)).fetchone()
            if cand_row is not None and await self._adjudicate_borderline(
                res["name"], res["company"], str(cand_row["canonical_name"]), str(cand_row["current_company"]),
            ):
                merged = await asyncio.to_thread(self.merge_founders, top["id"], res["id"], reason="llm_borderline_dedup")
                res["id"] = merged["winner_id"]
                res["merged_into"] = merged["winner_id"]
                res["resolved_by"] = f"llm_adjudicated({top['similarity']:.2f})"
                res["possible_duplicates"] = []

        self._sync_kg_edges(kg_edges)
        self._journal.write("founder_graph", action="capture", id=res["id"], created=res.get("created"), interaction=res.get("interaction_added"))
        if auto_enrich and self._exa is not None and (res.get("created") or not res.get("domain")):
            t = asyncio.create_task(self.enrich_founder(res["id"]))
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
        return res

    def merge_founders(self, winner_id: str, loser_id: str, *, reason: str = "manual_merge") -> dict[str, Any]:
        """Reversibly merge `loser_id` into `winner_id`, preserving all assertions and interactions."""
        with self._db._lock:
            win = self._root_id(winner_id)
            lose = self._root_id(loser_id)
            if win == lose:
                raise ValueError("Cannot merge a founder into themselves.")
            w_row = self._db._conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (win, self._tid)).fetchone()
            l_row = self._db._conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (lose, self._tid)).fetchone()
            if w_row is None or l_row is None:
                raise ValueError("Both winner_id and loser_id must exist.")

            ident_ids = [str(r["id"]) for r in self._db._conn.execute("SELECT id FROM founder_identifiers WHERE tenant_id = ? AND founder_id = ?", (self._tid, lose)).fetchall()]
            assert_ids = [str(r["id"]) for r in self._db._conn.execute("SELECT id FROM founder_assertions WHERE tenant_id = ? AND founder_id = ?", (self._tid, lose)).fetchall()]
            inter_ids = [str(r["id"]) for r in self._db._conn.execute("SELECT id FROM founder_interactions WHERE tenant_id = ? AND founder_id = ?", (self._tid, lose)).fetchall()]

            self._db._conn.execute("UPDATE founder_identifiers SET founder_id = ? WHERE tenant_id = ? AND founder_id = ?", (win, self._tid, lose))
            self._db._conn.execute("UPDATE founder_assertions SET founder_id = ? WHERE tenant_id = ? AND founder_id = ?", (win, self._tid, lose))
            self._db._conn.execute("UPDATE founder_interactions SET founder_id = ? WHERE tenant_id = ? AND founder_id = ?", (win, self._tid, lose))

            ts = self._stamp()
            merged_tags = sorted(set(json.loads(w_row["tags_json"] or "[]")) | set(json.loads(l_row["tags_json"] or "[]")))
            self._db._conn.execute(
                "UPDATE founder_entities SET "
                "current_company = CASE WHEN current_company = '' THEN ? ELSE current_company END, "
                "current_domain = CASE WHEN current_domain = '' THEN ? ELSE current_domain END, "
                "revisit_at = CASE WHEN revisit_at = '' THEN ? ELSE revisit_at END, "
                "attio_person_id = CASE WHEN attio_person_id = '' THEN ? ELSE attio_person_id END, "
                "tags_json = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (l_row["current_company"], l_row["current_domain"], l_row["revisit_at"], l_row["attio_person_id"], json.dumps(merged_tags), ts, win, self._tid),
            )
            self._db._conn.execute(
                "UPDATE founder_entities SET merged_into = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (win, ts, lose, self._tid),
            )
            mid = "fmrg_" + secrets.token_hex(4)
            self._db._conn.execute(
                "INSERT INTO founder_merge_log(id, tenant_id, winner_id, loser_id, reason, moved_identifiers_json, moved_assertions_json, moved_interactions_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, self._tid, win, lose, _clean(reason, 120), json.dumps(ident_ids), json.dumps(assert_ids), json.dumps(inter_ids), ts),
            )
            self._recompute_relationship_locked(win)
            self._refresh_fts_locked(win)
            self._refresh_fts_locked(lose)
            self._db._conn.commit()
        self._journal.write("founder_graph", action="merge", merge_id=mid, winner=win, loser=lose)
        return {"merge_id": mid, "winner_id": win, "loser_id": lose, "moved_interactions": len(inter_ids)}

    def unmerge_founder(self, merge_id: str) -> dict[str, Any]:
        """Reverse a prior merge by ID, restoring all moved identifiers, assertions, and interactions."""
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM founder_merge_log WHERE id = ? AND tenant_id = ? AND reverted_at = ''",
                (merge_id.strip(), self._tid),
            ).fetchone()
            if row is None:
                raise ValueError(f"No active merge log found for {merge_id!r}.")
            win, lose = str(row["winner_id"]), str(row["loser_id"])
            for tbl, col in (
                ("founder_identifiers", "moved_identifiers_json"),
                ("founder_assertions", "moved_assertions_json"),
                ("founder_interactions", "moved_interactions_json"),
            ):
                ids = json.loads(row[col] or "[]")
                if ids:
                    ph = ",".join("?" for _ in ids)
                    self._db._conn.execute(f"UPDATE {tbl} SET founder_id = ? WHERE tenant_id = ? AND id IN ({ph})", [lose, self._tid, *ids])
            ts = self._stamp()
            self._db._conn.execute("UPDATE founder_entities SET merged_into = '', updated_at = ? WHERE id = ? AND tenant_id = ?", (ts, lose, self._tid))
            self._db._conn.execute("UPDATE founder_merge_log SET reverted_at = ? WHERE id = ? AND tenant_id = ?", (ts, merge_id.strip(), self._tid))
            self._recompute_relationship_locked(win)
            self._recompute_relationship_locked(lose)
            self._refresh_fts_locked(win)
            self._refresh_fts_locked(lose)
            self._db._conn.commit()
        self._journal.write("founder_graph", action="unmerge", merge_id=merge_id, restored=lose)
        return {"merge_id": merge_id, "winner_id": win, "restored_id": lose}

    def recall(
        self,
        query: str = "",
        *,
        status: str = "",
        team_member: str = "",
        revisit_due: bool = False,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Hybrid FTS5 + embedding + filter recall across active canonical founders."""
        lim = max(1, min(50, int(limit)))
        with self._db._read_conn() as conn:
            clauses = ["tenant_id = ?", "merged_into = ''"]
            params: list[Any] = [self._tid]
            if status:
                clauses.append("lower(status) = ?")
                params.append(status.strip().lower())
            if revisit_due:
                today_s = self._now().strftime("%Y-%m-%d")
                clauses.append("revisit_at != '' AND substr(revisit_at, 1, 10) <= ?")
                params.append(today_s)
            rows = conn.execute(
                f"SELECT * FROM founder_entities WHERE {' AND '.join(clauses)} ORDER BY relationship_score DESC, last_touched_at DESC LIMIT 250",
                params,
            ).fetchall()

            if team_member:
                tm = team_member.strip().lower()
                ok_ids = {
                    str(r["founder_id"])
                    for r in conn.execute(
                        "SELECT DISTINCT founder_id FROM founder_interactions WHERE tenant_id = ? AND lower(team_member) LIKE ?",
                        (self._tid, f"%{tm}%"),
                    ).fetchall()
                }
                rows = [r for r in rows if str(r["id"]) in ok_ids]

            fts_ranks: dict[str, int] = {}
            q_clean = _clean(query, 160)
            if q_clean:
                fts_q = _fts_query(q_clean)
                if fts_q:
                    try:
                        for idx, fr in enumerate(
                            conn.execute("SELECT founder_id FROM founder_fts WHERE tenant_id = ? AND text MATCH ? LIMIT 40", (self._tid, fts_q)).fetchall()
                        ):
                            fts_ranks[str(fr["founder_id"])] = idx + 1
                    except Exception:
                        pass

        if not q_clean:
            return [dict(r) for r in rows[:lim]]

        q_emb = self._embed_text(q_clean)
        q_low = q_clean.lower()
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            d = dict(r)
            fid = d["id"]
            try:
                emb = json.loads(d.get("embedding_json") or "[]")
            except ValueError:
                emb = []
            cos = cosine_sim(q_emb, emb) if emb else 0.0
            tri = max(_trigram_sim(q_clean, d["canonical_name"]), _trigram_sim(q_clean, d["current_company"]))
            fts_bonus = (1.0 / (2.0 + fts_ranks[fid])) if fid in fts_ranks else 0.0
            sub_bonus = 0.45 if (q_low in str(d["canonical_name"]).lower() or q_low in str(d["current_company"]).lower() or q_low in str(d["current_domain"]).lower()) else 0.0
            score = fts_bonus + sub_bonus + 0.35 * tri + 0.25 * cos
            if fid in fts_ranks or sub_bonus > 0 or tri >= 0.45 or cos >= 0.35:
                scored.append((score, d))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [d for _, d in scored[:lim]]

    def history(self, founder_id_or_name: str) -> dict[str, Any] | None:
        """Return full bi-temporal career timeline, identifiers, interactions, and warm paths for one founder."""
        key = _clean(founder_id_or_name, 140)
        if not key:
            return None
        with self._db._read_conn() as conn:
            row = conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (key, self._tid)).fetchone()
            if row is not None and row["merged_into"]:
                row = conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (row["merged_into"], self._tid)).fetchone()
            if row is None:
                found_id = self._lookup_exact_locked([("email", key), ("linkedin", key), ("alias", key)])
                if found_id:
                    row = conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (found_id, self._tid)).fetchone()
            if row is None:
                matches = self.recall(key, limit=1)
                if not matches:
                    return None
                row = conn.execute("SELECT * FROM founder_entities WHERE id = ? AND tenant_id = ?", (matches[0]["id"], self._tid)).fetchone()
            fid = str(row["id"])
            idents = [dict(r) for r in conn.execute("SELECT kind, value, source_ref, created_at FROM founder_identifiers WHERE tenant_id = ? AND founder_id = ? ORDER BY created_at", (self._tid, fid)).fetchall()]
            assertions = [dict(r) for r in conn.execute("SELECT id, predicate, object_val, valid_from, valid_until, observed_at, source_ref FROM founder_assertions WHERE tenant_id = ? AND founder_id = ? ORDER BY valid_from DESC", (self._tid, fid)).fetchall()]
            interactions = [dict(r) for r in conn.execute("SELECT id, happened_at, team_member, channel, verdict, introducer, depth_weight, summary, source_ref FROM founder_interactions WHERE tenant_id = ? AND founder_id = ? ORDER BY happened_at DESC", (self._tid, fid)).fetchall()]
        kg_links = self._kg.query(str(row["canonical_name"]), limit=8) if self._kg is not None else []
        return {
            "entity": dict(row),
            "identifiers": idents,
            "assertions": assertions,
            "interactions": interactions,
            "knowledge_edges": [{"subject": e.get("subject"), "predicate": e.get("predicate"), "object": e.get("object")} for e in kg_links],
        }

    def prefetch_matches(self, names: list[str], *, limit: int = 3) -> list[str]:
        """Fast synchronous lookup used by SpeculativePrefetcher (<10ms) when a founder/company is mentioned."""
        seen: set[str] = set()
        out: list[str] = []
        for nm in names[:3]:
            for row in self.recall(nm, limit=2):
                fid = str(row["id"])
                if fid in seen:
                    continue
                seen.add(fid)
                comp = f" ({row['current_company']})" if row.get("current_company") else ""
                warm = f" | {row['warmest_path']}" if row.get("warmest_path") else ""
                rev = f" | revisit {row['revisit_at']}" if row.get("revisit_at") else ""
                out.append(f"{row['canonical_name']}{comp} [{row['status']}, rel={row['relationship_score']}{warm}{rev}]")
                if len(out) >= limit:
                    return out
        return out

    async def enrich_founder(self, founder_id_or_name: str) -> dict[str, Any]:
        """Run public Exa waterfall enrichment to resolve LinkedIn/GitHub/X/domain, pedigree, and deltas."""
        hist = await asyncio.to_thread(self.history, founder_id_or_name)
        if hist is None:
            raise ValueError(f"Founder {founder_id_or_name!r} not found.")
        ent = hist["entity"]
        fid = str(ent["id"])
        name = str(ent["canonical_name"])
        company = str(ent["current_company"])
        domain = str(ent["current_domain"])
        if self._exa is None:
            return {"founder_id": fid, "enriched": False, "reason": "No public web search backend available."}

        query = " ".join(part for part in (f'"{name}"', f'"{company}"' if company else domain, "founder linkedin github") if part)
        hits = await asyncio.to_thread(self._exa.search, query, 5)
        blob_parts: list[str] = []
        found_li = found_gh = found_x = found_dom = ""
        for h in hits or ():
            url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "")
            title = str(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "")
            snippet = str(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "")
            blob_parts.append(f"{title} {snippet} {url}")
            low_u = url.lower()
            if "linkedin.com/in/" in low_u and not found_li:
                found_li = url
            elif "github.com/" in low_u and not found_gh:
                found_gh = url
            elif ("x.com/" in low_u or "twitter.com/" in low_u) and not found_x:
                found_x = url
            elif not found_dom and url.startswith("http"):
                d = _norm_domain(url)
                if d and not any(skip in d for skip in ("linkedin.com", "github.com", "x.com", "twitter.com", "crunchbase.com", "ycombinator.com", "techcrunch.com")):
                    found_dom = d

        blob = " ".join(blob_parts)
        ped_hits = sorted(set(m.group(0).strip() for m in PEDIGREE_RE.finditer(blob)))
        coh_hits = sorted(set(m.group(0).strip() for m in COHORT_PEDIGREE_RE.finditer(blob)))
        ped_score = min(100, len(ped_hits) * 20 + len(coh_hits) * 25)
        mom_score = min(100, (25 if re.search(r"\b(launch|launched|seed|series\s+a|raised|funding|stealth)\b", blob, re.I) else 0) + (15 if found_gh else 0) + len(hits or []) * 8)

        ts = self._stamp()
        delta_notes: list[str] = []
        with self._db._lock:
            if found_li:
                self._add_identifier_locked(fid, "linkedin", found_li, source_ref="exa_enrich", confidence=0.85)
                delta_notes.append(f"linkedin={found_li}")
            if found_gh:
                self._add_identifier_locked(fid, "github", found_gh, source_ref="exa_enrich", confidence=0.85)
                delta_notes.append(f"github={found_gh}")
            if found_x:
                self._add_identifier_locked(fid, "x", found_x, source_ref="exa_enrich", confidence=0.8)
                delta_notes.append(f"x={found_x}")
            if found_dom and not domain:
                self._add_identifier_locked(fid, "domain", found_dom, source_ref="exa_enrich", confidence=0.75)
                self._assert_locked(fid, "current_domain", found_dom, valid_from=ts, source_ref="exa_enrich")
                self._db._conn.execute("UPDATE founder_entities SET current_domain = ? WHERE id = ? AND tenant_id = ?", (found_dom, fid, self._tid))
                delta_notes.append(f"domain={found_dom}")
            for p in ped_hits + coh_hits:
                self._assert_locked(fid, "pedigree", p, valid_from=ts, source_ref="exa_enrich", supersede=False)
            self._db._conn.execute(
                "UPDATE founder_entities SET pedigree_score = MAX(pedigree_score, ?), momentum_score = MAX(momentum_score, ?), "
                "enrichment_json = ?, last_enriched_at = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (ped_score, mom_score, json.dumps({"pedigree": ped_hits + coh_hits, "deltas": delta_notes, "hits": len(hits or [])}), ts, ts, fid, self._tid),
            )
            self._refresh_fts_locked(fid)
            self._db._conn.commit()
        self._journal.write("founder_graph", action="enrich", id=fid, pedigree=ped_score, momentum=mom_score)
        return {
            "founder_id": fid,
            "name": name,
            "enriched": True,
            "pedigree_score": ped_score,
            "momentum_score": mom_score,
            "signals": ped_hits + coh_hits,
            "deltas": delta_notes,
        }

    async def ingest_ambient_sources(self, *, days: int = 2) -> dict[str, int]:
        """Passively ingest founder/intro senders from ALL connected Gmail accounts & Calendar meetings."""
        if self._apps is None:
            return {"candidates": 0, "created": 0, "interactions": 0}
        d = max(1, min(7, int(days)))
        now_dt = self._now()
        since = now_dt - timedelta(days=d)
        my_emails: set[str] = set()
        mails: list[dict[str, Any]] = []
        query = f"newer_than:{d}d in:inbox -from:me"

        if hasattr(self._apps, "for_each_account"):
            async def _sweep_gmail(_acct: dict[str, str]) -> dict[str, Any]:
                addr = ""
                try:
                    addr = (await self._apps.my_address() or "").strip().lower()
                except Exception:
                    addr = ""
                rows: list[dict[str, Any]] = []
                try:
                    if hasattr(self._apps, "messages_for_code"):
                        rows = await self._apps.messages_for_code(query, limit=25, verbose=False) or []
                    else:
                        rows = await self._apps.messages(query, 25) or []
                except Exception:
                    rows = []
                return {"addr": addr, "rows": rows}

            try:
                per_acct = await self._apps.for_each_account("gmail", _sweep_gmail)
            except Exception:
                per_acct = []
            for entry in per_acct or ():
                if isinstance(entry, dict):
                    if entry.get("addr"):
                        my_emails.add(str(entry["addr"]).lower())
                    mails.extend([r for r in (entry.get("rows") or ()) if isinstance(r, dict)])
        if not mails and not my_emails:
            try:
                mine = (await self._apps.my_address()).strip().lower()
                if mine:
                    my_emails.add(mine)
            except Exception:
                pass
            try:
                if hasattr(self._apps, "messages_for_code"):
                    mails = await self._apps.messages_for_code(query, limit=25, verbose=False) or []
                else:
                    mails = await self._apps.messages(query, 40) or []
            except Exception:
                mails = []

        events: list[dict[str, Any]] = []
        try:
            if hasattr(self._apps, "events_snapshot"):
                events = await self._apps.events_snapshot(now_dt, back_days=d, ahead_days=2) or []
            else:
                events = await self._apps.events_between(since, now_dt) or []
        except Exception:
            events = []

        cands = (
            extract_ambient_mail_candidates(mails, my_emails=my_emails)
            + extract_ambient_calendar_candidates(events, my_emails=my_emails)
        )
        created = 0
        interactions = 0
        for c in cands[:40]:
            try:
                res = await self.capture_async(c, auto_enrich=False)
                if res.get("created"):
                    created += 1
                if res.get("interaction_added"):
                    interactions += 1
            except Exception:
                continue
        self._journal.write("founder_graph", action="ambient_ingest", accounts=len(my_emails), candidates=len(cands), created=created, interactions=interactions)
        return {"candidates": len(cands), "created": created, "interactions": interactions}

    async def handle_push_event(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """Debounced real-time ambient ingestion triggered by EventBus Gmail/Calendar push deltas."""
        etype = str(event.get("event_type") or "").strip().lower()
        if etype not in ("mail_delta", "calendar_delta", "mail_urgent", "calendar_change"):
            return None
        now_m = time.monotonic()
        last = float(getattr(self, "_push_ingest_last", 0.0) or 0.0)
        deb = float(getattr(self, "push_ingest_debounce_s", 600.0) or 600.0)
        if last > 0 and (now_m - last) < deb:
            return {"debounced": True, "event_type": etype}
        self._push_ingest_last = now_m
        return await self.ingest_ambient_sources(days=1)

    async def check_deltas(self, notify_fn: Callable[[str], Awaitable[None]] | None = None) -> list[str]:
        """Surface due revisit reminders & anti-portfolio breakout deltas without spamming."""
        now_dt = self._now()
        today_s = now_dt.strftime("%Y-%m-%d")
        stale_cutoff = (now_dt - timedelta(days=14)).strftime("%Y-%m-%d")
        with self._db._lock:
            due = self._db._conn.execute(
                "SELECT id, canonical_name, current_company, revisit_at, status, warmest_path "
                "FROM founder_entities WHERE tenant_id = ? AND merged_into = '' AND revisit_at != '' "
                "AND substr(revisit_at, 1, 10) <= ? AND (last_checked_at = '' OR substr(last_checked_at, 1, 10) < ?) "
                "ORDER BY relationship_score DESC LIMIT 8",
                (self._tid, today_s, today_s),
            ).fetchall()
            lines: list[str] = []
            ts = self._stamp()
            for r in due:
                comp = f" ({r['current_company']})" if r["current_company"] else ""
                warm = f" — {r['warmest_path']}" if r["warmest_path"] else ""
                lines.append(f"- **{r['canonical_name']}**{comp}: due for revisit ({r['revisit_at']}){warm}")
                self._db._conn.execute("UPDATE founder_entities SET last_checked_at = ? WHERE id = ? AND tenant_id = ?", (ts, r["id"], self._tid))
            watch_rows = [
                dict(r)
                for r in self._db._conn.execute(
                    "SELECT id, canonical_name, current_company, current_domain, status, momentum_score, enrichment_json, last_enriched_at "
                    "FROM founder_entities WHERE tenant_id = ? AND merged_into = '' AND status IN ('passed', 'watching', 'revisit') "
                    "AND (last_enriched_at = '' OR substr(last_enriched_at, 1, 10) <= ?) "
                    "ORDER BY relationship_score DESC LIMIT 6",
                    (self._tid, stale_cutoff),
                ).fetchall()
            ]
            self._db._conn.commit()

        breakouts: list[str] = []
        if self._exa is not None and watch_rows:
            for w in watch_rows:
                fid = str(w["id"])
                prev_dom = str(w.get("current_domain") or "")
                prev_mom = int(w.get("momentum_score") or 0)
                try:
                    prev_meta = json.loads(w.get("enrichment_json") or "{}")
                except ValueError:
                    prev_meta = {}
                seen_alerts = set(prev_meta.get("alerted_deltas") or [])
                try:
                    enr = await self.enrich_founder(fid)
                except Exception:
                    continue
                new_deltas = [d for d in (enr.get("deltas") or []) if str(d).startswith("domain=")]
                mom_jump = int(enr.get("momentum_score") or 0) - prev_mom
                fresh_tags: list[str] = []
                for d in new_deltas:
                    if not prev_dom and d not in seen_alerts:
                        fresh_tags.append(d)
                if mom_jump >= 25 and f"mom>={enr.get('momentum_score')}" not in seen_alerts:
                    fresh_tags.append(f"momentum +{mom_jump} -> {enr.get('momentum_score')}")
                if fresh_tags:
                    comp = f" ({w['current_company']})" if w.get("current_company") else ""
                    breakouts.append(f"- **{w['canonical_name']}**{comp} [{w['status']} breakout]: {', '.join(fresh_tags)}")
                    updated_alerts = sorted(seen_alerts | set(fresh_tags))[-12:]
                    with self._db._lock:
                        cur_row = self._db._conn.execute("SELECT enrichment_json FROM founder_entities WHERE id = ? AND tenant_id = ?", (fid, self._tid)).fetchone()
                        cur_meta = json.loads(cur_row["enrichment_json"] or "{}") if cur_row else {}
                        cur_meta["alerted_deltas"] = updated_alerts
                        self._db._conn.execute(
                            "UPDATE founder_entities SET enrichment_json = ? WHERE id = ? AND tenant_id = ?",
                            (json.dumps(cur_meta), fid, self._tid),
                        )
                        self._db._conn.commit()

        if self._stealth_radar is not None and watch_rows:
            try:
                radar_feed = {c["person_name"].lower(): c for c in self._stealth_radar.feed(min_score=60, limit=30)}
                for w in watch_rows:
                    cand = radar_feed.get(str(w["canonical_name"]).lower())
                    if cand is None:
                        continue
                    fid = str(w["id"])
                    tag = f"stealth:{cand['stage']}:{cand['stealth_score']}"
                    prev_meta = json.loads(w.get("enrichment_json") or "{}")
                    seen_alerts = set(prev_meta.get("alerted_deltas") or [])
                    if tag in seen_alerts:
                        continue
                    comp = f" ({w['current_company']})" if w.get("current_company") else ""
                    breakouts.append(f"- **{w['canonical_name']}**{comp} [stealth breakout]: score {cand['stealth_score']}/100 ({', '.join(cand['signal_types'])})")
                    with self._db._lock:
                        cur_meta = dict(prev_meta)
                        cur_meta["alerted_deltas"] = sorted(seen_alerts | {tag})[-12:]
                        self._db._conn.execute("UPDATE founder_entities SET enrichment_json = ? WHERE id = ? AND tenant_id = ?", (json.dumps(cur_meta), fid, self._tid))
                        self._db._conn.commit()
            except Exception:
                pass

        combined = lines + breakouts
        if combined and notify_fn is not None:
            parts: list[str] = []
            if lines:
                parts.append("**Founder Revisit Radar:**\n" + "\n".join(lines[:6]))
            if breakouts:
                parts.append("**Anti-Portfolio Breakout Radar:**\n" + "\n".join(breakouts[:6]))
            try:
                await notify_fn("\n\n".join(parts))
            except Exception as e:
                self._journal.write("error", where="founder_graph.notify", error=type(e).__name__)
        return combined

    async def run_forever(self, notify_fn: Any = None, *, interval_s: float = 12 * 3600.0) -> None:
        sender = getattr(notify_fn, "send", notify_fn)
        await asyncio.sleep(300.0)
        while True:
            try:
                if self._apps is not None:
                    await self.ingest_ambient_sources()
                await self.check_deltas(sender)
            except Exception as e:
                self._journal.write("error", where="founder_graph.loop", error=type(e).__name__)
            await asyncio.sleep(interval_s)

    async def debrief_founder(self, item: dict[str, Any]) -> dict[str, Any]:
        """Close the loop after a founder/partner call: capture status/revisit/takeaways and optionally stage a Gmail draft."""
        payload = {
            "name": item.get("name") or item.get("founder"),
            "company": item.get("company") or item.get("current_company") or "",
            "domain": item.get("domain") or "",
            "email": item.get("email") or item.get("draft_to") or "",
            "linkedin": item.get("linkedin") or "",
            "status": item.get("status") or item.get("verdict") or "met",
            "verdict": item.get("verdict") or item.get("status") or "met",
            "revisit_at": item.get("revisit_at") or "",
            "team_member": item.get("team_member") or "",
            "introducer": item.get("introducer") or "",
            "channel": item.get("channel") or "call_debrief",
            "summary": item.get("summary") or item.get("takeaways") or item.get("note") or "",
            "date": item.get("date") or "",
            "source_ref": item.get("source_ref") or f"debrief:{self._stamp()[:16]}",
        }
        res = await self.capture_async(payload, auto_enrich=bool(item.get("auto_enrich", False)))
        draft_to = _clean(item.get("draft_to") or item.get("email") or "", 140)
        draft_sub = _clean(item.get("draft_subject") or "", 180)
        draft_body = str(item.get("draft_body") or "").strip()
        draft_created = False
        draft_detail = ""
        if draft_to and draft_body and self._apps is not None:
            try:
                handlers = self._apps.handlers()
                md = handlers.get("mail_draft")
                if md is not None:
                    if not draft_sub:
                        comp = res.get("company") or "our chat"
                        draft_sub = f"Following up — {comp}"
                    out = await md({"to": draft_to, "subject": draft_sub, "body": draft_body})
                    draft_created = not bool(out.get("is_error"))
                    draft_detail = "\n".join(str(c.get("text", "")) for c in (out.get("content") or []) if isinstance(c, dict))[:180]
            except Exception as e:
                draft_detail = f"Draft skipped ({type(e).__name__})"
        self._journal.write("founder_graph", action="debrief", id=res["id"], status=res["status"], draft=draft_created)
        return {
            "founder_id": res["id"],
            "name": res["name"],
            "company": res["company"],
            "status": res["status"],
            "revisit_at": str(payload["revisit_at"] or ""),
            "relationship_score": res["relationship_score"],
            "warmest_path": res["warmest_path"],
            "draft_created": draft_created,
            "draft_detail": draft_detail,
        }

    @staticmethod
    def _parse_attio_person(r: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(r, dict):
            return None
        # Supports both Attio REST v2 (`values: {attr: [{...}]}`) and MCP flattened (`attributes: {...}`) shapes.
        if isinstance(r.get("values"), dict):
            vals = r["values"]
            nm = ""
            nlist = vals.get("name")
            if isinstance(nlist, list) and nlist:
                n0 = nlist[0]
                if isinstance(n0, dict):
                    nm = str(n0.get("full_name") or f"{n0.get('first_name', '')} {n0.get('last_name', '')}").strip()
                else:
                    nm = str(n0).strip()
            elif isinstance(nlist, str):
                nm = nlist.strip()
            em = ""
            elist = vals.get("email_addresses")
            if isinstance(elist, list) and elist:
                e0 = elist[0]
                em = str(e0.get("email_address") or "") if isinstance(e0, dict) else str(e0 or "")
            if not nm:
                return None
            rid = str((r.get("id") or {}).get("record_id") if isinstance(r.get("id"), dict) else (r.get("record_id") or r.get("id") or nm))
            return {"name": nm, "email": em.strip().lower(), "channel": "crm_backfill", "status": "watching", "source_ref": f"backfill:attio:{rid}"}
        attrs = r.get("attributes") if isinstance(r.get("attributes"), dict) else r
        nm = str(attrs.get("name") or attrs.get("full_name") or "").strip()
        em_raw = attrs.get("email_addresses") or attrs.get("email") or ""
        em = em_raw[0] if isinstance(em_raw, list) and em_raw else str(em_raw or "")
        if isinstance(em, dict):
            em = str(em.get("email_address") or "")
        if not nm:
            return None
        rid = str((r.get("id") or {}).get("record_id") if isinstance(r.get("id"), dict) else (r.get("id") or nm))
        return {"name": nm, "email": em.strip().lower(), "channel": "crm_backfill", "status": "watching", "source_ref": f"backfill:attio:{rid}"}

    async def backfill_history(
        self,
        *,
        days: int = 180,
        max_mails: int = 100,
        include_attio: bool = True,
    ) -> dict[str, Any]:
        """Idempotently backfill historical Friday Reviews, founder mail, calendar meetings, and CRM records."""
        look_days = max(7, min(365, int(days or 180)))
        lim = max(10, min(150, int(max_mails or 100)))
        batch_lim = min(25, lim)
        now_dt = self._now()
        cands: list[dict[str, Any]] = []
        mails_scanned = threads_expanded = cal_scanned = attio_scanned = 0
        errors: list[str] = []
        accounts_checked: list[str] = []
        my_emails: set[str] = set()

        async def _scan_mail_account(acct_name: str) -> None:
            nonlocal mails_scanned, threads_expanded
            try:
                addr = (await self._apps.my_address()).strip().lower()
                if addr:
                    my_emails.add(addr)
            except Exception as exc:
                errors.append(f"mail_profile({acct_name}): {type(exc).__name__}")

            q_reviews = f'("Friday Review" OR "Weekly Review") newer_than:{look_days}d'
            q_deals = f'("pitch deck" OR "pre-seed" OR "seed" OR "intro" OR "founder") newer_than:{look_days}d -category:promotions -category:social'
            seen_mids: set[str] = set()
            acct_mails: list[dict[str, Any]] = []
            review_tids: list[str] = []
            seen_tids: set[str] = set()

            for tag, q in (("reviews", q_reviews), ("deals", q_deals)):
                try:
                    if hasattr(self._apps, "messages_for_code"):
                        rows = await self._apps.messages_for_code(q, limit=batch_lim, verbose=False) or []
                    else:
                        rows = await self._apps.messages(q, limit=batch_lim) or []
                except Exception as exc:
                    errors.append(f"mail({acct_name}:{tag}): {type(exc).__name__}: {str(exc)[:110]}")
                    continue
                for m in rows:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("messageId") or m.get("message_id") or m.get("id") or "").strip()
                    tid = str(m.get("threadId") or m.get("thread_id") or "").strip()
                    sig = mid or tid or str(m.get("subject") or "")[:40]
                    if sig and sig in seen_mids:
                        continue
                    if sig:
                        seen_mids.add(sig)
                    acct_mails.append(m)
                    subj_low = str(m.get("subject") or "").lower()
                    if tid and (tag == "reviews" or "review" in subj_low or "weekly" in subj_low or "friday" in subj_low):
                        if tid not in seen_tids:
                            seen_tids.add(tid)
                            review_tids.append(tid)

            mails_scanned += len(acct_mails)
            cands.extend(extract_ambient_mail_candidates(acct_mails, my_emails=my_emails))

            expanded_mids: set[str] = set()
            if hasattr(self._apps, "_fetch_thread") and review_tids:
                sem = asyncio.Semaphore(4)

                async def _pull(tid: str) -> list[dict[str, Any]]:
                    async with sem:
                        try:
                            return await self._apps._fetch_thread(tid) or []
                        except Exception as exc:
                            errors.append(f"mail_thread({acct_name}:{tid[:12]}): {type(exc).__name__}")
                            return []

                batches = await asyncio.gather(*(_pull(t) for t in review_tids[:20]))
                for tmsgs in batches:
                    if not tmsgs:
                        continue
                    threads_expanded += 1
                    for tm in tmsgs:
                        if not isinstance(tm, dict):
                            continue
                        tmid = str(tm.get("messageId") or tm.get("message_id") or tm.get("id") or "").strip()
                        if tmid:
                            expanded_mids.add(tmid)
                        body = str(tm.get("messageText") or tm.get("body") or tm.get("snippet") or "")
                        if body:
                            stamp = _clean(tm.get("messageTimestamp") or tm.get("date") or "", 32)
                            cands.extend(extract_friday_review_founders(
                                body,
                                source_ref=f"backfill:mail:{tmid or len(cands)}",
                                default_date=stamp[:10] if len(stamp) >= 10 and stamp[:4].isdigit() else "",
                            ))

            for m in acct_mails:
                mid = str(m.get("messageId") or m.get("message_id") or m.get("id") or "").strip()
                if mid and mid in expanded_mids:
                    continue
                subj = str(m.get("subject") or "")
                body = str(m.get("messageText") or m.get("body") or m.get("snippet") or "")
                if ("review" in subj.lower() or "|" in body) and body:
                    stamp = _clean(m.get("messageTimestamp") or m.get("date") or "", 32)
                    cands.extend(extract_friday_review_founders(
                        body,
                        source_ref=f"backfill:mail:{mid or subj[:20]}",
                        default_date=stamp[:10] if len(stamp) >= 10 and stamp[:4].isdigit() else "",
                    ))

        async def _scan_cal_account(acct_name: str) -> None:
            nonlocal cal_scanned
            cal_days = min(look_days, 120)
            for start_off in range(0, cal_days, 30):
                s_dt = now_dt - timedelta(days=min(cal_days, start_off + 30))
                e_dt = now_dt - timedelta(days=start_off)
                try:
                    evs = await self._apps.events_between(s_dt, e_dt) or []
                    cal_scanned += len(evs)
                    cands.extend(extract_ambient_calendar_candidates(evs, my_emails=my_emails))
                except Exception as exc:
                    errors.append(f"calendar({acct_name}): {type(exc).__name__}: {str(exc)[:100]}")
                    continue

        if self._apps is not None:
            if hasattr(self._apps, "for_each_account"):
                async def _mail_runner(acct: dict[str, str]) -> None:
                    label = str(acct.get("name") or acct.get("id") or "main")
                    accounts_checked.append(f"mail:{label}")
                    await _scan_mail_account(label)

                async def _cal_runner(acct: dict[str, str]) -> None:
                    label = str(acct.get("name") or acct.get("id") or "main")
                    accounts_checked.append(f"cal:{label}")
                    await _scan_cal_account(label)

                for acct, _out, err in await self._apps.for_each_account("gmail", _mail_runner):
                    if err is not None:
                        errors.append(f"mail_acct({acct.get('name', 'main')}): {type(err).__name__}: {str(err)[:100]}")
                for acct, _out, err in await self._apps.for_each_account("googlecalendar", _cal_runner):
                    if err is not None:
                        errors.append(f"cal_acct({acct.get('name', 'main')}): {type(err).__name__}: {str(err)[:100]}")
            else:
                accounts_checked.append("mail:main")
                await _scan_mail_account("main")
                accounts_checked.append("cal:main")
                await _scan_cal_account("main")

        if include_attio and self._attio is not None:
            try:
                from .attio_layout import parse
                try:
                    raw_a = await self._attio._call(self._attio._b.call("list-records", {"object": "people", "limit": 100, "offset": 0}))
                except Exception:
                    raw_a = await self._attio._call(self._attio._b.call("search-records", {"object": "people", "query": "@", "limit": 50}))
                res_a = parse(raw_a)
                rows_a = res_a.get("records") or res_a.get("results") or []
                attio_scanned = len(rows_a)
                for r in rows_a:
                    parsed = self._parse_attio_person(r)
                    if parsed is not None:
                        cands.append(parsed)
            except Exception as exc:
                errors.append(f"attio: {type(exc).__name__}: {str(exc)[:110]}")

        created = interactions = 0
        for item in cands[:400]:
            try:
                res = await self.capture_async(item, auto_enrich=False)
                if res.get("created"):
                    created += 1
                if res.get("interaction_added"):
                    interactions += 1
            except Exception:
                continue
        self._journal.write(
            "founder_graph",
            action="backfill",
            mails=mails_scanned,
            threads=threads_expanded,
            events=cal_scanned,
            attio=attio_scanned,
            created=created,
            interactions=interactions,
            accounts=len(accounts_checked),
            errors=len(errors),
        )
        return {
            "mails_scanned": mails_scanned,
            "threads_expanded": threads_expanded,
            "calendar_events": cal_scanned,
            "attio_records": attio_scanned,
            "created": created,
            "interactions": interactions,
            "accounts_checked": accounts_checked,
            "errors": errors,
        }

    def export_rows(self, *, status: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """Export deduplicated canonical founder rows + latest interaction for Google Sheets mirroring."""
        founders = self.recall("", status=status, limit=limit)
        out: list[dict[str, Any]] = []
        with self._db._read_conn() as conn:
            for f in founders:
                fid = f["id"]
                latest = conn.execute(
                    "SELECT happened_at, team_member, verdict, introducer, summary FROM founder_interactions "
                    "WHERE tenant_id = ? AND founder_id = ? ORDER BY happened_at DESC LIMIT 1",
                    (self._tid, fid),
                ).fetchone()
                out.append({
                    "id": fid,
                    "name": f["canonical_name"],
                    "company": f["current_company"],
                    "domain": f["current_domain"],
                    "status": f["status"],
                    "revisit_at": f["revisit_at"],
                    "relationship_score": f["relationship_score"],
                    "pedigree_score": f["pedigree_score"],
                    "warmest_path": f["warmest_path"],
                    "last_touched_at": f["last_touched_at"],
                    "last_team_member": str(latest["team_member"]) if latest else "",
                    "last_verdict": str(latest["verdict"]) if latest else "",
                    "last_summary": str(latest["summary"]) if latest else "",
                })
        return out

    def register_into(self, registry: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        """Register all 8 Founder Intelligence Graph tools into the v2 CapabilityRegistry."""
        tcheck = tainted_fn or (lambda _t: [])

        async def _capture(args: dict[str, Any]) -> dict[str, Any]:
            batch = args.get("founders")
            items = [x for x in batch if isinstance(x, dict)] if isinstance(batch, list) and batch else [args]
            auto_enrich = bool(args.get("auto_enrich", False))
            results: list[dict[str, Any]] = []
            for raw in items[:50]:
                try:
                    results.append(await self.capture_async(raw, auto_enrich=auto_enrich))
                except ValueError as e:
                    return _err(str(e))
            added = sum(1 for r in results if r.get("created"))
            ints = sum(1 for r in results if r.get("interaction_added"))
            lines = [
                f"- {r['name']} ({r['company'] or 'n/a'}) -> `{r['id']}` [{r['status']}, {r['resolved_by']}, rel={r['relationship_score']}]"
                + (f" (possible dup: {r['possible_duplicates'][0]['name']} `{r['possible_duplicates'][0]['id']}`)" if r.get("possible_duplicates") else "")
                for r in results[:15]
            ]
            return _ok(f"Captured {len(results)} founder(s) ({added} new, {ints} new interactions):\n" + "\n".join(lines))

        async def _recall(args: dict[str, Any]) -> dict[str, Any]:
            hits = await asyncio.to_thread(
                self.recall,
                str(args.get("query") or ""),
                status=str(args.get("status") or ""),
                team_member=str(args.get("team_member") or ""),
                revisit_due=bool(args.get("revisit_due", False)),
                limit=int(args.get("limit") or 12),
            )
            if not hits:
                return _ok("No matching founders in the Founder Intelligence Graph.")
            lines = [
                f"- **{r['canonical_name']}** ({r['current_company'] or 'unknown'}) `{r['id']}` | {r['status']} | rel={r['relationship_score']} | {r['warmest_path'] or 'no path logged'}"
                + (f" | revisit {r['revisit_at']}" if r.get("revisit_at") else "")
                for r in hits
            ]
            return _ok(f"Found {len(hits)} founder(s):\n" + "\n".join(lines))

        async def _history(args: dict[str, Any]) -> dict[str, Any]:
            h = await asyncio.to_thread(self.history, str(args.get("founder") or args.get("founder_id") or ""))
            if h is None:
                return _err("Founder not found in the Founder Intelligence Graph.")
            ent = h["entity"]
            lines = [
                f"**{ent['canonical_name']}** (`{ent['id']}`) | {ent['current_company'] or 'stealth/unknown'} | status: `{ent['status']}` | rel: {ent['relationship_score']} | pedigree: {ent['pedigree_score']}",
            ]
            if ent.get("warmest_path"):
                lines.append(f"Warmest path: {ent['warmest_path']}")
            if h["identifiers"]:
                lines.append("Identifiers: " + ", ".join(f"{i['kind']}:{i['value']}" for i in h["identifiers"][:8]))
            if h["assertions"]:
                lines.append("Timeline: " + "; ".join(f"{a['predicate']}={a['object_val']} ({a['valid_from'][:10]}..{a['valid_until'][:10] or 'now'})" for a in h["assertions"][:10]))
            if h["interactions"]:
                lines.append("Interactions:\n" + "\n".join(f"  - [{i['happened_at'][:10]}] {i['team_member'] or 'team'} ({i['channel']}, {i['verdict']}): {i['summary']}" for i in h["interactions"][:10]))
            return _ok("\n".join(lines))

        async def _merge(args: dict[str, Any]) -> dict[str, Any]:
            if args.get("merge_id"):
                out = await asyncio.to_thread(self.unmerge_founder, str(args["merge_id"]))
                return _ok(f"Unmerged `{out['merge_id']}`: restored `{out['restored_id']}` cleanly.")
            win = str(args.get("winner_id") or "").strip()
            lose = str(args.get("loser_id") or "").strip()
            if not (win and lose):
                return _err("Provide `winner_id` and `loser_id` (or `merge_id` to unmerge).")
            out = await asyncio.to_thread(self.merge_founders, win, lose, reason=str(args.get("reason") or "manual_merge"))
            return _ok(f"Merged `{out['loser_id']}` into `{out['winner_id']}` (`{out['merge_id']}`, reversible).")

        async def _enrich(args: dict[str, Any]) -> dict[str, Any]:
            target = str(args.get("founder") or args.get("founder_id") or "").strip()
            if not target:
                return _err("Provide `founder` or `founder_id`.")
            res = await self.enrich_founder(target)
            return _ok(
                f"Enriched {res.get('name')} (`{res.get('founder_id')}`): pedigree={res.get('pedigree_score')}, "
                f"momentum={res.get('momentum_score')}, deltas={res.get('deltas') or []}"
            )

        async def _export(args: dict[str, Any]) -> dict[str, Any]:
            rows = await asyncio.to_thread(self.export_rows, status=str(args.get("status") or ""), limit=int(args.get("limit") or 50))
            return _ok(json.dumps(rows, ensure_ascii=False))

        async def _debrief(args: dict[str, Any]) -> dict[str, Any]:
            try:
                out = await self.debrief_founder(args)
            except ValueError as e:
                return _err(str(e))
            msg = f"Logged debrief for **{out['name']}** ({out['company'] or 'n/a'}) -> `{out['founder_id']}` [{out['status']}, rel={out['relationship_score']}]"
            if out.get("revisit_at"):
                msg += f" | revisit {out['revisit_at']}"
            if out.get("draft_created"):
                msg += f"\nGmail follow-up draft created ({out['draft_detail']})"
            elif out.get("draft_detail"):
                msg += f"\nNote: {out['draft_detail']}"
            return _ok(msg)

        async def _backfill(args: dict[str, Any]) -> dict[str, Any]:
            stats = await self.backfill_history(
                days=int(args.get("days") or 180),
                max_mails=int(args.get("max_mails") or 100),
                include_attio=bool(args.get("include_attio", True)),
            )
            accts = ", ".join(stats.get("accounts_checked") or []) or "default"
            msg = (
                f"Historical backfill complete ({stats['mails_scanned']} mail(s), "
                f"{stats.get('threads_expanded', 0)} review thread(s) expanded, "
                f"{stats['calendar_events']} calendar event(s), {stats['attio_records']} CRM record(s); "
                f"accounts: {accts}): +{stats['created']} new founder(s), +{stats['interactions']} new interaction(s)."
            )
            errs = stats.get("errors") or []
            if errs:
                msg += "\nWarnings/errors: " + "; ".join(str(e) for e in errs[:6])
            return _ok(msg)

        registry.register(CapabilitySpec(
            name="founder_capture",
            description="Capture or deduplicate one or more founders and interactions into the canonical bi-temporal Founder Intelligence Graph (safe for scraped Friday Review emails, Gmail threads, and chat drops).",
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "company": {"type": "string"},
                    "domain": {"type": "string"},
                    "email": {"type": "string"},
                    "linkedin": {"type": "string"},
                    "x_handle": {"type": "string"},
                    "github": {"type": "string"},
                    "status": {"type": "string", "description": "watching | met | diligence | revisit | passed | invested"},
                    "revisit_at": {"type": "string", "description": "YYYY-MM-DD revisit date if applicable"},
                    "team_member": {"type": "string"},
                    "channel": {"type": "string"},
                    "verdict": {"type": "string"},
                    "introducer": {"type": "string"},
                    "summary": {"type": "string"},
                    "source_ref": {"type": "string"},
                    "date": {"type": "string"},
                    "auto_enrich": {"type": "boolean"},
                    "founders": {"type": "array", "items": {"type": "object"}, "description": "Optional batch list of founder objects for multi-row Friday Review ingestion"},
                },
            },
            handler=_capture,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Capture {len(a.get('founders') or []) or 1} founder record(s) into Founder Intelligence Graph",
        ))
        registry.register(CapabilitySpec(
            name="founder_recall",
            description="Search the bi-temporal Founder Intelligence Graph by founder, company, sector, verdict, team member, or due revisit dates.",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "status": {"type": "string"},
                    "team_member": {"type": "string"},
                    "revisit_due": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
            handler=_recall,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="founder_history",
            description="Inspect full bi-temporal career timeline, aliases, interactions, and warmest intro path for one founder.",
            schema={"type": "object", "properties": {"founder": {"type": "string"}}, "required": ["founder"]},
            handler=_history,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="founder_merge",
            description="Reversibly merge two duplicate founder records into one, or reverse a merge using `merge_id`.",
            schema={
                "type": "object",
                "properties": {
                    "winner_id": {"type": "string"},
                    "loser_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "merge_id": {"type": "string"},
                },
            },
            handler=_merge,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Unmerge {a.get('merge_id')}" if a.get("merge_id") else f"Merge founder {a.get('loser_id')} into {a.get('winner_id')}",
        ))
        registry.register(CapabilitySpec(
            name="founder_enrich",
            description="Run public web/LinkedIn/GitHub waterfall enrichment on a founder record to compute pedigree and momentum scores.",
            schema={"type": "object", "properties": {"founder": {"type": "string"}}, "required": ["founder"]},
            handler=_enrich,
            risk=READ,
            query=True,
            decide=lambda a: ASK if tcheck(str(a.get("founder") or "")) else ALLOW,
            describe=lambda a: f"Search public web to enrich founder `{a.get('founder', '')}`",
        ))
        registry.register(CapabilitySpec(
            name="founder_export",
            description="Export clean deduplicated founder projection rows as JSON for Google Sheets mirroring or partner reports.",
            schema={"type": "object", "properties": {"status": {"type": "string"}, "limit": {"type": "integer"}}},
            handler=_export,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="founder_debrief",
            description="Post-call close-loop: log founder call takeaways, verdict, and revisit date into Founder Intelligence Graph and optionally stage a Gmail follow-up draft (never sends email).",
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "company": {"type": "string"},
                    "email": {"type": "string"},
                    "status": {"type": "string", "description": "met | diligence | revisit | passed | invested | watching"},
                    "revisit_at": {"type": "string", "description": "YYYY-MM-DD revisit date"},
                    "team_member": {"type": "string"},
                    "introducer": {"type": "string"},
                    "summary": {"type": "string"},
                    "draft_to": {"type": "string"},
                    "draft_subject": {"type": "string"},
                    "draft_body": {"type": "string"},
                },
                "required": ["name"],
            },
            handler=_debrief,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Log post-call debrief for {a.get('name', 'founder')}" + (f" and create Gmail draft to {a.get('draft_to')}" if a.get("draft_body") else ""),
        ))
        registry.register(CapabilitySpec(
            name="founder_backfill",
            description="Run an idempotent historical backfill across past Friday Review emails, founder pitch threads, Calendar meetings, and existing CRM contacts into Founder Intelligence Graph.",
            schema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Lookback horizon in days (default 180, max 365)."},
                    "max_mails": {"type": "integer", "description": "Max emails to scan (default 100)."},
                    "include_attio": {"type": "boolean", "description": "Whether to import existing CRM people too (default true)."},
                },
            },
            handler=_backfill,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Backfill historical founders/interactions from last {a.get('days', 180)} days of mail/calendar/CRM",
        ))
