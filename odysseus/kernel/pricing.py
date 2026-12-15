"""Model pricing tables, token accounting helpers, and shared `Outcome` dataclass."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Dollars per million tokens: (input, output, cache_read, cache_write_5m).
PRICES: dict[str, tuple[float, float, float, float]] = {
    # Claude 5.5 family (legacy default labels)
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    # Anthropic Claude 3.x / 4.x models
    "claude-sonnet-4-20250514": (3.00, 15.00, 0.30, 3.75),
    "claude-sonnet-4-5": (3.00, 15.00, 0.30, 3.75),
    "claude-opus-4-20250514": (15.00, 75.00, 1.50, 18.75),
    "claude-opus-4-1": (15.00, 75.00, 1.50, 18.75),
    "claude-3-7-sonnet-20250219": (3.00, 15.00, 0.30, 3.75),
    "claude-3-5-sonnet-20241022": (3.00, 15.00, 0.30, 3.75),
    "claude-3-5-haiku-20241022": (0.80, 4.00, 0.08, 1.00),
    "claude-haiku-4-5": (1.00, 5.00, 0.10, 1.25),
    # OpenAI / Google / xAI fallbacks
    "gpt-4o": (2.50, 10.00, 1.25, 2.50),
    "gpt-4o-mini": (0.15, 0.60, 0.075, 0.15),
    "o3": (2.00, 8.00, 0.50, 2.00),
    "o4-mini": (1.10, 4.40, 0.275, 1.10),
    "gemini-2.5-pro": (1.25, 10.00, 0.3125, 1.25),
    "gemini-2.5-flash": (0.30, 2.50, 0.075, 0.30),
    "grok-3": (3.00, 15.00, 0.75, 3.00),
}
HOUR_WRITE = 2.0
DEAREST = (4.00, 20.00, 0.20, 5.00)

TOKEN_KINDS = (
    ("tokens_in", "input_tokens"),
    ("tokens_cache_read", "cache_read_input_tokens"),
    ("tokens_cache_write", "cache_creation_input_tokens"),
    ("tokens_out", "output_tokens"),
)

REFUSED = "The model declined to go on with this one, so nothing more was done. If that looks wrong, say it another way."


def estimate_usd(model: str, usage: dict[str, Any]) -> float:
    p_in, p_out, p_read, p_write = PRICES.get(model, DEAREST)
    written = usage.get("cache_creation_input_tokens") or 0
    kinds = usage.get("cache_creation")
    hour = min(written, int((kinds.get("ephemeral_1h_input_tokens") if isinstance(kinds, dict) else 0) or 0))
    return (
        (usage.get("input_tokens") or 0) * p_in
        + (usage.get("output_tokens") or 0) * p_out
        + (usage.get("cache_read_input_tokens") or 0) * p_read
        + (written - hour) * p_write
        + hour * p_in * HOUR_WRITE
    ) / 1_000_000


def _most(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = {**a, **{k: v for k, v in b.items() if v is not None}}
    for _, k in TOKEN_KINDS:
        if k in a or k in b:
            out[k] = max(int(a.get(k) or 0), int(b.get(k) or 0))
    return out


@dataclass
class Outcome:
    status: str                 # done | stopped | stuck | budget | day_budget | turn_limit | error
    text: str = ""
    cost_usd: float = 0.0
    turns: int = 0
    detail: str = ""
    first_word_s: float | None = None
    tokens: dict | None = None
