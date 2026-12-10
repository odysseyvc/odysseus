"""Egress secret redaction, streaming settled-boundary holdback, <think> tag scrubbing, and silence sentinels."""
from __future__ import annotations

import re

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_PREFIX_TOKEN_RE = re.compile(
    r"\b("
    r"sk-ant-[A-Za-z0-9_-]{12,}"
    r"|sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}"
    r"|pk_(?:live|test)_[A-Za-z0-9_-]{16,}"
    r"|rk_(?:live|test)_[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{14,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|AGE-SECRET-KEY-1[0-9A-Za-z]{16,}"
    r"|LS0tLS1CRUdJTi[A-Za-z0-9+/=]{16,}"
    r"|\d{8,12}:[A-Za-z0-9_-]{30,}"
    r")"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*Bearer|Bearer)\s+([A-Za-z0-9._~+/=-]{12,})")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|api_key|apikey|secret|token|cookie|x-api-key)\s*([:=])\s*(['\"]?)([^\s'\"`,;}{]{8,})\3"
)

_LITERAL_PREFIXES = (
    "-----BEGIN",
    "LS0tLS1CRUdJTi",
    "AGE-SECRET-KEY-1",
    "github_pat_",
    "sk-ant-",
    "sk-proj-",
    "sk-svcacct-",
    "sk-",
    "pk_live_",
    "pk_test_",
    "rk_live_",
    "rk_test_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "AKIA",
    "AIza",
    "eyJ",
)
_OPEN_KV_TAIL_RE = re.compile(
    r"(?i)(?:authorization\s*:\s*bearer\s+|bearer\s+|(?:password|passwd|api_key|apikey|secret|token|cookie|x-api-key)\s*[:=]\s*)[^\s\n]*$"
)

THINK_TAG_NAMES = (
    "think",
    "thinking",
    "reasoning",
    "thought",
    "REASONING_SCRATCHPAD",
    "mm:think",
    "思考",
    "反思",
    "推理",
)
_TAG_ALT = "|".join(re.escape(n) for n in THINK_TAG_NAMES)
_THINK_BLOCK_RE = re.compile(rf"(?is)(?:^|(?<=\n))\s*<({_TAG_ALT})>.*?</\1>\s*(?=\n|$)")
_THINK_INLINE_PAIR_RE = re.compile(rf"(?is)<({_TAG_ALT})>.*?</\1>")
_THINK_OPEN_TAIL_RE = re.compile(rf"(?is)(?:^|(?<=\n))\s*<({_TAG_ALT})>.*$")
_ORPHAN_CLOSE_RE = re.compile(rf"(?im)^[ \t]*</(?:{_TAG_ALT})>[ \t]*\n?")
_CF_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_SILENCE_TARGETS = ("NO_REPLY", "[SILENT]", "SILENT")


def redact_secrets(text: str) -> str:
    """Mask private keys, API keys, bearer tokens, JWTs, and password/secret assignments to fixpoint."""
    out = str(text or "")
    if not out:
        return ""
    for _ in range(3):
        prev = out
        out = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", out)
        out = _PREFIX_TOKEN_RE.sub(lambda m: m.group(1)[:4] + "***[REDACTED]", out)
        out = _JWT_RE.sub("eyJ***[REDACTED_JWT]", out)
        out = _BEARER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", out)
        out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]{m.group(3)}", out)
        if out == prev:
            break
    return out


