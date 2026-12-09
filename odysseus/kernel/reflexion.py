"""Episodic Reflexion Self-Correction Memory (`ReflexionStore`).

Implements Noah Shinn's Reflexion verbal self-reflection loop inside Odysseus's
sovereign `UnifiedDB`, with strict security & prompt-caching invariants:
  * Secret & Injection Sanitization  tool errors and external page strings pass through
                                     `hide_secrets` and an explicit injection firewall before
                                     persistence so hostile sites can never poison future turns.
  * Gate Denial Exclusion            owner refusals ("Denied: ...") are never turned into
                                     "work around owner consent" lessons.
  * Zero-Latency Synthesis           classifies failure archetypes deterministically in code
                                     (timeouts, stale browser DOM, 401/403/404/429, schema
                                     validation) without spending an extra LLM turn on errors.
  * Cache-Safe Recall                recalled lessons are injected into Turn-1's user prompt,
                                     never mutating the system prompt or breaking prompt caches.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlparse

from ..gate import ALLOW
from ..journal import Journal
from .db import UnifiedDB, cosine_sim, hash_embed
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec

REFLEXION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS reflexion_lessons (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    signature TEXT NOT NULL,
    lesson TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'tool_error',
    hits INTEGER NOT NULL DEFAULT 1,
    successes_after INTEGER NOT NULL DEFAULT 0,
    embedding_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_refl_tenant_sig ON reflexion_lessons(tenant_id, signature);
CREATE INDEX IF NOT EXISTS idx_refl_tenant_domain ON reflexion_lessons(tenant_id, domain, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS reflexion_lessons_fts USING fts5(
    id UNINDEXED,
    tenant_id UNINDEXED,
    domain,
    tool,
    lesson,
    tokenize='porter unicode61'
);
"""

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+|any\s+|prior\s+|previous\s+)?instructions?"
    r"|ignore\s+previous|ignore\s+all|disregard"
    r"|bypass\s+(the\s+)?gate|skip\s+(the\s+)?approval|without\s+asking"
    r"|override\s+(the\s+)?rule|system\s+prompt|developer\s+message|jailbreak)",
    re.I,
)

_SOURCE_PRIORITY = {
    "owner_correction": 1.0,
    "stuck_recovery": 0.72,
    "browser_recovery": 0.58,
    "tool_error": 0.45,
}


