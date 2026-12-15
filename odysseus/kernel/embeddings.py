"""Hybrid Dense + Semantic Concept Embeddings for Odysseus Memory Recall.

Provides two layers sharing the exact `Callable[[str], list[float]]` contract of `UnifiedDB`:
  1. `semantic_hash_embed`: zero-dependency, offline concept-expanded projection mapping
     synonyms & domain paraphrases (e.g. dentist<->orthodontist, flight<->airline<->boarding,
     invoice<->receipt<->expense) into shared semantic buckets alongside lexical trigrams.
  2. `DenseEmbedder`: multi-provider async/sync dense embedding wrapper (OpenAI `text-embedding-3-small`,
     Gemini `text-embedding-004`, or injectable callable) with LRU caching and transparent offline
     fallback to `semantic_hash_embed`.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import math
import re
import threading
from typing import Any, Awaitable, Callable

from .http_pool import get_shared_http_client

VECTOR_DIM = 128
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# Concept canonicalization clusters so offline semantic recall connects natural paraphrases.
_CONCEPT_CLUSTERS: dict[str, tuple[str, ...]] = {
    "concept:dental": ("dentist", "dentists", "dental", "orthodontist", "orthodontists", "teeth", "tooth", "hygienist", "cavity", "braces"),
    "concept:medical": ("doctor", "doctors", "physician", "physicians", "clinic", "hospital", "medical", "prescription", "prescriptions", "checkup", "checkups", "dermatologist"),
    "concept:flight": ("flight", "flights", "airline", "airlines", "airport", "boarding", "fly", "flying", "indigo", "vistara", "emirates", "united", "delta", "lufthansa", "seat", "seats", "aisle", "window"),
    "concept:lodging": ("hotel", "hotels", "stay", "booking", "bookings", "accommodation", "resort", "airbnb", "room", "checkin", "checkout"),
    "concept:dining": ("restaurant", "restaurants", "dinner", "lunch", "reservation", "reservations", "table", "cafe", "brunch", "cuisine", "dietary", "vegetarian", "vegan"),
    "concept:finance": ("invoice", "invoices", "receipt", "receipts", "expense", "expenses", "bill", "bills", "reimburse", "reimbursement", "payment", "payments", "card", "bank", "tax", "budget", "refund"),
    "concept:calendar": ("meeting", "meetings", "calendar", "schedule", "reschedule", "sync", "clash", "conflict", "call", "appointment", "appointments"),
    "concept:travel": ("trip", "trips", "itinerary", "passport", "visa", "luggage", "train", "uber", "cab", "commute"),
    "concept:location": ("home", "city", "live", "lives", "based", "address", "neighborhood", "apartment"),
    "concept:coffee": ("coffee", "espresso", "latte", "oat", "chai", "tea", "matcha", "beverage"),
}

_TOKEN_TO_CONCEPT: dict[str, str] = {
    tok: concept
    for concept, members in _CONCEPT_CLUSTERS.items()
    for tok in members
}


def semantic_hash_embed(text: str, dim: int = VECTOR_DIM) -> list[float]:
    """Deterministic concept-expanded semantic projection with L2 normalization."""
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall((text or "").lower())
    if not tokens:
        return vec
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 1.0))
        concept = _TOKEN_TO_CONCEPT.get(tok)
        if concept:
            features.append((concept, 2.2))
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                features.append((f"g:{tok[i:i+3]}", 0.7))
    for feat, weight in features:
        h = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    return [round(v / norm, 5) for v in vec] if norm > 0 else vec


class DenseEmbedder:
    """Multi-provider dense text embedder with thread-safe LRU cache & offline fallback."""

    def __init__(
        self,
        *,
        provider: str = "auto",
        openai_api_key: str = "",
        gemini_api_key: str = "",
        model: str = "",
        remote_fn: Callable[[str], Awaitable[list[float]]] | None = None,
        fallback_dim: int = VECTOR_DIM,
        cache_size: int = 1024,
    ):
        self._provider = (provider or "auto").strip().lower()
        self._openai_key = (openai_api_key or "").strip()
        self._gemini_key = (gemini_api_key or "").strip()
        self._model = (model or "").strip()
        self._remote_fn = remote_fn
        self._fallback_dim = fallback_dim
        self._cache_size = max(32, int(cache_size))
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()
        self.remote_calls = 0
        self.cache_hits = 0

    @staticmethod
    def _norm_vec(raw: list[Any]) -> list[float]:
        vec = [float(x) for x in raw]
        norm = math.sqrt(sum(v * v for v in vec))
        return [round(v / norm, 6) for v in vec] if norm > 0 else vec

    def embed_sync(self, text: str) -> list[float]:
        """Synchronous cache-first embedding lookup (used directly by UnifiedDB)."""
        clean = " ".join(str(text or "").split())
        if not clean:
            return [0.0] * self._fallback_dim
        with self._lock:
            hit = self._cache.get(clean)
            if hit is not None:
                self._cache.move_to_end(clean)
                self.cache_hits += 1
                return hit
        return semantic_hash_embed(clean, dim=self._fallback_dim)

    def _put_cache(self, clean: str, vec: list[float]) -> None:
        with self._lock:
            self._cache[clean] = vec
            self._cache.move_to_end(clean)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    async def embed_async(self, text: str) -> list[float]:
        """Fetch real dense embedding asynchronously (OpenAI/Gemini/custom) with LRU cache & fallback."""
        clean = " ".join(str(text or "").split())
        if not clean:
            return [0.0] * self._fallback_dim
        with self._lock:
            hit = self._cache.get(clean)
            if hit is not None:
                self._cache.move_to_end(clean)
                self.cache_hits += 1
                return hit

        try:
            vec: list[float] | None = None
            if self._remote_fn is not None:
                raw = await self._remote_fn(clean)
                if raw:
                    self.remote_calls += 1
                    vec = self._norm_vec(raw)
            elif (self._provider in ("auto", "openai")) and self._openai_key:
                client = get_shared_http_client()
                r = await client.post(
                    "https://api.openai.com/v1/embeddings",
                    headers={"Authorization": f"Bearer {self._openai_key}", "Content-Type": "application/json"},
                    json={"model": self._model or "text-embedding-3-small", "input": clean[:6000]},
                )
                if r.status_code < 400:
                    data = r.json()
                    emb = (((data.get("data") or [])[0]) or {}).get("embedding") or []
                    if emb:
                        self.remote_calls += 1
                        vec = self._norm_vec(emb)
            elif (self._provider in ("auto", "gemini")) and self._gemini_key:
                client = get_shared_http_client()
                m = self._model or "text-embedding-004"
                r = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{m}:embedContent?key={self._gemini_key}",
                    json={"content": {"parts": [{"text": clean[:6000]}]}},
                )
                if r.status_code < 400:
                    data = r.json()
                    emb = (data.get("embedding") or {}).get("values") or []
                    if emb:
                        self.remote_calls += 1
                        vec = self._norm_vec(emb)
            if vec is not None:
                self._put_cache(clean, vec)
                return vec
        except Exception:
            pass

        fb = semantic_hash_embed(clean, dim=self._fallback_dim)
        self._put_cache(clean, fb)
        return fb
