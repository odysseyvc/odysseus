"""Two-stage deterministic tool-result pruning and compaction summary validation."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .tool_results import ResultBudget, maybe_offload_result

_REFUSAL_PREFIXES = (
    "i'm sorry, i cannot",
    "i am sorry, i cannot",
    "i cannot summarize",
    "i can't summarize",
    "as an ai",
)


def _content_as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


def _is_refusal_response(text: str) -> bool:
    low = " ".join(str(text or "").strip().lower().split())
    return any(low.startswith(p) for p in _REFUSAL_PREFIXES)


def validate_condense_summary(text: str, stop_reason: str = "end_turn") -> tuple[bool, str]:
    """Ensure compaction summaries are non-empty, untruncated, and non-refusals."""
    clean = str(text or "").strip()
    if not clean:
        return False, "empty"
    if stop_reason == "max_tokens":
        return False, "truncated_max_tokens"
    if _is_refusal_response(clean):
        return False, "refusal"
    return True, clean


def _find_pending_tool_round_start(messages: list[dict[str, Any]]) -> int:
    """Protect the most recent assistant(tool_use) + tool_result round from pruning."""
    if not messages:
        return len(messages)
    idx = len(messages) - 1
    while idx > 0 and messages[idx].get("role") == "user":
        content = messages[idx].get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return max(0, idx - 1)
        idx -= 1
    return max(0, len(messages) - 1)


def prune_tool_results(
    messages: list[dict[str, Any]],
    *,
    cache_dir: Path | None = None,
    keep_tail_messages: int = 4,
    strip_images: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Deterministic zero-LLM 3-pass context pruner:
      1. Lossless dedup of identical large (>=512 chars) tool outputs (keeps newest).
      2. Offload/stub old non-tail tool outputs (>1500 chars) while sparing pending tool rounds.
      3. Retire stale base64 images/documents outside newest turns (or all when `strip_images=True`).
    Returns `(new_messages, chars_reclaimed)`.
    """
    if not messages:
        return messages, 0

    tail_cut = min(max(0, len(messages) - max(1, keep_tail_messages)), _find_pending_tool_round_start(messages))
    img_cut = len(messages) if strip_images else max(0, len(messages) - 2)
    reclaimed = 0

    # Pass 1: find newest occurrence of identical >=512-char tool_result payloads
    newest_by_hash: dict[str, tuple[int, int]] = {}
    for mi, m in enumerate(messages):
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for bi, b in enumerate(c):
            if isinstance(b, dict) and b.get("type") == "tool_result":
                txt = _content_as_text(b.get("content"))
                if len(txt) >= 512:
                    digest = hashlib.sha256(txt.encode("utf-8", errors="replace")).hexdigest()[:20]
                    newest_by_hash[digest] = (mi, bi)

    budget = ResultBudget(max_result_chars=1200, turn_budget_chars=2400)
    out: list[dict[str, Any]] = []
    for mi, m in enumerate(messages):
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue

        new_blocks: list[dict[str, Any]] = []
        changed = False
        for bi, b in enumerate(content):
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype in ("image", "document") and mi < img_cut:
                src_len = len(str((b.get("source") or {}).get("data") or ""))
                reclaimed += src_len
                changed = True
                new_blocks.append({"type": "text", "text": f"[Earlier {btype} omitted to free context]"})
                continue

            if btype == "tool_result":
                txt = _content_as_text(b.get("content"))
                if len(txt) >= 512:
                    digest = hashlib.sha256(txt.encode("utf-8", errors="replace")).hexdigest()[:20]
                    if newest_by_hash.get(digest) != (mi, bi):
                        stub = f"[Duplicate tool output omitted ({len(txt)} chars) — see newer identical result below]"
                        reclaimed += max(0, len(txt) - len(stub))
                        changed = True
                        new_blocks.append({**b, "content": stub})
                        continue
                if mi < tail_cut and len(txt) > 1500 and not txt.startswith("<persisted-output "):
                    tid = str(b.get("tool_use_id") or f"pruned_{mi}_{bi}")
                    stub = maybe_offload_result("pruned_history", tid, txt, cache_dir=cache_dir, budget=budget, force=True)
                    if len(stub) < len(txt):
                        reclaimed += len(txt) - len(stub)
                        changed = True
                        new_blocks.append({**b, "content": stub})
                        continue
            new_blocks.append(b)
        out.append({**m, "content": new_blocks} if changed else m)
    return out, reclaimed


def cap_visual_context(messages: list[dict[str, Any]], *, max_screenshots: int = 5) -> tuple[list[dict[str, Any]], int]:
    """Keep only the newest `max_screenshots` base64 image blocks in context (prevents visual bloat)."""
    keep_n = max(1, int(max_screenshots))
    positions: list[tuple[int, int]] = []
    for mi, m in enumerate(messages):
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for bi, b in enumerate(content):
            if isinstance(b, dict) and b.get("type") == "image":
                positions.append((mi, bi))
    if len(positions) <= keep_n:
        return messages, 0

    retire = set(positions[: len(positions) - keep_n])
    retired_count = len(retire)
    out: list[dict[str, Any]] = []
    for mi, m in enumerate(messages):
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        changed = False
        new_blocks: list[dict[str, Any]] = []
        for bi, b in enumerate(content):
            if (mi, bi) in retire:
                changed = True
                new_blocks.append({"type": "text", "text": "[Earlier browser screenshot retired to preserve visual context]"})
            else:
                new_blocks.append(b)
        out.append({**m, "content": new_blocks} if changed else m)
    return out, retired_count
