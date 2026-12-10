"""Structured LLM error classification, Retry-After / jittered backoff, route cooldowns, and thinking replay guard."""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Callable


class FailoverReason(str, Enum):
    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    BILLING = "billing"
    AUTH = "auth"
    CONTEXT_OVERFLOW = "context_overflow"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    OUTPUT_CAP = "output_cap"
    THINKING_SIGNATURE = "thinking_signature"
    IMAGE_TOO_LARGE = "image_too_large"
    FORMAT_ERROR = "format_error"
    MODEL_NOT_FOUND = "model_not_found"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ClassifiedError:
    reason: FailoverReason
    status_code: int
    message: str
    retryable: bool
    should_compress: bool
    should_fallback: bool
    retry_after_s: float | None = None
    available_output_tokens: int | None = None


_BILLING_RE = re.compile(
    r"(out of extra usage|credit balance|insufficient_quota|billing|payment required|exceeded your current quota)",
    re.I,
)
_OUTPUT_CAP_RE = re.compile(
    r"(max_tokens.*exceed|available output tokens|prompt.*max_tokens\s*>|maximum.*output.*tokens)",
    re.I,
)
_AVAILABLE_OUT_RE = re.compile(r"(\d{2,6})\s*(?:available\s+output\s+tokens|max_tokens)", re.I)
_PAYLOAD_RE = re.compile(r"(request_too_large|payload too large|exceeds maximum.*size|entity too large)", re.I)
_OVERFLOW_RE = re.compile(
    r"(prompt is too long|context_length_exceeded|maximum context length|too many tokens|input is too long)",
    re.I,
)
_THINKING_RE = re.compile(
    r"(invalid.*signature.*thinking|thinking.*signature|each thinking block must contain|redacted_thinking)",
    re.I,
)
_IMAGE_RE = re.compile(r"(image.*too large|image exceeds|5\s*mb maximum|image dimensions exceed)", re.I)
_OVERLOADED_RE = re.compile(r"(overloaded_error|overloaded|server_is_busy|capacity exceeded)", re.I)
_TIMEOUT_RE = re.compile(r"(timeout|timed out|connecterror|connection reset|remoteprotocolerror)", re.I)
_AUTH_RE = re.compile(r"(invalid_api_key|authentication_error|permission_error|unauthorized|forbidden)", re.I)
_NOT_FOUND_RE = re.compile(r"(model_not_found|does not exist|unknown model)", re.I)
_RETRY_AFTER_NUM_RE = re.compile(r"retry\s+after\s+(\d+(?:\.\d+)?)\s*(?:s|sec|seconds)?\b", re.I)
_TRY_AGAIN_HM_RE = re.compile(r"(?:try again|resets)\s+in\s+(?:(\d+)\s*h(?:ours?|r)?\s*)?(?:(\d+)\s*m(?:in(?:utes?)?)?\s*)?(?:(\d+)\s*s(?:ec)?)?", re.I)


def parse_retry_after_seconds(
    headers: dict[str, Any] | None = None,
    message: str = "",
    *,
    cap_s: float = 600.0,
) -> float | None:
    """Parse Retry-After headers (numeric or RFC 7231 HTTP-date) or reset windows in error messages."""
    if headers:
        raw_ra = ""
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                raw_ra = str(v or "").strip()
                break
        if raw_ra:
            try:
                sec = float(raw_ra)
                if sec >= 0:
                    return min(cap_s, sec)
            except ValueError:
                try:
                    dt = parsedate_to_datetime(raw_ra)
                    delta = dt.timestamp() - time.time()
                    if delta >= 0:
                        return min(cap_s, delta)
                except Exception:
                    pass
    msg = str(message or "")
    m_num = _RETRY_AFTER_NUM_RE.search(msg)
    if m_num:
        try:
            return min(cap_s, max(0.0, float(m_num.group(1))))
        except ValueError:
            pass
    m_hm = _TRY_AGAIN_HM_RE.search(msg)
    if m_hm and any(m_hm.groups()):
        h = int(m_hm.group(1) or 0)
        m = int(m_hm.group(2) or 0)
        s = int(m_hm.group(3) or 0)
        total = h * 3600 + m * 60 + s
        if total > 0:
            return min(cap_s, float(total))
    return None


def jittered_backoff(attempt: int, *, base_s: float = 1.5, cap_s: float = 30.0) -> float:
    """Decorrelated full-jitter exponential backoff in seconds (0.0 when base_s <= 0)."""
    if base_s <= 0:
        return 0.0
    ceiling = min(cap_s, base_s * (2 ** max(0, int(attempt))))
    return secrets.SystemRandom().uniform(ceiling * 0.5, ceiling)


def extract_http_status(text: str, default: int = 0) -> int:
    m = re.search(r"\bHTTP\s+(\d{3})\b", str(text or ""))
    if m:
        return int(m.group(1))
    return default