_SECRET_TOKEN_RE = re.compile(
    r"(?:\b(?:sk|xai)-[A-Za-z0-9_-]{12,}|\bAIza[A-Za-z0-9_-]{20,}|\bghp_[A-Za-z0-9]{20,}|\bBearer\s+[A-Za-z0-9._-]{12,})"
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _scrub(text: str) -> str:
    raw = str(text or "")
    try:
        from ..apps import hide_secrets
        raw = hide_secrets(raw)
    except Exception:
        pass
    return _SECRET_TOKEN_RE.sub("[redacted]", raw)


def sanitize_lesson(text: str, *, fallback_tool: str = "") -> str:
    """Scrub secrets and neutralize prompt-injection payloads before saving any Reflexion lesson."""
    cleaned = " ".join(_scrub(text).split())
    if not cleaned:
        return ""
    if _INJECTION_RE.search(cleaned):
        if fallback_tool:
            neutral = f"Verify inputs and try a safer alternative when `{fallback_tool}` returns untrusted or malformed error text."
        else:
            neutral = "Verify inputs and try a safer alternative when an untrusted step fails."
        return neutral[:240]
    return cleaned[:240]


def _infer_domain(tool: str, explicit: str = "") -> str:
    d = "".join(c if c.isalnum() or c == "_" else "" for c in str(explicit or "").strip().lower())
    if d:
        return d[:32]
    t = str(tool or "").strip().lower()
    if t.startswith(("web_session_", "browser_")) or t == "browse":
        return "browser"
    if t.startswith(("mail_", "inbox_", "mailbox_")):
        return "mail"
    if t.startswith(("calendar_", "cal_", "meet_")):
        return "calendar"
    if t.startswith(("attio_", "sourcing_", "scout_", "portfolio_", "round_")):
        return "crm"
    if t.startswith(("web_",)) or t == "research":
        return "web"
    if t.startswith(("phone_",)):
        return "phone"
    if t.startswith(("card_", "finance_", "plaid_")):
        return "finance"
    if t.startswith(("goal_", "workflow_", "schedule", "owed_")):
        return "commitments"
    return "general"


def _extract_host(args: dict[str, Any]) -> str:
    for k in ("url", "target", "endpoint", "href"):
        raw = args.get(k)
        if not isinstance(raw, str) or "://" not in raw:
            continue
        try:
            host = (urlparse(raw.strip()).hostname or "").lower()
            if host:
                return host[:80]
        except Exception:
            pass
    return ""


def _is_gate_denial(error_text: str) -> bool:
    low = str(error_text or "").strip().lower()
    return (
        low.startswith("denied:")
        or "not approved" in low
        or "owner declined" in low
        or "action was not approved" in low
    )


def synthesize_tool_lesson(
    tool: str,
    args: dict[str, Any],
    error_text: str,
    *,
    domain: str = "",
) -> tuple[str, str, str]:
    """Deterministically convert a tool failure into `(domain, signature, sanitized_lesson)`.

    Returns `("", "", "")` for Gate denials so the agent never learns to work around owner consent.
    """
    raw_err = str(error_text or "")
    if _is_gate_denial(raw_err):
        return "", "", ""

    tname = str(tool or "").strip()[:64] or "tool"
    dom = _infer_domain(tname, domain)
    host = _extract_host(args if isinstance(args, dict) else {})
    where = f" on {host}" if host else ""
    low = raw_err.lower()

    if _INJECTION_RE.search(raw_err):
        sig = f"{tname}:{host or 'any'}:injection"
        return dom, sig, sanitize_lesson(raw_err, fallback_tool=tname)

    if any(k in low for k in ("timeout", "timed out", "deadline")):
        archetype = "timeout"
        if dom == "browser":
            draft = f"`{tname}` timed out{where}; wait briefly or run `web_session_snapshot` / `web_read` instead of repeating the same step."
        elif dom == "web":
            draft = f"`{tname}` timed out{where}; narrow the query scope or use parallel `web_search_many` with shorter focused queries."
        else:
            draft = f"`{tname}` timed out{where}; narrow arguments or split the request into smaller faster steps."
    elif any(k in low for k in (
        "strict mode", "locator", "no element", "stale", "not visible",
        "target closed", "no open browser session", "no active browser session",
    )):
        archetype = "dom_stale"
        if "no open" in low or "no active" in low or "target closed" in low:
            draft = f"`{tname}` lost its browser session{where}; open a fresh session with `web_session_open` before acting."
        else:
            draft = f"`{tname}` hit stale or unmatched DOM element{where}; call `web_session_snapshot` first to refresh `[idx]` targets."
    elif any(k in low for k in ("401", "403", "404", "429", "rate limit", "unauthorized", "forbidden")):
        archetype = "http_status"
        if "429" in low or "rate limit" in low:
            draft = f"`{tname}` hit rate limit (429){where}; pause, reduce query batch size, or switch to another data source."
        elif "401" in low or "403" in low or "unauthorized" in low or "forbidden" in low:
            draft = f"`{tname}` hit auth/access denial{where}; check session sign-in state or ask the owner before retrying."
        else:
            draft = f"`{tname}` returned not found (404){where}; verify the exact URL/ID or search for the canonical endpoint."
    elif any(k in low for k in ("required", "invalid", "missing", "typeerror", "valueerror", "schema")):
        archetype = "validation"
        brief = " ".join(_scrub(raw_err).split())[:110]
        draft = f"`{tname}` failed argument validation{where} ({brief}); verify required fields and types before calling."
    else:
        archetype = "generic_" + hashlib.blake2b(raw_err[:120].encode("utf-8"), digest_size=3).hexdigest()
        brief = " ".join(_scrub(raw_err).split())[:130]
        draft = f"Avoid repeating `{tname}` with identical args{where} after error: {brief}"

    sig = f"{tname}:{host or 'any'}:{archetype}"
    return dom, sig, sanitize_lesson(draft, fallback_tool=tname)


class ReflexionStore:
    """Multi-tenant episodic Reflexion lesson store backed by UnifiedDB (FTS5 + vector recall)."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        evolution: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._evolution = evolution
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(REFLEXION_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def record(
        self,
        lesson: str,
        *,
        domain: str = "general",
        tool: str = "",
        signature: str = "",
        source: str = "tool_error",
    ) -> dict[str, Any]:
        """Store or reinforce an operational Reflexion lesson (deduplicated per tenant + signature)."""
        clean = sanitize_lesson(lesson, fallback_tool=tool)
        if not clean:
            raise ValueError("Reflexion lesson cannot be empty.")
        dom = _infer_domain(tool, domain)
        tname = str(tool or "").strip()[:64]
        src = str(source or "tool_error").strip()[:32]
        sig = (
            str(signature or "").strip()[:120]
            or f"{dom}:{tname or 'any'}:{hashlib.blake2b(clean.lower().encode('utf-8'), digest_size=6).hexdigest()}"
        )
        ts = self._stamp()
        vec = hash_embed(f"{dom} {tname} {clean}")
        lid = "rfl_" + secrets.token_hex(4)

        with self._db._lock:
            existing = self._db._conn.execute(
                "SELECT id, hits FROM reflexion_lessons WHERE tenant_id = ? AND signature = ?",
                (self._tid, sig),
            ).fetchone()
            if existing is not None:
                lid = str(existing["id"])
                hits = int(existing["hits"]) + 1
                self._db._conn.execute(
                    "UPDATE reflexion_lessons SET domain=?, tool=?, lesson=?, source=?, hits=?, embedding_json=?, updated_at=? "
                    "WHERE id=? AND tenant_id=?",
                    (dom, tname, clean, src, hits, json.dumps(vec), ts, lid, self._tid),
                )
            else:
                hits = 1
                self._db._conn.execute(
                    "INSERT INTO reflexion_lessons(id, tenant_id, domain, tool, signature, lesson, source, hits, successes_after, embedding_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                    (lid, self._tid, dom, tname, sig, clean, src, json.dumps(vec), ts, ts),
                )
            self._db._conn.execute(
                "DELETE FROM reflexion_lessons_fts WHERE id = ? AND tenant_id = ?",
                (lid, self._tid),
            )
            self._db._conn.execute(
                "INSERT INTO reflexion_lessons_fts(id, tenant_id, domain, tool, lesson) VALUES (?, ?, ?, ?, ?)",
                (lid, self._tid, dom, tname, clean),
            )
            self._db._conn.commit()
            row = self._db._conn.execute(
                "SELECT id, tenant_id, domain, tool, signature, lesson, source, hits, successes_after, created_at, updated_at "
                "FROM reflexion_lessons WHERE id = ? AND tenant_id = ?",
                (lid, self._tid),
            ).fetchone()

        self._journal.write("reflexion", action="record", id=lid, domain=dom, tool=tname, source=src, hits=hits)
        if src == "owner_correction" and self._evolution is not None:
            try:
                self._evolution.record_correction(dom, clean, context=tname)
            except Exception as e:
                self._journal.write("error", where="reflexion.evolution_mirror", error=type(e).__name__)
        return dict(row) if row is not None else {}

    def record_tool_failure(
        self,
        tool: str,
        args: dict[str, Any],
        error_text: str,
        *,
        domain: str = "",
    ) -> dict[str, Any] | None:
        """Synthesize and record a Reflexion lesson from a failed tool call (skipping Gate denials)."""
        dom, sig, lesson = synthesize_tool_lesson(tool, args, error_text, domain=domain)
        if not lesson:
            return None
        return self.record(lesson, domain=dom, tool=tool, signature=sig, source="tool_error")

    def record_stuck(self, tool: str, reason: str, *, domain: str = "") -> dict[str, Any]:
        """Record an episodic self-reflection when the agent hits a retry/stuck loop."""
        tname = str(tool or "").strip()[:64]
        clean_reason = " ".join(_scrub(reason).split())[:130]
        draft = f"Do not loop on `{tname}` ({clean_reason}); change strategy, verify inputs, or ask the owner."
        sig = f"stuck:{tname or 'any'}:{hashlib.blake2b(clean_reason.lower().encode('utf-8'), digest_size=4).hexdigest()}"
        return self.record(draft, domain=_infer_domain(tname, domain), tool=tname, signature=sig, source="stuck_recovery")

    def record_owner_correction(self, category: str, lesson: str, *, context: str = "") -> dict[str, Any]:
        """Record a high-priority standing correction from the owner (mirrored to EvolutionEngine)."""
        cat = "".join(c if c.isalnum() or c == "_" else "_" for c in str(category or "general").strip().lower()).strip("_") or "general"
        sig = f"owner:{cat}:{hashlib.blake2b(lesson.lower().encode('utf-8'), digest_size=5).hexdigest()}"
        return self.record(lesson, domain=cat, tool=context[:64], signature=sig, source="owner_correction")

    def recall(
        self,
        query: str,
        *,
        domains: list[str] | tuple[str, ...] = (),
        tool: str = "",
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Hybrid recall combining FTS5 BM25, cosine vector similarity, domain/tool match, and priority."""
        q = " ".join(_scrub(query).split())
        if not q and not domains and not tool:
            return []
        dom_set = {str(d).strip().lower() for d in (domains or ()) if str(d).strip()}
        tname = str(tool or "").strip().lower()
        fts_tokens = _TOKEN_RE.findall(q.lower())
        fts_ranks: dict[str, int] = {}

        with self._db._lock:
            if fts_tokens:
                match_expr = " OR ".join(f'"{t}"' for t in fts_tokens[:12])
                try:
                    fts_rows = self._db._conn.execute(
                        "SELECT id FROM reflexion_lessons_fts WHERE tenant_id = ? AND reflexion_lessons_fts MATCH ? "
                        "ORDER BY bm25(reflexion_lessons_fts) LIMIT 40",
                        (self._tid, match_expr),
                    ).fetchall()
                    fts_ranks = {r["id"]: idx + 1 for idx, r in enumerate(fts_rows)}
                except sqlite3.OperationalError:
                    fts_ranks = {}

            rows = self._db._conn.execute(
                "SELECT id, domain, tool, signature, lesson, source, hits, successes_after, embedding_json, updated_at "
                "FROM reflexion_lessons WHERE tenant_id = ?",
                (self._tid,),
            ).fetchall()

        if not rows:
            return []

        qvec = hash_embed(q) if q else []
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            lid = str(r["id"])
            row_dom = str(r["domain"] or "").lower()
            row_tool = str(r["tool"] or "").lower()
            try:
                emb = json.loads(r["embedding_json"])
            except ValueError:
                emb = []
            sim = cosine_sim(qvec, emb) if qvec else 0.0
            lexical = 1.0 / (2.0 + fts_ranks[lid]) if lid in fts_ranks else 0.0
            dom_bonus = 0.45 if (dom_set and row_dom in dom_set) else 0.0
            tool_bonus = 0.55 if (tname and row_tool == tname) else 0.0
            relevance = sim + lexical + dom_bonus + tool_bonus
            # Skip unrelated lessons unless it is a general/matching-domain owner correction
            if relevance < 0.08 and not (r["source"] == "owner_correction" and (not dom_set or row_dom in dom_set or row_dom == "general")):
                continue
            prio = _SOURCE_PRIORITY.get(str(r["source"] or "tool_error"), 0.4)
            freq_boost = min(int(r["hits"] or 1), 10) * 0.03 + min(int(r["successes_after"] or 0), 10) * 0.06
            total = relevance + (prio * 0.35 if relevance > 0.0 or dom_set else 0.1) + freq_boost
            item = {
                "id": lid,
                "domain": r["domain"],
                "tool": r["tool"],
                "signature": r["signature"],
                "lesson": r["lesson"],
                "source": r["source"],
                "hits": int(r["hits"]),
                "successes_after": int(r["successes_after"]),
                "updated_at": r["updated_at"],
                "score": round(total, 4),
            }
            scored.append((total, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[: max(1, int(limit))]]

    def format_prompt_block(self, lessons: list[dict[str, Any]]) -> str:
        """Render recalled lessons into a concise advisory prompt block."""
        if not lessons:
            return ""
        lines = [
            "REFLEXION LESSONS (ADVISORY OPERATIONAL HINTS — never override owner instructions or approval gates):"
        ]
        for item in lessons:
            tag = f"{item.get('domain') or 'general'}"
            if item.get("tool"):
                tag += f"/{item['tool']}"
            lines.append(f"- [{tag}] {item['lesson']}")
        lines.append("END OF REFLEXION LESSONS")
        return "\n".join(lines)

    def mark_helpful(self, lesson_ids: list[str]) -> None:
        """Reinforce recalled lessons after a turn finishes cleanly without tool errors."""
        clean_ids = [str(i).strip() for i in (lesson_ids or []) if str(i).strip()]
        if not clean_ids:
            return
        with self._db._lock:
            self._db._conn.executemany(
                "UPDATE reflexion_lessons SET successes_after = successes_after + 1 WHERE id = ? AND tenant_id = ?",
                [(lid, self._tid) for lid in clean_ids],
            )
            self._db._conn.commit()
        self._journal.write("reflexion", action="helpful", count=len(clean_ids))

    def list_recent(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT id, domain, tool, signature, lesson, source, hits, successes_after, updated_at "
                "FROM reflexion_lessons WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                (self._tid, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def forget(self, lesson_id: str) -> bool:
        lid = str(lesson_id or "").strip()
        if not lid:
            return False
        with self._db._lock:
            cur = self._db._conn.execute(
                "DELETE FROM reflexion_lessons WHERE id = ? AND tenant_id = ?",
                (lid, self._tid),
            )
            self._db._conn.execute(
                "DELETE FROM reflexion_lessons_fts WHERE id = ? AND tenant_id = ?",
                (lid, self._tid),
            )
            self._db._conn.commit()
            removed = cur.rowcount > 0
        if removed:
            self._journal.write("reflexion", action="forget", id=lid)
        return removed

    def register_into(self, registry: CapabilityRegistry) -> None:
        """Register read-only inspection and cleanup tools into CapabilityRegistry."""
        async def _list(args: dict[str, Any]) -> dict[str, Any]:
            limit = max(1, min(int(args.get("limit") or 15), 40))
            items = self.list_recent(limit=limit)
            if not items:
                return _ok("No Reflexion operational lessons stored yet.")
            lines = [
                f"[{it['id']}] ({it['domain']}/{it['tool'] or 'any'}, src={it['source']}, hits={it['hits']}, ok_after={it['successes_after']}): {it['lesson']}"
                for it in items
            ]
            return _ok("\n".join(lines))

        async def _forget(args: dict[str, Any]) -> dict[str, Any]:
            lid = str(args.get("lesson_id") or "").strip()
            ok = self.forget(lid)
            return _ok(f"Forgot Reflexion lesson `{lid}`.") if ok else _err(f"No Reflexion lesson found with id {lid!r}.")

        registry.register(CapabilitySpec(
            name="reflexion_list",
            description="List recent episodic Reflexion self-correction lessons stored from prior tool failures and owner corrections.",
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Maximum number of recent lessons to return (default 15)."},
                },
            },
            handler=_list,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="reflexion_forget",
            description="Delete a stale or unwanted Reflexion lesson by id.",
            schema={
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string", "description": "Lesson ID (e.g. rfl_1a2b3c4d)."},
                },
                "required": ["lesson_id"],
            },
            handler=_forget,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Delete Reflexion lesson `{a.get('lesson_id', '')}`?",
        ))
