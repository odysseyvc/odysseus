"""Model tier selection and cross-provider failover routing."""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Awaitable, Callable

from ...config import Settings
from ..llm_errors import RouteCooldownRegistry, classify_llm_error
from ..message_repair import _strip_cache_control, without_thinking
from .anthropic import AnthropicProvider
from .base import GEMINI_OAI_URL, LLMProvider, LLMResponse, OPENAI_URL, XAI_URL
from .openai_compat import OpenAICompatProvider

_DEEP_INTENT_RE = re.compile(
    r"\b(research|analy[sz]e|compare|rank|report|deck|pdf|excel|spreadsheet|workbook|"
    r"memo|audit|build|write\s+a|python|code|script|plan\s+a|negotiate|book|download|"
    r"stitch|summarize\s+all|go\s+through\s+all)\b",
    re.I,
)


def classify_turn_tier(
    prompt: str,
    *,
    domains: tuple[str, ...] | list[str] = (),
    has_images: bool = False,
    turn: int = 1,
) -> str:
    """Classify turn complexity into `micro`, `fast`, or `deep`."""
    txt = (prompt or "").strip()
    if has_images or turn > 1 or len(txt) > 160 or _DEEP_INTENT_RE.search(txt):
        return "deep"
    if len(txt) <= 32 and not domains:
        return "micro"
    return "fast"


def select_turn_model(
    prompt: str,
    *,
    default_model: str,
    fast_model: str = "",
    has_images: bool = False,
    turn: int = 1,
) -> tuple[str, str]:
    """Choose `(model, tier)` for a turn: `fast` on short quick turns, `deep` on complex/multi-step/vision turns."""
    fm = (fast_model or "").strip()
    if not fm or fm == default_model:
        return default_model, "deep"
    tier = classify_turn_tier(prompt, has_images=has_images, turn=turn)
    if tier == "deep":
        return default_model, "deep"
    return fm, "fast"


def select_provider(settings: Settings, model: str) -> LLMProvider:
    """Choose the direct async LLM provider by model family prefix."""
    m = (model or settings.model).strip().lower()
    if m.startswith("grok-") and getattr(settings, "xai_api_key", ""):
        return OpenAICompatProvider(settings.xai_api_key, base_url=XAI_URL)
    if (m.startswith("gpt-") or m.startswith(("o1", "o3", "o4"))) and getattr(settings, "openai_api_key", ""):
        return OpenAICompatProvider(settings.openai_api_key, base_url=OPENAI_URL)
    if m.startswith("gemini-") and getattr(settings, "gemini_api_key", ""):
        return OpenAICompatProvider(settings.gemini_api_key, base_url=GEMINI_OAI_URL)
    use_1h = bool(getattr(settings, "stateless_cache_1h", False) or getattr(settings, "cache_1h", False))
    return AnthropicProvider(
        settings.anthropic_api_key,
        fallback_model=getattr(settings, "fallback_model", ""),
        cache_1h=use_1h,
    )