def classify_llm_error(
    status_code: int,
    message: str,
    headers: dict[str, Any] | None = None,
) -> ClassifiedError:
    """Priority-ordered classification of LLM provider failures."""
    msg = str(message or "")
    st = int(status_code or extract_http_status(msg, 0))
    ra = parse_retry_after_seconds(headers, msg)

    if st == 402 or _BILLING_RE.search(msg):
        return ClassifiedError(FailoverReason.BILLING, st, msg, retryable=False, should_compress=False, should_fallback=True, retry_after_s=ra)

    if _OUTPUT_CAP_RE.search(msg):
        avail = None
        m_out = _AVAILABLE_OUT_RE.search(msg)
        if m_out:
            try:
                avail = max(256, int(m_out.group(1)))
            except ValueError:
                avail = None
        return ClassifiedError(FailoverReason.OUTPUT_CAP, st, msg, retryable=True, should_compress=False, should_fallback=False, available_output_tokens=avail)

    if st == 413 or _PAYLOAD_RE.search(msg):
        return ClassifiedError(FailoverReason.PAYLOAD_TOO_LARGE, st, msg, retryable=True, should_compress=True, should_fallback=False)

    if _OVERFLOW_RE.search(msg):
        return ClassifiedError(FailoverReason.CONTEXT_OVERFLOW, st, msg, retryable=True, should_compress=True, should_fallback=False)

    if _THINKING_RE.search(msg):
        return ClassifiedError(FailoverReason.THINKING_SIGNATURE, st, msg, retryable=True, should_compress=False, should_fallback=False)

    if _IMAGE_RE.search(msg):
        return ClassifiedError(FailoverReason.IMAGE_TOO_LARGE, st, msg, retryable=True, should_compress=True, should_fallback=False)

    if st == 529 or _OVERLOADED_RE.search(msg):
        return ClassifiedError(FailoverReason.OVERLOADED, st, msg, retryable=True, should_compress=False, should_fallback=True, retry_after_s=ra)

    if st == 429 or "rate_limit" in msg.lower() or "too many requests" in msg.lower():
        return ClassifiedError(FailoverReason.RATE_LIMIT, st, msg, retryable=True, should_compress=False, should_fallback=True, retry_after_s=ra)

    if st in (408, 599) or _TIMEOUT_RE.search(msg):
        return ClassifiedError(FailoverReason.TIMEOUT, st, msg, retryable=True, should_compress=False, should_fallback=True, retry_after_s=ra)

    if st in (500, 502, 503, 504):
        return ClassifiedError(FailoverReason.SERVER_ERROR, st, msg, retryable=True, should_compress=False, should_fallback=True, retry_after_s=ra)

    if st in (401, 403) or _AUTH_RE.search(msg):
        return ClassifiedError(FailoverReason.AUTH, st, msg, retryable=False, should_compress=False, should_fallback=True)

    if st == 404 or _NOT_FOUND_RE.search(msg):
        return ClassifiedError(FailoverReason.MODEL_NOT_FOUND, st, msg, retryable=False, should_compress=False, should_fallback=True)

    if st == 400:
        return ClassifiedError(FailoverReason.FORMAT_ERROR, st, msg, retryable=False, should_compress=False, should_fallback=False)

    return ClassifiedError(FailoverReason.UNKNOWN, st, msg, retryable=False, should_compress=False, should_fallback=False, retry_after_s=ra)


class RouteCooldownRegistry:
    """Tracks monotonic cooldown deadlines per `(provider/model)` route to skip known-degraded routes."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._deadlines: dict[str, float] = {}
        self._hits: dict[str, int] = {}

    def arm(self, route: str, *, reason: FailoverReason, retry_after_s: float | None = None) -> float:
        key = str(route or "")
        hits = self._hits.get(key, 0) + 1
        self._hits[key] = hits
        if retry_after_s is not None and retry_after_s > 0:
            dur = float(retry_after_s)
        elif reason in (FailoverReason.RATE_LIMIT, FailoverReason.BILLING, FailoverReason.AUTH):
            dur = min(14400.0, 60.0 * (2 ** min(8, hits - 1)))
        elif reason == FailoverReason.OVERLOADED:
            dur = 30.0
        else:
            dur = 5.0
        self._deadlines[key] = self._clock() + dur
        return dur

    def is_cooling(self, route: str) -> bool:
        key = str(route or "")
        dl = self._deadlines.get(key)
        if dl is None:
            return False
        if self._clock() >= dl:
            self._deadlines.pop(key, None)
            return False
        return True

    def clear(self, route: str) -> None:
        key = str(route or "")
        self._deadlines.pop(key, None)
        self._hits.pop(key, None)


class ThinkingReplayGuard:
    """Non-destructive per-session fingerprint guard for rejected Anthropic thinking blocks.

    Canonical history in SQLite stays intact; only outbound request copies drop fingerprinted blocks.
    """

    def __init__(self) -> None:
        self._rejected: set[str] = set()

    @staticmethod
    def fingerprint(block: dict[str, Any]) -> str:
        btype = str(block.get("type") or "")
        sig = str(block.get("signature") or block.get("data") or block.get("thinking") or "")[:256]
        return hashlib.sha256(f"{btype}:{sig}".encode("utf-8")).hexdigest()[:24]

    def remember_all(self, messages: list[dict[str, Any]]) -> int:
        added = 0
        for m in messages:
            content = m.get("content")
            if m.get("role") == "assistant" and isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"):
                        fp = self.fingerprint(b)
                        if fp not in self._rejected:
                            self._rejected.add(fp)
                            added += 1
        return added

    def has_rejections(self) -> bool:
        return bool(self._rejected)

    def clear(self) -> None:
        self._rejected.clear()

    def strip_rejected(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self._rejected:
            return messages
        out: list[dict[str, Any]] = []
        for m in messages:
            content = m.get("content")
            if m.get("role") == "assistant" and isinstance(content, list):
                kept = [
                    b for b in content
                    if not (
                        isinstance(b, dict)
                        and b.get("type") in ("thinking", "redacted_thinking")
                        and self.fingerprint(b) in self._rejected
                    )
                ]
                if not kept:
                    continue
                out.append({**m, "content": kept})
            else:
                out.append(m)
        return out