class StreamingRedactor:
    """Holds back uncertain trailing secret prefixes during token streaming so keys never flash in drafts."""

    def settled_end(self, full_text: str) -> int:
        s = str(full_text or "")
        n = len(s)
        if not s:
            return 0
        # Unclosed PEM block
        last_begin = s.rfind("-----BEGIN ")
        if last_begin != -1 and "-----END " not in s[last_begin:]:
            n = min(n, last_begin)
        # Open trailing Authorization/Bearer/KV assignment without terminating whitespace
        m_kv = _OPEN_KV_TAIL_RE.search(s[:n])
        if m_kv:
            n = min(n, m_kv.start())
        # Trailing partial literal prefix (or partial prefix of a known literal like "<--", "sk-")
        tail_space = max(s.rfind(" ", 0, n), s.rfind("\n", 0, n), s.rfind("\t", 0, n), s.rfind("`", 0, n), s.rfind('"', 0, n))
        tok_start = tail_space + 1
        tok = s[tok_start:n]
        if tok:
            for lit in _LITERAL_PREFIXES:
                if lit.startswith(tok) or tok.startswith(lit) or (tok.startswith("eyJ") and tok.count(".") < 2):
                    n = min(n, tok_start)
                    break
            else:
                # Partial Telegram bot token like "123456789:AAF..." still growing
                if re.fullmatch(r"\d{8,12}:[A-Za-z0-9_-]{0,40}", tok):
                    n = min(n, tok_start)
        return max(0, n)

    def feed(self, full_text: str) -> str:
        text = str(full_text or "")
        end = self.settled_end(text)
        return redact_secrets(text[:end])

    def flush(self, full_text: str) -> str:
        return redact_secrets(full_text)


def _outside_code_fences_replace(text: str, replacer) -> str:
    """Apply `replacer` only to segments outside ``` fenced code blocks."""
    parts = re.split(r"(```[\s\S]*?```)", str(text or ""))
    out: list[str] = []
    for idx, seg in enumerate(parts):
        if idx % 2 == 1 and seg.startswith("```"):
            out.append(seg)
        else:
            out.append(replacer(seg))
    return "".join(out)


def strip_think_tags(text: str) -> str:
    """Remove complete <think>/<reasoning> blocks and orphan closing tags outside fenced code blocks."""
    s = str(text or "")
    if not s:
        return ""

    def _clean(seg: str) -> str:
        seg = _THINK_BLOCK_RE.sub("", seg)
        # Also remove standalone line-bound inline pairs at start of line or whole line
        seg = _THINK_INLINE_PAIR_RE.sub("", seg)
        seg = _ORPHAN_CLOSE_RE.sub("", seg)
        return seg

    cleaned = _outside_code_fences_replace(s, _clean)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


class StreamingThinkScrubber:
    """Stateful streaming filter hiding open <think>...</think> blocks and partial tag prefixes."""

    def feed(self, full_text: str) -> str:
        s = str(full_text or "")
        if not s:
            return ""
        # Strip completed blocks (both multiline and inline pairs) outside fenced code blocks first
        cleaned = _outside_code_fences_replace(
            s,
            lambda seg: _ORPHAN_CLOSE_RE.sub("", _THINK_INLINE_PAIR_RE.sub("", _THINK_BLOCK_RE.sub("", seg))),
        )
        # Hide an unclosed open <think> tail strictly outside any fenced code block
        segs = re.split(r"(```[\s\S]*?```)", cleaned)
        tail = segs[-1]
        if tail and "```" not in tail:
            m_open = _THINK_OPEN_TAIL_RE.search(tail)
            if m_open:
                tail = tail[:m_open.start()]
            lt = tail.rfind("<")
            if lt != -1 and ">" not in tail[lt:] and len(tail) - lt <= 24:
                frag = tail[lt + 1:].lower()
                if any(name.lower().startswith(frag) for name in THINK_TAG_NAMES) or not frag:
                    tail = tail[:lt]
            segs[-1] = tail
        cleaned = "".join(segs)
        return cleaned.strip()


def _normalize_silence(text: str) -> str:
    s = _CF_RE.sub("", str(text or "")).strip()
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return f"[{inner.upper()}]" if inner else ""
    return s.upper()


def is_silence_sentinel(text: str) -> bool:
    norm = _normalize_silence(text)
    return norm in _SILENCE_TARGETS or re.sub(r"[\[\]\s]+", "", norm) in ("NOREPLY", "NO_REPLY", "SILENT")


def has_partial_silence_prefix(text: str) -> bool:
    s = _CF_RE.sub("", str(text or "")).strip().upper()
    if not s or len(s) > 12:
        return False
    return any(t.startswith(s) and s != t for t in _SILENCE_TARGETS)
