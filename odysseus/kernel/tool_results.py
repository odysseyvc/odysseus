"""Context-scaled tool result offloading, per-turn output budgets, and secret-safe truncation."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..redact import redact_secrets
from ..storage import open_exclusive

PINNED_NO_OFFLOAD = frozenset({"tool_result_read", "files_read", "skill_read"})
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_SPOOF_TAG_RE = re.compile(r"</?(?:tool_result|tool_call|system)\s*>", re.I)


@dataclass(frozen=True)
class ResultBudget:
    max_result_chars: int
    turn_budget_chars: int


def budget_for_context(context_window_tokens: int = 200_000) -> ResultBudget:
    """Compute per-result (15% window, 8K-80K) and per-turn aggregate (30% window, 16K-160K) budgets."""
    win_chars = max(8_000, int(context_window_tokens or 200_000) * 4)
    return ResultBudget(
        max_result_chars=max(8_000, min(80_000, int(win_chars * 0.15))),
        turn_budget_chars=max(16_000, min(160_000, int(win_chars * 0.30))),
    )


def sanitize_tool_error(text: str) -> str:
    """Strip structural delimiter tags from tool errors before feeding back to the model."""
    return _SPOOF_TAG_RE.sub("", str(text or "")).strip()


def truncate_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.6) -> str:
    """Redact secrets BEFORE truncating to preserve failing tails safely."""
    clean = redact_secrets(str(text or ""))
    if max_chars <= 0 or len(clean) <= max_chars:
        return clean
    marker = "\n[... {omitted} chars omitted ...]\n"
    usable = max(200, max_chars - 48)
    head_len = int(usable * max(0.1, min(0.9, head_ratio)))
    tail_len = max(80, usable - head_len)
    nl_head = clean.rfind("\n", 0, head_len)
    if nl_head >= head_len // 2:
        head_len = nl_head
    nl_tail = clean.find("\n", max(0, len(clean) - tail_len))
    if nl_tail != -1 and len(clean) - nl_tail >= tail_len // 2:
        tail_start = nl_tail + 1
    else:
        tail_start = len(clean) - tail_len
    omitted = max(0, tail_start - head_len)
    return clean[:head_len] + marker.format(omitted=omitted) + clean[tail_start:]


def _unwrap_pageable_json(text: str) -> str:
    """Unwrap JSON envelopes whose body is one large multi-line string field so paging works cleanly."""
    s = text.strip()
    if not s.startswith("{") or len(s) < 512:
        return text
    try:
        obj = json.loads(s)
    except ValueError:
        return text
    if not isinstance(obj, dict):
        return text
    for key in ("output", "content", "text", "result", "body"):
        val = obj.get(key)
        if isinstance(val, str) and "\n" in val and len(val) >= len(s) * 0.5:
            meta = {k: v for k, v in obj.items() if k != key}
            header = f"[Metadata: {json.dumps(meta, ensure_ascii=False)[:300]}]\n" if meta else ""
            return header + val
    return text


def _safe_ref_id(tool_use_id: str, cache_dir: Path | None) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]", "_", str(tool_use_id or "res"))[:60].strip("_") or "res"
    if len(base) < 4:
        base = f"res_{base}"
    if cache_dir is not None and (cache_dir / f"{base}.txt").exists():
        idx = 2
        while (cache_dir / f"{base}_{idx}.txt").exists():
            idx += 1
        base = f"{base}_{idx}"
    return base[:80]


def maybe_offload_result(
    tool_name: str,
    tool_use_id: str,
    text: str,
    *,
    cache_dir: Path | None,
    budget: ResultBudget,
    force: bool = False,
) -> str:
    """Offload oversized tool outputs to private disk storage with a head+tail preview pointer."""
    raw = str(text or "")
    short_name = str(tool_name or "").rsplit("__", 1)[-1]
    if short_name in PINNED_NO_OFFLOAD:
        return raw
    if not force and len(raw) <= budget.max_result_chars:
        return raw

    pageable = _unwrap_pageable_json(raw)
    clean = redact_secrets(pageable)
    preview_cap = min(1500, max(200, min(budget.max_result_chars // 2, budget.turn_budget_chars // 4)))
    preview = truncate_head_tail(clean, preview_cap, head_ratio=0.6)

    if cache_dir is not None:
        try:
            ref_id = _safe_ref_id(tool_use_id, cache_dir)
            path = cache_dir / f"{ref_id}.txt"
            data = clean.encode("utf-8")
            with open_exclusive(path, mode=0o600, overwrite=True) as f:
                f.write(data)
                f.flush()
            if path.stat().st_size == len(data):
                return (
                    f'<persisted-output ref="{ref_id}" chars="{len(clean)}">\n'
                    f"{preview}\n"
                    f"</persisted-output>\n"
                    f'Use tool_result_read(ref_id="{ref_id}", offset=0, limit=4000) to inspect more.'
                )
        except OSError:
            pass
    return truncate_head_tail(clean, min(budget.max_result_chars, 8_000 if force else budget.max_result_chars), head_ratio=0.4)


def enforce_turn_budget(
    results: list[dict[str, Any]],
    tool_names: list[str],
    *,
    cache_dir: Path | None,
    budget: ResultBudget,
) -> list[dict[str, Any]]:
    """If a parallel tool batch exceeds per-turn char budget, offload largest items first."""
    total = sum(len(str(r.get("content") or "")) for r in results)
    if total <= budget.turn_budget_chars:
        return results
    out = [dict(r) for r in results]
    indexed = sorted(
        range(len(out)),
        key=lambda i: len(str(out[i].get("content") or "")),
        reverse=True,
    )
    for idx in indexed:
        if total <= budget.turn_budget_chars:
            break
        cur = str(out[idx].get("content") or "")
        if len(cur) <= 2000 or cur.startswith("<persisted-output "):
            continue
        tname = tool_names[idx] if idx < len(tool_names) else ""
        if str(tname).rsplit("__", 1)[-1] in PINNED_NO_OFFLOAD:
            continue
        shrunk = maybe_offload_result(
            tname,
            str(out[idx].get("tool_use_id") or f"turn_{idx}"),
            cur,
            cache_dir=cache_dir,
            budget=budget,
            force=True,
        )
        if len(shrunk) < len(cur):
            total -= len(cur) - len(shrunk)
            out[idx]["content"] = shrunk
    return out


def read_offloaded_result(cache_dir: Path, ref_id: str, *, offset: int = 0, limit: int = 4000) -> str:
    """Safely read a character slice from a tenant-scoped offloaded tool result file."""
    rid = str(ref_id or "").strip()
    if not _SAFE_REF_RE.fullmatch(rid):
        return "Invalid tool result reference id."
    path = cache_dir / f"{rid}.txt"
    if not path.is_file():
        return f"Offloaded output `{rid}` was not found."
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"Could not read offloaded output `{rid}`: {type(exc).__name__}"
    start = max(0, int(offset or 0))
    span = max(200, min(20_000, int(limit or 4000)))
    slice_text = text[start:start + span]
    end = start + len(slice_text)
    header = f"[ref={rid} chars={start}..{end}/{len(text)}]"
    return f"{header}\n{slice_text}"
