"""Speculative Parallel Pre-Turn Context Prefetcher.

Runs a fast, timeout-bounded parallel fan-out before step 1 of an interactive turn
so the model starts Turn 1 with the cached LiveUserBrief, relevant active memories,
open commitments, and mentioned PeopleGraph contacts — turning 2-3 lookup round-trips
into 1 fast direct response while never adding > timeout_ms to TTFT.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .db import UnifiedDB

_NAME_RE = re.compile(r"\b([A-Z][a-z]{2,24}(?:\s+[A-Z][a-z]{2,24})?)\b")
_STOP_CAPITALS = frozenset({
    "Hey", "Hi", "Hello", "Please", "Could", "Would", "Should", "What", "When",
    "Where", "Which", "Who", "Why", "How", "Check", "Send", "Draft", "Read",
    "Search", "Find", "Schedule", "Remind", "Make", "Create", "Update", "Show",
    "Tell", "Tomorrow", "Today", "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday", "January", "February", "March", "April",
    "June", "July", "August", "September", "October", "November", "December",
    "Telegram", "WhatsApp", "Gmail", "Calendar", "Odysseus",
})


@dataclass
class PrefetchResult:
    block: str = ""
    elapsed_ms: float = 0.0
    memory_hits: int = 0
    people_hits: int = 0
    goal_hits: int = 0
    brief_loaded: bool = False
    timed_out: bool = False
    sources: list[str] = field(default_factory=list)


class SpeculativePrefetcher:
    """Async parallel pre-turn context prefetcher bounded by strict latency budget."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        *,
        people_graph: Any = None,
        goals: Any = None,
        founder_graph: Any = None,
        life_graph: Any = None,
        max_chars: int = 1200,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._people = people_graph
        self._goals = goals
        self._founder_graph = founder_graph
        self._life_graph = life_graph
        self._max_chars = max(300, int(max_chars))

    @staticmethod
    def _extract_names(prompt: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for m in _NAME_RE.finditer(prompt or ""):
            cand = m.group(1).strip()
            if cand in _STOP_CAPITALS or cand.split()[0] in _STOP_CAPITALS:
                continue
            low = cand.lower()
            if low not in seen:
                seen.add(low)
                out.append(cand)
            if len(out) >= 3:
                break
        return out

    async def prefetch(
        self,
        prompt: str,
        *,
        domains: tuple[str, ...] | list[str] = (),
        timeout_ms: float = 65.0,
    ) -> PrefetchResult:
        t0 = time.monotonic()
        clean = " ".join(str(prompt or "").split())
        if not clean:
            return PrefetchResult()

        names = self._extract_names(clean)

        async def _load_brief() -> str:
            val = await asyncio.to_thread(self._db.kv_get, self._tid, "memory", "live_user_brief", "")
            return str(val or "").strip()

        async def _load_memories() -> list[dict[str, Any]]:
            return await asyncio.to_thread(
                self._db.search_memory_filtered,
                self._tid,
                clean,
                status="active",
                limit=4,
            )

        async def _load_people() -> list[str]:
            if self._people is None or not hasattr(self._people, "query") or not names:
                return []
            notes: list[str] = []
            for nm in names:
                try:
                    hits = await asyncio.to_thread(self._people.query, nm, 2)
                except TypeError:
                    hits = await asyncio.to_thread(self._people.query, nm)
                for h in hits or ():
                    txt = str(h.get("note") or h.get("summary") or "").strip()
                    if txt and txt not in notes:
                        notes.append(txt[:140])
            return notes[:4]

        async def _load_goals() -> list[str]:
            if self._goals is None or not hasattr(self._goals, "list"):
                return []
            try:
                rows = await asyncio.to_thread(self._goals.list, False)
            except TypeError:
                rows = self._goals.list(include_closed=False)
            out: list[str] = []
            for g in (rows or ())[:3]:
                title = str(g.get("title") or "").strip()
                st = str(g.get("status") or "").strip()
                if title:
                    out.append(f"- [{g.get('id', '')}] {title} ({st})")
            return out

        async def _load_founders() -> list[str]:
            if self._founder_graph is None or not hasattr(self._founder_graph, "prefetch_matches") or not names:
                return []
            return await asyncio.to_thread(self._founder_graph.prefetch_matches, names, limit=3)

        async def _load_life_contacts() -> list[str]:
            if self._life_graph is None or not hasattr(self._life_graph, "prefetch_matches") or not names:
                return []
            return await asyncio.to_thread(self._life_graph.prefetch_matches, names, limit=3)

        timed_out = False
        brief = ""
        mem_rows: list[dict[str, Any]] = []
        people_notes: list[str] = []
        goal_lines: list[str] = []
        founder_notes: list[str] = []
        life_notes: list[str] = []

        tasks = [
            asyncio.create_task(_load_brief()),
            asyncio.create_task(_load_memories()),
            asyncio.create_task(_load_people()),
            asyncio.create_task(_load_goals()),
            asyncio.create_task(_load_founders()),
            asyncio.create_task(_load_life_contacts()),
        ]
        try:
            brief, mem_rows, people_notes, goal_lines, founder_notes, life_notes = await asyncio.wait_for(
                asyncio.gather(*tasks),
                timeout=max(0.01, float(timeout_ms) / 1000.0),
            )
        except asyncio.TimeoutError:
            timed_out = True
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        sections: list[str] = []
        sources: list[str] = []
        if brief:
            sections.append("LIVE BRIEF:\n" + brief[:520])
            sources.append("brief")
        if founder_notes:
            sections.append("FOUNDERS MENTIONED:\n" + "\n".join(f"- {fn}" for fn in founder_notes))
            sources.append("founders")
        if life_notes:
            sections.append("CONTACTS MENTIONED:\n" + "\n".join(f"- {ln}" for ln in life_notes))
            sources.append("contacts")
        if mem_rows:
            lines = [f"- ({m.get('kind', 'fact')}) {str(m.get('text', ''))[:160]}" for m in mem_rows]
            sections.append("RELEVANT MEMORIES:\n" + "\n".join(lines))
            sources.append("memories")
        if people_notes:
            sections.append("PEOPLE MENTIONED:\n" + "\n".join(f"- {p}" for p in people_notes))
            sources.append("people")
        if goal_lines and ("commitments" in domains or "mail" in domains or "calendar" in domains or len(clean) > 40):
            sections.append("OPEN GOALS:\n" + "\n".join(goal_lines))
            sources.append("goals")

        block = ""
        if sections:
            block = "[PREFETCHED CONTEXT]\n" + "\n\n".join(sections)
            block = block[: self._max_chars]

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return PrefetchResult(
            block=block,
            elapsed_ms=elapsed_ms,
            memory_hits=len(mem_rows),
            people_hits=len(people_notes) + len(life_notes),
            goal_hits=len(goal_lines),
            brief_loaded=bool(brief),
            timed_out=timed_out,
            sources=sources,
        )
