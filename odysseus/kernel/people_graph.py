"""Automatic People Graph indexing & 1-tap owner preference rule detection."""
from __future__ import annotations

from email.utils import getaddresses
import re
from typing import Any

from .knowledge import KnowledgeGraph

_AUTO_EMAIL_RE = re.compile(r"(no-?reply|notifications?@|mailer-daemon|donotreply|bounce|automated)", re.I)

FREEMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com",
    "hotmail.com", "live.com", "icloud.com", "me.com", "proton.me", "protonmail.com",
})

_RULE_PREFIX_RE = re.compile(
    r"^(always|never|from\s+now\s+on|whenever\s+i|don't\s+ever|do\s+not\s+ever|"
    r"keep\s+(?:replies|answers|messages)|prefer\s+)",
    re.I,
)


def _clean(val: Any, limit: int = 160) -> str:
    return " ".join(str(val or "").split())[:limit]


def _company_from_domain(domain: str) -> str:
    dom = (domain or "").strip().lower()
    if not dom or dom in FREEMAIL_DOMAINS or "." not in dom:
        return ""
    return dom.split(".")[0].replace("-", " ").title()


class PeopleGraphIndexer:
    """Builds a compact, private People Graph inside `KnowledgeGraph` from Gmail/Calendar metadata."""

    def __init__(self, kg: KnowledgeGraph):
        self._kg = kg
        self._seen_pairs: set[tuple[str, str]] = set()
        self._seen_topics: set[tuple[str, str]] = set()

    def _upsert_person(self, name: str, email: str, *, topic: str = "", source: str = "header") -> bool:
        addr = (email or "").strip().lower()
        if not addr or "@" not in addr or _AUTO_EMAIL_RE.search(addr):
            return False
        label = _clean(name, 80) or addr.split("@")[0].replace(".", " ").title()
        pair = (label.lower(), addr)
        added = False
        if pair not in self._seen_pairs:
            # Skip duplicate persistent write if already active on graph
            existing = self._kg.query(addr, limit=4)
            already = any(
                e.get("predicate") == "has_email" and str(e.get("object") or "").lower() == addr
                for e in existing
            )
            if not already:
                self._kg.assert_fact(
                    label,
                    "has_email",
                    addr,
                    subject_type="person",
                    object_type="email",
                    supersede=False,
                    source=source,
                )
                dom = addr.rsplit("@", 1)[-1]
                comp = _company_from_domain(dom)
                if comp:
                    self._kg.assert_fact(
                        label,
                        "works_at",
                        comp,
                        subject_type="person",
                        object_type="company",
                        supersede=True,
                        source=source,
                    )
                added = True
            self._seen_pairs.add(pair)

        clean_topic = _clean(topic, 120)
        if clean_topic and (addr, clean_topic.lower()) not in self._seen_topics:
            self._seen_topics.add((addr, clean_topic.lower()))
            self._kg.assert_fact(
                label,
                "current_topic",
                clean_topic,
                subject_type="person",
                object_type="topic",
                supersede=True,
                source=source,
            )
        return added

    def ingest_mail_headers(self, messages: list[dict[str, Any]]) -> int:
        """Index sender/recipient names, emails, companies, and subjects from email metadata."""
        count = 0
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            subj = _clean(m.get("subject") or "", 120)
            raw_fields = [m.get("from"), m.get("sender"), m.get("to")]
            pairs = getaddresses([str(x) for x in raw_fields if x])
            for name, addr in pairs:
                if self._upsert_person(name, addr, topic=subj, source="mail"):
                    count += 1
        return count

    def ingest_calendar_events(self, events: list[dict[str, Any]]) -> int:
        """Index meeting attendees and organizers from Calendar event objects."""
        count = 0
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            title = _clean(ev.get("summary") or ev.get("title") or "", 120)
            people: list[tuple[str, str]] = []
            org = ev.get("organizer")
            if isinstance(org, dict) and org.get("email") and not org.get("self"):
                people.append((str(org.get("displayName") or ""), str(org.get("email") or "")))
            elif isinstance(org, str) and "@" in org:
                for nm, ad in getaddresses([org]):
                    people.append((nm, ad))
            for att in ev.get("attendees") or []:
                if isinstance(att, dict) and att.get("email") and not att.get("self"):
                    people.append((str(att.get("displayName") or ""), str(att.get("email") or "")))
            for name, addr in people:
                if self._upsert_person(name, addr, topic=title, source="calendar"):
                    count += 1
        return count

    def compact_directory_block(self, limit: int = 20) -> str:
        """Return a short `KNOWN PEOPLE` directory for Turn-1 context without guessing emails."""
        with self._kg._db._lock:
            email_rows = self._kg._db._conn.execute(
                "SELECT subject, object FROM kg_edges WHERE tenant_id = ? AND predicate = 'has_email' AND valid_until = '' "
                "ORDER BY valid_from DESC LIMIT ?",
                (self._kg._tid, int(limit)),
            ).fetchall()
            comp_rows = self._kg._db._conn.execute(
                "SELECT lower(subject) AS sub, object FROM kg_edges WHERE tenant_id = ? AND predicate = 'works_at' AND valid_until = ''",
                (self._kg._tid,),
            ).fetchall()
        if not email_rows:
            return ""
        companies = {str(r["sub"]): str(r["object"]) for r in comp_rows}
        lines = [
            "KNOWN PEOPLE (from your mail & calendar; use these when the owner refers to someone by first name):"
        ]
        seen: set[str] = set()
        for r in email_rows:
            name = str(r["subject"])
            addr = str(r["object"])
            key = addr.lower()
            if key in seen:
                continue
            seen.add(key)
            comp = companies.get(name.lower(), "")
            lines.append(f"- {name} <{addr}>" + (f" ({comp})" if comp else ""))
        lines.append("END OF KNOWN PEOPLE\n")
        return "\n".join(lines)

    def query(self, text: str, limit: int = 5) -> list[dict[str, Any]]:
        """Query known people and topics from the backing KnowledgeGraph."""
        q = str(text or "").strip()
        if not q:
            return []
        hits: list[dict[str, Any]] = []
        for edge in self._kg.query(q, limit=max(1, int(limit))):
            sub = str(edge.get("subject") or "")
            pred = str(edge.get("predicate") or "")
            obj = str(edge.get("object") or "")
            summary = f"{sub} {pred.replace('_', ' ')} {obj}".strip()
            hits.append({**edge, "summary": summary, "note": summary})
        return hits


def detect_owner_rule(text: str) -> str | None:
    """Detect crisp standing instructions/corrections worth proposing for 1-tap memory save."""
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) < 12 or len(clean) > 220:
        return None
    if clean.startswith("/") or clean.endswith("?"):
        return None
    if not _RULE_PREFIX_RE.search(clean):
        return None
    return clean
