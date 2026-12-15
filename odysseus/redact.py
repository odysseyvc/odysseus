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

TOOL_TAG_NAMES = (
    "tool_call",
    "function_calls",
    "invoke",
    "tool_code",
    "tool_response",
    "parameter",
    "antml:function_calls",
    "antml:invoke",
    "antml:parameter",
)
_TOOL_TAG_ALT = "|".join(re.escape(n) for n in TOOL_TAG_NAMES)
_TOOL_BLOCK_RE = re.compile(rf"(?is)<\s*({_TOOL_TAG_ALT})(?:\b[^>]*)?>.*?</\s*\1\s*>")
_TOOL_OPEN_TAIL_RE = re.compile(rf"(?is)<\s*(?:{_TOOL_TAG_ALT})(?:\b[^>]*)?>.*$")
_TOOL_ORPHAN_RE = re.compile(rf"(?is)</?\s*(?:{_TOOL_TAG_ALT})(?:\b[^>]*)?>")

_MCP_TOOL_RE = re.compile(r"\bmcp__odysseus__[a-z0-9_]+\b")
_TOOL_USE_ID_RE = re.compile(r"\btoolu_[A-Za-z0-9_-]{8,}\b")
_CONNECTOR_SLUG_RE = re.compile(
    r"\b(?:GOOGLESHEETS|GMAIL|GOOGLECALENDAR|GOOGLEDRIVE|GOOGLEDOCS|COMPOSIO|ATTIO)_[A-Z0-9_]{3,}\b"
)
_KERNEL_CLASS_RE = re.compile(
    r"\b(?:StatelessAgentRunner|CapabilitySpec|UnifiedDB|CodeRunner|NativeBrowserEngine|"
    r"SteelBrowserDriver|PlaywrightDriver|HybridAppBackend|DirectGoogleBackend|ComposioBackend|"
    r"EventBus|SpeculativePrefetcher|MemoryConsolidator|DurableRunJournal|CredentialVault)\b"
)
_INTERNAL_PATH_RE = re.compile(
    r"(?:/home/user/(?:work|in|out)/[^\s`'\"),;]*"
    r"|/tmp/look/[^\s`'\"),;]*"
    r"|/srv/odysseus/[^\s`'\"),;]*"
    r"|/data/(?:odysseus\.db|journal\.jsonl|history\.jsonl|computer\.json|taint\.bin)\b)"
)
_HARNESS_NOTE_BRACKET_RE = re.compile(
    r"\[(?:Recovery hint|Reflexion hint|Verification warning|Prior interrupted progress|Identical result to earlier|From the program)[^\]]*\]"
)
_HARNESS_NOTE_PAREN_RE = re.compile(
    r"\((?:The owner was NOT asked|The program showed the owner)[^)]*\)"
)
_URL_SPLIT_RE = re.compile(r"(https?://[^\s)\]>]+)")
_SPREADSHEET_OF_ID_RE = re.compile(r"\bof the spreadsheet\s+[`'\"]?[A-Za-z0-9_-]{20,}[`'\"]?")
_SPREADSHEET_ID_PHRASE_RE = re.compile(r"\bspreadsheet\s+[`'\"]?[A-Za-z0-9_-]{20,}[`'\"]?")
_LABELED_ID_RE = re.compile(
    r"(?i)\b(?:spreadsheet|sheet|document|doc|file|folder|thread|message|event|record|job|run|session|workflow)_?id"
    r"\s*[:=]\s*['\"`]?[A-Za-z0-9_-]{8,}['\"`]?"
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_OPAQUE_CLOUD_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_/@.-])[`'\"]?(?=[A-Za-z0-9_-]{24,})(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[a-z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{24,}[`'\"]?(?![A-Za-z0-9_/@.-])"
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


def _strip_tool_markup(text: str) -> str:
    """Remove completed and unclosed XML/antml tool-call blocks and stray tags."""
    s = str(text or "")
    if not s:
        return ""
    for _ in range(3):
        prev = s
        s = _TOOL_BLOCK_RE.sub("", s)
        if s == prev:
            break
    s = _TOOL_OPEN_TAIL_RE.sub("", s)
    return _TOOL_ORPHAN_RE.sub("", s)


def sanitize_user_output(text: str) -> str:
    """Scrub leaked tool-call XML, internal slugs/paths, kernel symbols, and harness notes."""
    s = str(text or "")
    if not s:
        return ""
    s = _strip_tool_markup(s)

    def _clean_non_url(chunk: str) -> str:
        chunk = _SPREADSHEET_OF_ID_RE.sub("of the spreadsheet", chunk)
        chunk = _SPREADSHEET_ID_PHRASE_RE.sub("spreadsheet", chunk)
        chunk = _LABELED_ID_RE.sub("", chunk)
        chunk = _UUID_RE.sub("", chunk)
        chunk = _OPAQUE_CLOUD_ID_RE.sub("", chunk)
        chunk = re.sub(r"\(\s*\)", "", chunk)
        return chunk

    def _clean_prose(seg: str) -> str:
        seg = _HARNESS_NOTE_BRACKET_RE.sub("", seg)
        seg = _HARNESS_NOTE_PAREN_RE.sub("", seg)
        seg = _MCP_TOOL_RE.sub("", seg)
        seg = _TOOL_USE_ID_RE.sub("", seg)
        seg = _CONNECTOR_SLUG_RE.sub("", seg)
        seg = _KERNEL_CLASS_RE.sub("", seg)
        seg = _INTERNAL_PATH_RE.sub("", seg)
        parts = _URL_SPLIT_RE.split(seg)
        seg = "".join(p if (i % 2 == 1) else _clean_non_url(p) for i, p in enumerate(parts))
        seg = re.sub(r"\s+([.,;:])", r"\1", seg)
        # Collapse spaces inside a line while keeping newlines and leading list indentation intact
        lines = [re.sub(r"(?<=\S)[ \t]{2,}", " ", ln).rstrip() for ln in seg.splitlines()]
        return "\n".join(lines)

    cleaned = _outside_code_fences_replace(s, _clean_prose)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


class StreamingThinkScrubber:
    """Stateful streaming filter hiding open <think> and <tool_call> blocks and partial tag prefixes."""

    def feed(self, full_text: str) -> str:
        s = str(full_text or "")
        if not s:
            return ""
        # Strip completed think & tool-call blocks cleanly
        s = _strip_tool_markup(s)
        cleaned = _outside_code_fences_replace(
            s,
            lambda seg: _ORPHAN_CLOSE_RE.sub("", _THINK_INLINE_PAIR_RE.sub("", _THINK_BLOCK_RE.sub("", seg))),
        )
        # Hide an unclosed open <tool_call> anywhere (including tail)
        m_tool_open = _TOOL_OPEN_TAIL_RE.search(cleaned)
        if m_tool_open:
            cleaned = cleaned[:m_tool_open.start()]
        # Hide an unclosed open <think> tail or partial tag prefix strictly outside any fenced code block
        segs = re.split(r"(```[\s\S]*?```)", cleaned)
        tail = segs[-1]
        if tail and "```" not in tail:
            m_open = _THINK_OPEN_TAIL_RE.search(tail)
            if m_open:
                tail = tail[:m_open.start()]
            lt = tail.rfind("<")
            if lt != -1 and ">" not in tail[lt:] and len(tail) - lt <= 32:
                frag = tail[lt + 1:].lstrip("/").lower()
                if (
                    not frag
                    or any(name.lower().startswith(frag) for name in (*THINK_TAG_NAMES, *TOOL_TAG_NAMES))
                ):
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