class FallbackLLMProvider:
    """Ordered cross-provider failover chain with monotonic cooldown gating and carrier scrubbing."""

    def __init__(
        self,
        routes: list[tuple[str, LLMProvider, str]],
        *,
        cooldowns: RouteCooldownRegistry | None = None,
        journal: Any = None,
        api_health: Any = None,
    ):
        self._routes = list(routes)
        self._cooldowns = cooldowns or RouteCooldownRegistry()
        self._journal = journal
        self._api_health = api_health
        self._route_params = [set(inspect.signature(prov.complete).parameters) for _rn, prov, _m in self._routes]

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        cache: bool = True,
    ) -> LLMResponse:
        active_indices = [i for i, (rname, _p, _m) in enumerate(self._routes) if not self._cooldowns.is_cooling(rname)]
        if not active_indices:
            active_indices = list(range(len(self._routes)))

        last_exc: Exception | None = None
        for idx in active_indices:
            route_name, prov, fallback_model = self._routes[idx]
            use_model = model if idx == 0 else fallback_model
            wire_msgs = (
                messages
                if idx == 0
                else without_thinking([_strip_cache_control(m) for m in messages])
            )
            params = self._route_params[idx]
            kw: dict[str, Any] = {}
            if "on_delta" in params and on_delta is not None:
                kw["on_delta"] = on_delta
            if "cache" in params:
                kw["cache"] = cache
            try:
                resp = await prov.complete(
                    model=use_model,
                    system=system,
                    messages=wire_msgs,
                    tools=tools,
                    max_tokens=max_tokens,
                    **kw,
                )
                self._cooldowns.clear(route_name)
                return resp
            except asyncio.CancelledError:
                raise
            except (RuntimeError, OSError) as exc:
                last_exc = exc
                cls = classify_llm_error(0, str(exc))
                if not cls.should_fallback:
                    raise
                self._cooldowns.arm(route_name, reason=cls.reason, retry_after_s=cls.retry_after_s)
                prov_key = route_name.split(":", 1)[0]
                if self._api_health is not None and hasattr(self._api_health, "report_error"):
                    try:
                        self._api_health.report_error(prov_key, str(exc)[:200], status_code=cls.status_code or None)
                    except Exception:
                        pass
                if self._journal is not None:
                    self._journal.write(
                        "llm_failover",
                        from_route=route_name,
                        reason=cls.reason.value,
                        status=cls.status_code,
                    )
                continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No LLM routes configured in FallbackLLMProvider")

    async def close(self) -> None:
        for _rname, prov, _m in self._routes:
            close_fn = getattr(prov, "close", None)
            if callable(close_fn):
                await close_fn()


def select_provider_chain(
    settings: Settings,
    model: str,
    *,
    journal: Any = None,
    api_health: Any = None,
) -> LLMProvider:
    """Build primary provider wrapped in `FallbackLLMProvider` when secondary provider keys are configured."""
    target = (model or settings.model).strip()
    primary = select_provider(settings, target)
    low = target.lower()
    if low.startswith("grok-") and getattr(settings, "xai_api_key", ""):
        p_kind = "xai"
    elif (low.startswith("gpt-") or low.startswith(("o1", "o3", "o4"))) and getattr(settings, "openai_api_key", ""):
        p_kind = "openai"
    elif low.startswith("gemini-") and getattr(settings, "gemini_api_key", ""):
        p_kind = "gemini"
    else:
        p_kind = "anthropic"

    routes: list[tuple[str, LLMProvider, str]] = [(f"{p_kind}:{target}", primary, target)]
    if p_kind != "anthropic" and getattr(settings, "anthropic_api_key", ""):
        anth_m = settings.model
        routes.append((f"anthropic:{anth_m}", AnthropicProvider(settings.anthropic_api_key, cache_1h=bool(getattr(settings, "cache_1h", False))), anth_m))
    if p_kind != "openai" and getattr(settings, "openai_api_key", ""):
        oai_m = getattr(settings, "openai_model", "") or "gpt-4o"
        routes.append((f"openai:{oai_m}", OpenAICompatProvider(settings.openai_api_key, base_url=OPENAI_URL), oai_m))
    if p_kind != "gemini" and getattr(settings, "gemini_api_key", ""):
        gem_m = getattr(settings, "gemini_model", "") or "gemini-2.5-pro"
        routes.append((f"gemini:{gem_m}", OpenAICompatProvider(settings.gemini_api_key, base_url=GEMINI_OAI_URL), gem_m))
    if p_kind != "xai" and getattr(settings, "xai_api_key", ""):
        grok_m = getattr(settings, "grok_model", "") or "grok-3"
        routes.append((f"xai:{grok_m}", OpenAICompatProvider(settings.xai_api_key, base_url=XAI_URL), grok_m))

    return primary if len(routes) == 1 else FallbackLLMProvider(routes, journal=journal, api_health=api_health)
