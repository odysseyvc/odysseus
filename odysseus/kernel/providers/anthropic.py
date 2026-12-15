"""Direct async Anthropic Messages provider with ephemeral caching & model fallback."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from ..fast_json import loads as _fast_loads
from ..http_pool import get_shared_http_client
from ..llm_errors import RouteCooldownRegistry, classify_llm_error, jittered_backoff
from ..message_repair import RETRYABLE, _marked, _strip_cache_control
from ..repetition import RunawayStreamWatch
from .base import ANTHROPIC_URL, LLMResponse, ToolCall


class AnthropicProvider:
    """Direct async Anthropic Messages API with ephemeral prompt caching & automatic fallback."""

    def __init__(
        self,
        api_key: str,
        fallback_model: str = "",
        cache_1h: bool = False,
        http_client: Any = None,
        retry_pause_s: float = 0.5,
        cooldowns: RouteCooldownRegistry | None = None,
    ):
        self._api_key = api_key
        self._fallback = fallback_model
        self._cache_1h = cache_1h
        self._client = http_client
        self._using_shared = False
        self._pause_s = retry_pause_s
        self._cooldowns = cooldowns or RouteCooldownRegistry()

    async def _http(self):
        if self._client is None:
            self._client = get_shared_http_client()
            self._using_shared = True
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            if not self._using_shared:
                await self._client.aclose()
            self._client = None
            self._using_shared = False

    async def _post(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        *,
        cache: bool = True,
    ) -> tuple[int, dict[str, Any], dict[str, Any]]:
        cache_ctl: dict[str, Any] = {"type": "ephemeral"}
        if self._cache_1h:
            cache_ctl["ttl"] = "1h"
        if cache:
            sys_blocks = [{"type": "text", "text": system, "cache_control": cache_ctl}] if system else []
        else:
            sys_blocks = [{"type": "text", "text": system}] if system else []
        api_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]
        if api_tools and cache:
            api_tools[-1]["cache_control"] = cache_ctl
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": sys_blocks,
            "messages": _marked(messages, cache_ctl) if cache else [_strip_cache_control(m) for m in messages],
        }
        if api_tools:
            payload["tools"] = api_tools
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        client = await self._http()
        r = await client.post(ANTHROPIC_URL, headers=headers, json=payload)
        resp_headers = dict(getattr(r, "headers", None) or {})
        try:
            data = r.json()
        except ValueError:
            data = {"error": {"message": r.text[:400]}}
        return r.status_code, (data if isinstance(data, dict) else {}), resp_headers

    async def _stream_post(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        on_delta: Callable[[str], Awaitable[None]],
        *,
        cache: bool = True,
    ) -> tuple[int, LLMResponse | None, str, dict[str, Any]]:
        cache_ctl: dict[str, Any] = {"type": "ephemeral"}
        if self._cache_1h:
            cache_ctl["ttl"] = "1h"
        if cache:
            sys_blocks = [{"type": "text", "text": system, "cache_control": cache_ctl}] if system else []
        else:
            sys_blocks = [{"type": "text", "text": system}] if system else []
        api_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]
        if api_tools and cache:
            api_tools[-1]["cache_control"] = cache_ctl
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": sys_blocks,
            "messages": _marked(messages, cache_ctl) if cache else [_strip_cache_control(m) for m in messages],
            "stream": True,
        }
        if api_tools:
            payload["tools"] = api_tools
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        client = await self._http()
        text_chunks: list[str] = []
        blocks: dict[int, dict[str, Any]] = {}
        block_text_chunks: dict[int, list[str]] = {}
        tool_json_chunks: dict[int, list[str]] = {}
        thinking_chunks: dict[int, list[str]] = {}
        sig_chunks: dict[int, list[str]] = {}
        usage: dict[str, int] = {}
        stop_reason = "end_turn"
        used_model = model
        failed = ""
        resp_headers: dict[str, Any] = {}
        rep_watch = RunawayStreamWatch()

        async with client.stream("POST", ANTHROPIC_URL, headers=headers, json=payload) as r:
            resp_headers = dict(getattr(r, "headers", None) or {})
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", errors="replace")[:300]
                return r.status_code, None, body, resp_headers
            async for raw_line in r.aiter_lines():
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data_s = line[5:].strip()
                if not data_s or data_s == "[DONE]":
                    continue
                try:
                    ev = _fast_loads(data_s)
                except ValueError:
                    continue
                etype = ev.get("type")
                if etype == "message_start":
                    msg = ev.get("message") or {}
                    used_model = str(msg.get("model") or used_model)
                    for k, v in (msg.get("usage") or {}).items():
                        if isinstance(v, (int, float)):
                            usage[k] = int(v)
                elif etype == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    cb = ev.get("content_block") or {}
                    blocks[idx] = dict(cb)
                    if cb.get("type") == "tool_use":
                        tool_json_chunks[idx] = []
                elif etype == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    delta = ev.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        chunk = str(delta.get("text") or "")
                        if chunk:
                            text_chunks.append(chunk)
                            blocks.setdefault(idx, {"type": "text", "text": ""})
                            block_text_chunks.setdefault(idx, []).append(chunk)
                            if rep_watch.feed(chunk):
                                stop_reason = "repetition_loop"
                                break
                            await on_delta("".join(text_chunks))
                    elif dtype == "input_json_delta":
                        tool_json_chunks.setdefault(idx, []).append(str(delta.get("partial_json") or ""))
                    elif dtype == "thinking_delta":
                        blocks.setdefault(idx, {"type": "thinking"})
                        thinking_chunks.setdefault(idx, []).append(str(delta.get("thinking") or ""))
                    elif dtype == "signature_delta":
                        blocks.setdefault(idx, {"type": "thinking"})
                        sig_chunks.setdefault(idx, []).append(str(delta.get("signature") or ""))
                elif etype == "message_delta":
                    d = ev.get("delta") or {}
                    if d.get("stop_reason"):
                        stop_reason = str(d["stop_reason"])
                    for k, v in (ev.get("usage") or {}).items():
                        if isinstance(v, (int, float)):
                            usage[k] = max(usage.get(k, 0), int(v))
                elif etype == "error":
                    err = ev.get("error") or {}
                    failed = f"{err.get('type')}: {str(err.get('message') or '')[:200]}"
                    break
        if failed:
            return (529 if "overloaded" in failed else 500), None, failed, resp_headers

        raw_content: list[dict[str, Any]] = []
        calls: list[ToolCall] = []
        for idx in sorted(blocks):
            b = blocks[idx]
            if idx in block_text_chunks:
                b["text"] = str(b.get("text") or "") + "".join(block_text_chunks[idx])
            if b.get("type") == "tool_use":
                try:
                    parsed = _fast_loads("".join(tool_json_chunks.get(idx, ())) or "{}")
                except ValueError:
                    continue
                b["input"] = parsed if isinstance(parsed, dict) else {}
                calls.append(ToolCall(id=str(b.get("id") or ""), name=str(b.get("name") or ""), arguments=b["input"]))
            elif b.get("type") == "thinking":
                if idx in thinking_chunks:
                    b["thinking"] = str(b.get("thinking") or "") + "".join(thinking_chunks[idx])
                if idx in sig_chunks:
                    b["signature"] = str(b.get("signature") or "") + "".join(sig_chunks[idx])
                b.setdefault("thinking", "")
                if not b.get("signature"):
                    continue
            raw_content.append(b)
        return 200, LLMResponse(
            text="".join(text_chunks).strip(),
            tool_calls=calls,
            stop_reason=stop_reason,
            usage=usage,
            model=used_model,
            raw_content=raw_content,
        ), "", resp_headers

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
        async def attempt(call: Callable[[str], Awaitable[Any]]) -> tuple[Any, str]:
            has_fb = bool(self._fallback and self._fallback != model)
            if has_fb and self._cooldowns.is_cooling(model) and not self._cooldowns.is_cooling(self._fallback):
                try:
                    fb_res = await call(self._fallback)
                    if fb_res[0] < 400:
                        self._cooldowns.clear(self._fallback)
                    return fb_res, self._fallback
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return (599, None, f"{type(exc).__name__}: {exc}", {}), self._fallback

            got: Any = (599, None, "no response", {})
            last_cls = None
            for n in range(3):
                try:
                    got = await call(model)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    got = (599, None, f"{type(exc).__name__}: {exc}", {})
                st = got[0]
                if st < 400:
                    self._cooldowns.clear(model)
                    return got, model
                err_txt = str(got[2] or "")
                hdrs = got[3] if len(got) > 3 and isinstance(got[3], dict) else {}
                last_cls = classify_llm_error(st, err_txt, hdrs)
                if not last_cls.retryable and st != 599:
                    if last_cls.should_fallback and has_fb:
                        break
                    return got, model
                if n < 2 and self._pause_s > 0:
                    wait_s = (
                        min(last_cls.retry_after_s, 30.0)
                        if last_cls.retry_after_s is not None
                        else jittered_backoff(n, base_s=self._pause_s)
                    )
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)
            if has_fb and (last_cls is None or last_cls.should_fallback or got[0] in RETRYABLE or got[0] == 599):
                if last_cls is not None:
                    self._cooldowns.arm(model, reason=last_cls.reason, retry_after_s=last_cls.retry_after_s)
                try:
                    fb_res = await call(self._fallback)
                    if fb_res[0] < 400:
                        self._cooldowns.clear(self._fallback)
                    return fb_res, self._fallback
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return (599, None, f"{type(exc).__name__}: {exc}", {}), self._fallback
            return got, model

        if on_delta is not None and hasattr(await self._http(), "stream"):
            (status, streamed, err_body, _hdrs), _used = await attempt(
                lambda m: self._stream_post(m, system, messages, tools, max_tokens, on_delta, cache=cache)
            )
            if status < 400 and streamed is not None:
                return streamed
            raise RuntimeError(f"Anthropic stream HTTP {status}: {err_body[:240]}")

        async def plain(m: str) -> tuple[int, dict[str, Any], str, dict[str, Any]]:
            st, d, hdrs = await self._post(m, system, messages, tools, max_tokens, cache=cache)
            err_msg = ""
            if st >= 400 and isinstance(d, dict):
                err_msg = str((d.get("error") or {}).get("message") if isinstance(d.get("error"), dict) else d)
            return st, d, err_msg, hdrs

        (status, data, _err, _hdrs), used_model = await attempt(plain)
        data = data if isinstance(data, dict) else {"error": {"message": _err}}
        if status >= 400:
            err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else str(data)
            raise RuntimeError(f"Anthropic HTTP {status}: {str(err)[:240]}")
        content = data.get("content") or []
        texts: list[str] = []
        calls: list[ToolCall] = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                texts.append(str(b.get("text") or ""))
            elif b.get("type") == "tool_use":
                calls.append(ToolCall(
                    id=str(b.get("id") or ""),
                    name=str(b.get("name") or ""),
                    arguments=b.get("input") if isinstance(b.get("input"), dict) else {},
                ))
        return LLMResponse(
            text="\n".join(texts).strip(),
            tool_calls=calls,
            stop_reason=str(data.get("stop_reason") or "end_turn"),
            usage={k: int(v or 0) for k, v in (data.get("usage") or {}).items() if isinstance(v, (int, float))},
            model=str(data.get("model") or used_model),
            raw_content=content,
        )
