"""Direct async OpenAI-compatible provider (OpenAI, xAI Grok, Gemini OAI endpoint)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from ...redact import strip_think_tags
from ..http_pool import get_shared_http_client
from ..llm_errors import classify_llm_error, jittered_backoff
from ..repetition import RunawayStreamWatch
from .base import LLMResponse, OPENAI_URL, ToolCall


def _uses_completion_tokens(model: str) -> bool:
    low = (model or "").strip().lower()
    return low.startswith(("o1", "o3", "o4", "gpt-5"))


class OpenAICompatProvider:
    """Direct async provider for OpenAI (`gpt-*`, `o3*`), xAI (`grok-*`), and Google Gemini (OpenAI compat)."""

    def __init__(self, api_key: str, base_url: str = OPENAI_URL, http_client: Any = None, retry_pause_s: float = 0.5):
        self._api_key = api_key
        self._url = base_url
        self._client = http_client
        self._using_shared = False
        self._pause_s = retry_pause_s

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

    @staticmethod
    def _to_oai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        for m in messages:
            role, content = m.get("role", "user"), m.get("content")
            if isinstance(content, str):
                out.append({"role": role, "content": content})
            elif isinstance(content, list):
                if role == "assistant":
                    txt = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
                    tcs = [
                        {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                        for b in content if isinstance(b, dict) and b.get("type") == "tool_use"
                    ]
                    msg_obj: dict[str, Any] = {"role": "assistant", "content": txt or None}
                    if tcs:
                        msg_obj["tool_calls"] = tcs
                    out.append(msg_obj)
                else:
                    tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
                    if tool_results:
                        for tr in tool_results:
                            out.append({"role": "tool", "tool_call_id": tr.get("tool_use_id", ""), "content": str(tr.get("content") or "")})
                    else:
                        img_blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "image"]
                        if img_blocks:
                            parts: list[dict[str, Any]] = []
                            for b in content:
                                if not isinstance(b, dict):
                                    continue
                                btype = b.get("type")
                                if btype == "text":
                                    parts.append({"type": "text", "text": str(b.get("text") or "")})
                                elif btype == "image":
                                    src = b.get("source") or {}
                                    if src.get("type") == "base64" and src.get("data"):
                                        mime = str(src.get("media_type") or "image/png")
                                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{src['data']}"}})
                                    elif isinstance(b.get("image_url"), dict):
                                        parts.append({"type": "image_url", "image_url": b["image_url"]})
                            out.append({"role": "user", "content": parts})
                        else:
                            txt = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
                            out.append({"role": "user", "content": txt})
        return out

    async def _stream_oai(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
        model: str,
        on_delta: Callable[[str], Awaitable[None]],
    ) -> tuple[int, LLMResponse | None, str, dict[str, Any]]:
        client = await self._http()
        text_chunks: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        used_model = model
        rep_watch = RunawayStreamWatch()
        stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}

        async with client.stream("POST", self._url, headers=headers, json=stream_payload) as r:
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
                    ev = json.loads(data_s)
                except ValueError:
                    continue
                if ev.get("model"):
                    used_model = str(ev["model"])
                if isinstance(ev.get("usage"), dict):
                    u = ev["usage"]
                    usage = {"input_tokens": int(u.get("prompt_tokens") or 0), "output_tokens": int(u.get("completion_tokens") or 0)}
                choice = (ev.get("choices") or [{}])[0]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    chunk = str(delta["content"])
                    text_chunks.append(chunk)
                    if rep_watch.feed(chunk):
                        break
                    await on_delta(strip_think_tags("".join(text_chunks)))
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index") or 0)
                    slot = tc_acc.setdefault(idx, {"id": "", "name": [], "arguments": []})
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"].append(str(fn["name"]))
                    if fn.get("arguments"):
                        slot["arguments"].append(str(fn["arguments"]))

        clean_text = strip_think_tags("".join(text_chunks)).strip()
        calls: list[ToolCall] = []
        raw_blocks: list[dict[str, Any]] = []
        if clean_text:
            raw_blocks.append({"type": "text", "text": clean_text})
        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            sname = "".join(slot["name"])
            sargs = "".join(slot["arguments"])
            try:
                args = json.loads(sargs or "{}")
            except ValueError:
                args = {}
            t_args = args if isinstance(args, dict) else {}
            calls.append(ToolCall(id=slot["id"], name=sname, arguments=t_args))
            raw_blocks.append({"type": "tool_use", "id": slot["id"], "name": sname, "input": t_args})
        return 200, LLMResponse(
            text=clean_text,
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end_turn",
            usage=usage,
            model=used_model,
            raw_content=raw_blocks,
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
        **_extra: Any,
    ) -> LLMResponse:
        tok_key = "max_completion_tokens" if _uses_completion_tokens(model) else "max_tokens"
        payload: dict[str, Any] = {
            "model": model,
            "messages": self._to_oai_messages(system, messages),
            tok_key: max_tokens,
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["schema"]}}
                for t in tools
            ]
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        client = await self._http()

        last_err = ""
        for attempt in range(3):
            if on_delta is not None and hasattr(client, "stream"):
                try:
                    st, streamed, err_b, hdrs = await self._stream_oai(headers, payload, model, on_delta)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    st, streamed, err_b, hdrs = 599, None, f"{type(exc).__name__}: {exc}", {}
                if st < 400 and streamed is not None:
                    return streamed
                last_err = f"OpenAI-compat HTTP {st}: {err_b[:240]}"
                cls = classify_llm_error(st, last_err, hdrs)
                if (cls.retryable or st == 599) and attempt < 2 and self._pause_s > 0:
                    await asyncio.sleep(jittered_backoff(attempt, base_s=self._pause_s))
                    continue
                raise RuntimeError(last_err)

            try:
                r = await client.post(self._url, headers=headers, json=payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = f"OpenAI-compat HTTP 599: {type(exc).__name__}: {exc}"
                if attempt < 2 and self._pause_s > 0:
                    await asyncio.sleep(jittered_backoff(attempt, base_s=self._pause_s))
                    continue
                raise RuntimeError(last_err) from exc

            hdrs = dict(getattr(r, "headers", None) or {})
            try:
                data = r.json()
            except ValueError:
                data = {"error": r.text[:400]}
            if r.status_code >= 400:
                last_err = f"OpenAI-compat HTTP {r.status_code}: {str(data)[:240]}"
                cls = classify_llm_error(r.status_code, last_err, hdrs)
                if cls.retryable and attempt < 2 and self._pause_s > 0:
                    await asyncio.sleep(jittered_backoff(attempt, base_s=self._pause_s))
                    continue
                raise RuntimeError(last_err)
            msg = ((data.get("choices") or [{}])[0]).get("message") or {}
            text = strip_think_tags(str(msg.get("content") or "")).strip()
            calls: list[ToolCall] = []
            raw_blocks: list[dict[str, Any]] = []
            if text:
                raw_blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                tc_id, name = str(tc.get("id") or ""), str(fn.get("name") or "")
                calls.append(ToolCall(id=tc_id, name=name, arguments=args if isinstance(args, dict) else {}))
                raw_blocks.append({"type": "tool_use", "id": tc_id, "name": name, "input": args if isinstance(args, dict) else {}})
            u = data.get("usage") or {}
            return LLMResponse(
                text=text,
                tool_calls=calls,
                stop_reason="tool_use" if calls else "end_turn",
                usage={"input_tokens": int(u.get("prompt_tokens") or 0), "output_tokens": int(u.get("completion_tokens") or 0)},
                model=str(data.get("model") or model),
                raw_content=raw_blocks,
            )
        raise RuntimeError(last_err or "OpenAI-compat request failed")
