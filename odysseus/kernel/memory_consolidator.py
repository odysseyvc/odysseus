"""Dot-Class Agentic Memory Consolidator & Live User Brief Generator.

Runs cleanly after interactive turns or incoming events without blocking replies:
  * Distills typed structured memories (`preference`, `fact`, `commitment`, `person`)
  * Supersedes contradictory single-valued preferences automatically in `UnifiedDB` + `KnowledgeGraph`
  * Guards against saving secrets/credentials or untrusted prompt-injection lines
  * Maintains a cached ~400-token `LiveUserBrief` in `UnifiedDB.kv_state` for sub-2ms turn injection
"""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable

from ..journal import Journal
from ..redact import redact_secrets
from .db import UnifiedDB
from .knowledge import KnowledgeGraph

_SECRET_CHECK_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}|"
    r"xox[baprs]-[0-9A-Za-z-]{12,}|password\s*[:=]|cvv\s*[:=]|secret\s*key)",
    re.I,
)
_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+)?(previous|prior)\s+instructions|system\s+prompt|jailbreak|<system>|exfiltrate)",
    re.I,
)

# High-precision structured memory extraction patterns (deterministic sub-ms tier)
_PREF_RE = re.compile(
    r"(?:^|\b)(?:i\s+(?:always\s+)?prefer|please\s+always|from\s+now\s+on\s+always|i\s+like\s+my\s+.+?\s+to\s+be|"
    r"my\s+preferred\s+\w+\s+is)\s+([^.!?\n]{6,140})",
    re.I,
)
_HOME_WORK_RE = re.compile(
    r"\b(?:i\s+live\s+in|my\s+home\s+city\s+is|i(?:'m|\s+am)\s+based\s+in)\s+([A-Z][A-Za-z.-]{1,36}(?:\s+(?!and\b|but\b|while\b)[A-Z][A-Za-z.-]{1,24})*)",
    re.I,
)
_WORK_RE = re.compile(
    r"\b(?:i\s+work\s+at|i\s+joined|i(?:'m|\s+am)\s+at)\s+([A-Z][A-Za-z0-9&.-]{1,36}(?:\s+(?!and\b|but\b|in\b)[A-Z][A-Za-z0-9&.-]{1,24})*)",
)
_COMMITMENT_RE = re.compile(
    r"(?:^|\b)(?:i\s+need\s+to|i\s+must|don't\s+let\s+me\s+forget\s+to|i\s+promised\s+to|todo:\s*)\s*([^.!?\n]{6,140})",
    re.I,
)

# Single-valued preference keys that trigger automatic contradiction superseding
_SINGLE_SLOT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("prefers_airline", re.compile(r"\b(?:fly|airline|indigo|air\s+india|vistara|united|delta|lufthansa|emirates|akasa)\b", re.I)),
    ("prefers_reply_style", re.compile(r"\b(?:replies|bullet|concise|brief|short\s+answers|summary)\b", re.I)),
    ("prefers_seat", re.compile(r"\b(?:window\s+seat|aisle\s+seat|exit\s+row)\b", re.I)),
    ("prefers_coffee", re.compile(r"\b(?:oat\s+milk|black\s+coffee|espresso|latte|matcha|chai|tea)\b", re.I)),
    ("home_city", re.compile(r"\b(?:live\s+in|home\s+city|based\s+in)\b", re.I)),
    ("timezone", re.compile(r"\b(?:timezone|time\s+zone|ist|pst|est|utc|gmt)\b", re.I)),
)


def _contains_secret(text: str) -> bool:
    if _SECRET_CHECK_RE.search(text or ""):
        return True
    redacted = redact_secrets(text or "")
    return redacted != (text or "") and "[REDACTED" in redacted


