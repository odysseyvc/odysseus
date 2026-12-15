"""Hybrid Fast-Factual Web Search (Serper Google SERP / Brave Search) with transparent Exa fallback."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from .http_pool import get_shared_http_client

SERPER_URL = "https://google.serper.dev/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"

_SEMANTIC_MARKERS = re.compile(
    r"\b(find similar|startups?\s+like|companies\s+like|list\s+of|compare|comparison|deep\s+dive|"
    r"research|papers?|competitors?|investors?\s+in|founders?\s+who|ecosystem|landscape|"
    r"comprehensive|analyze|analysis|case\s+study)\b",
    re.I,
)


def is_fast_factual_query(query: str, objective: str = "") -> bool:
    """Return True when a search looks like a short factual / live-status lookup suited for SERP."""
    q = " ".join(str(query or "").split())
    obj = " ".join(str(objective or "").split())
    if not q:
        return False
    words = q.split()
    if len(words) > 12 or len(obj.split()) > 20:
        return False
    combined = f"{q} {obj}".strip()
    if _SEMANTIC_MARKERS.search(combined):
        return False
    return True


def _format_serper(data: dict[str, Any], num: int) -> str | None:
    if not isinstance(data, dict):
        return None
    parts: list[str] = []
    ab = data.get("answerBox")
    if isinstance(ab, dict):
        ans = ab.get("answer") or ab.get("snippet") or ab.get("title")
        if ans:
            parts.append(f"Answer: {str(ans).strip()}")
    kg = data.get("knowledgeGraph")
    if isinstance(kg, dict) and kg.get("title"):
        desc = kg.get("description") or kg.get("type") or ""
        line = f"{kg['title']}" + (f" — {desc}" if desc else "")
        parts.append(line.strip())
    organic = data.get("organic") if isinstance(data.get("organic"), list) else []
    for i, item in enumerate(organic[:max(1, num)], start=1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        link = str(item.get("link") or "").strip()
        snippet = str(item.get("snippet") or "").strip()
        head = f"{i}. {title} — {link}".strip(" —")
        parts.append(f"{head}\n{snippet}" if snippet else head)
    text = "\n\n".join(p for p in parts if p).strip()
    return text or None


def _format_brave(data: dict[str, Any], num: int) -> str | None:
    if not isinstance(data, dict):
        return None
    web = data.get("web") if isinstance(data.get("web"), dict) else {}
    results = web.get("results") if isinstance(web.get("results"), list) else []
    parts: list[str] = []
    for i, item in enumerate(results[:max(1, num)], start=1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        desc = str(item.get("description") or "").strip()
        head = f"{i}. {title} — {url}".strip(" —")
        parts.append(f"{head}\n{desc}" if desc else head)
    text = "\n\n".join(p for p in parts if p).strip()
    return text or None


class HybridFastSearch:
    """Fast SERP client (Serper first, then Brave) returning formatted snippets or None on miss/error."""

    def __init__(
        self,
        *,
        serper_api_key: str = "",
        brave_api_key: str = "",
        http_client: Any = None,
        timeout_s: float = 6.0,
    ):
        self._serper_key = (serper_api_key or "").strip()
        self._brave_key = (brave_api_key or "").strip()
        self._client = http_client
        self._timeout_s = max(0.5, float(timeout_s))

    @property
    def enabled(self) -> bool:
        return bool(self._serper_key or self._brave_key)

    def _http(self) -> Any:
        if self._client is None:
            self._client = get_shared_http_client()
        return self._client

    async def search(self, query: str, *, num: int = 5) -> str | None:
        q = " ".join(str(query or "").split())
        if not q or not self.enabled:
            return None
        client = self._http()
        if self._serper_key:
            try:
                r = await asyncio.wait_for(
                    client.post(
                        SERPER_URL,
                        headers={"X-API-KEY": self._serper_key, "Content-Type": "application/json"},
                        json={"q": q, "num": max(1, min(int(num), 10))},
                    ),
                    self._timeout_s,
                )
                if getattr(r, "status_code", 500) < 400:
                    formatted = _format_serper(r.json(), num)
                    if formatted:
                        return formatted
            except Exception:
                pass
        if self._brave_key:
            try:
                r = await asyncio.wait_for(
                    client.get(
                        BRAVE_URL,
                        headers={"X-Subscription-Token": self._brave_key, "Accept": "application/json"},
                        params={"q": q, "count": max(1, min(int(num), 10))},
                    ),
                    self._timeout_s,
                )
                if getattr(r, "status_code", 500) < 400:
                    formatted = _format_brave(r.json(), num)
                    if formatted:
                        return formatted
            except Exception:
                pass
        return None