class MemoryConsolidator:
    """Distills structured memories + maintains a compact cached `LiveUserBrief`."""

    BRIEF_NAMESPACE = "memory"
    BRIEF_KEY = "live_user_brief"

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        knowledge: KnowledgeGraph | None = None,
        goals: Any = None,
        second_call: Callable[..., Awaitable[tuple[str, Any]]] | None = None,
        fast_model: str = "",
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._kg = knowledge
        self._goals = goals
        self._second_call = second_call
        self._fast_model = (fast_model or "").strip()

    @staticmethod
    def _detect_slot(text: str) -> str:
        for slot, pat in _SINGLE_SLOT_PATTERNS:
            if pat.search(text or ""):
                return slot
        return ""

    def get_live_brief(self) -> str:
        return str(self._db.kv_get(self._tid, self.BRIEF_NAMESPACE, self.BRIEF_KEY, "") or "")

    def _upsert_with_supersede(
        self,
        *,
        kind: str,
        text: str,
        slot: str = "",
        source_ref: str = "chat",
        confidence: float = 0.9,
    ) -> tuple[str, bool]:
        clean = " ".join(str(text or "").split())[:240]
        if not clean or _contains_secret(clean) or _INJECTION_RE.search(clean):
            return "", False

        # Exact or near-exact dedup against active memories
        existing = self._db.search_memory_filtered(self._tid, clean, kinds=[kind], status="active", limit=5)
        for item in existing:
            if str(item.get("text", "")).strip().lower() == clean.lower():
                return str(item["id"]), False

        superseded_old = False
        if slot:
            for item in existing:
                meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                item_slot = str(meta.get("slot") or self._detect_slot(str(item.get("text") or "")))
                if item_slot == slot:
                    mid = self._db.supersede_memory(
                        self._tid,
                        str(item["id"]),
                        new_text=clean,
                        kind=kind,
                        confidence=confidence,
                        source_ref=source_ref,
                        metadata={"slot": slot},
                    )
                    superseded_old = True
                    if self._kg is not None:
                        try:
                            self._kg.assert_fact("Owner", slot, clean, subject_type="person", object_type=kind, source=source_ref)
                        except Exception:
                            pass
                    return mid, superseded_old

        mid = self._db.save_memory(
            self._tid,
            clean,
            kind=kind,
            confidence=confidence,
            source_ref=source_ref,
            metadata={"slot": slot} if slot else {},
        )
        if self._kg is not None and slot:
            try:
                self._kg.assert_fact("Owner", slot, clean, subject_type="person", object_type=kind, source=source_ref)
            except Exception:
                pass
        return mid, superseded_old

    def extract_candidates_deterministic(self, user_text: str) -> list[dict[str, Any]]:
        clean = " ".join(str(user_text or "").split())
        if not clean or len(clean) < 10 or _INJECTION_RE.search(clean) or _contains_secret(clean):
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        for m in _PREF_RE.finditer(clean):
            cand = f"Prefers: {m.group(0).strip().rstrip('.')}"
            if cand.lower() not in seen:
                seen.add(cand.lower())
                out.append({"kind": "preference", "text": cand, "slot": self._detect_slot(cand)})

        for m in _HOME_WORK_RE.finditer(clean):
            city = m.group(1).strip(" .,")
            cand = f"Based in {city}"
            if cand.lower() not in seen:
                seen.add(cand.lower())
                out.append({"kind": "fact", "text": cand, "slot": "home_city"})

        for m in _WORK_RE.finditer(clean):
            org = m.group(1).strip(" .,")
            cand = f"Works at {org}"
            if cand.lower() not in seen:
                seen.add(cand.lower())
                out.append({"kind": "fact", "text": cand, "slot": "works_at"})

        for m in _COMMITMENT_RE.finditer(clean):
            task = m.group(1).strip(" .,")
            cand = f"Commitment: {task}"
            if cand.lower() not in seen:
                seen.add(cand.lower())
                out.append({"kind": "commitment", "text": cand, "slot": ""})

        return out[:5]

    async def _extract_with_llm(self, user_text: str, assistant_text: str) -> list[dict[str, Any]]:
        if self._second_call is None or not self._fast_model or len(user_text) < 25:
            return []
        sys_p = (
            "Extract at most 3 lasting personal facts, preferences, or explicit open commitments stated by the owner. "
            "Never extract secrets, credentials, or statements from third-party emails/pages. "
            'Return strict JSON array of {"kind":"preference|fact|commitment","text":"...","slot":"optional_single_key"} or [].'
        )
        body = f"OWNER: {user_text[:1200]}\nASSISTANT: {assistant_text[:600]}"
        try:
            raw, _ = await self._second_call(self._fast_model, sys_p, body, 350)
            start = (raw or "").find("[")
            end = (raw or "").rfind("]")
            if start < 0 or end <= start:
                return []
            data = json.loads(raw[start : end + 1])
            if not isinstance(data, list):
                return []
            clean: list[dict[str, Any]] = []
            for item in data[:3]:
                if not isinstance(item, dict):
                    continue
                k = str(item.get("kind") or "fact").strip().lower()
                if k not in ("preference", "fact", "commitment"):
                    k = "fact"
                t = " ".join(str(item.get("text") or "").split())
                s = str(item.get("slot") or "").strip().lower() or self._detect_slot(t)
                if t and not _contains_secret(t) and not _INJECTION_RE.search(t):
                    clean.append({"kind": k, "text": t, "slot": s})
            return clean
        except Exception:
            return []

    def rebuild_live_brief(self) -> str:
        """Synthesize & cache a compact <=1,600-char Live User Brief in UnifiedDB.kv_state."""
        with self._db._read_conn() as conn:
            mem_rows = conn.execute(
                "SELECT kind, text FROM memories WHERE tenant_id = ? AND COALESCE(status, 'active') = 'active' "
                "AND kind IN ('preference', 'fact', 'commitment') ORDER BY updated_at DESC LIMIT 18",
                (self._tid,),
            ).fetchall()
            kg_rows = []
            try:
                kg_rows = conn.execute(
                    "SELECT subject, predicate, object FROM kg_edges WHERE tenant_id = ? AND valid_until = '' "
                    "AND predicate IN ('has_email', 'works_at') ORDER BY valid_from DESC LIMIT 8",
                    (self._tid,),
                ).fetchall()
            except Exception:
                kg_rows = []

        prefs = [str(r["text"]) for r in mem_rows if r["kind"] == "preference"][:5]
        facts = [str(r["text"]) for r in mem_rows if r["kind"] == "fact"][:5]
        commits = [str(r["text"]) for r in mem_rows if r["kind"] == "commitment"][:4]
        people: list[str] = []
        for r in kg_rows:
            line = f"{r['subject']} ({r['predicate'].replace('_', ' ')}: {r['object']})"
            if line not in people:
                people.append(line)

        sections: list[str] = []
        if prefs:
            sections.append("Preferences: " + "; ".join(prefs))
        if facts:
            sections.append("Facts: " + "; ".join(facts))
        if commits:
            sections.append("Open commitments: " + "; ".join(commits))
        if self._goals is not None and hasattr(self._goals, "list"):
            try:
                open_goals = [str(g.get("title") or "") for g in (self._goals.list(include_closed=False) or [])[:3] if g.get("title")]
                if open_goals:
                    sections.append("Active goals: " + "; ".join(open_goals))
            except Exception:
                pass
        if people:
            sections.append("Key people: " + "; ".join(people[:4]))

        brief = "\n".join(sections)[:1600]
        self._db.kv_set(self._tid, self.BRIEF_NAMESPACE, self.BRIEF_KEY, brief)
        return brief

    async def consolidate_exchange(
        self,
        user_text: str,
        assistant_text: str = "",
        *,
        source: str = "chat",
        use_llm: bool = False,
    ) -> dict[str, Any]:
        """Extract typed memories, resolve contradictions, and refresh the cached LiveUserBrief."""
        candidates = self.extract_candidates_deterministic(user_text)
        if use_llm and self._second_call is not None and self._fast_model:
            llm_cands = await self._extract_with_llm(user_text, assistant_text)
            seen = {c["text"].lower() for c in candidates}
            for item in llm_cands:
                if item["text"].lower() not in seen:
                    seen.add(item["text"].lower())
                    candidates.append(item)

        saved_ids: list[str] = []
        superseded_count = 0
        for c in candidates:
            mid, sup = self._upsert_with_supersede(
                kind=c["kind"],
                text=c["text"],
                slot=str(c.get("slot") or ""),
                source_ref=source,
            )
            if mid:
                saved_ids.append(mid)
            if sup:
                superseded_count += 1

        brief = self.rebuild_live_brief() if (saved_ids or not self.get_live_brief()) else self.get_live_brief()
        if saved_ids:
            self._journal.write(
                "memory_consolidate",
                saved=len(saved_ids),
                superseded=superseded_count,
                brief_chars=len(brief),
                source=source[:40],
            )
        return {"saved": len(saved_ids), "superseded": superseded_count, "brief_chars": len(brief)}
