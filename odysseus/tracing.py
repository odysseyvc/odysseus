"""A record of every task that can be read afterwards: each model call, each tool call, and how it ended.

The journal (journal.py) records what happened as lines in a file. That is enough to
audit one task and poor for reading many: there is no way to see a whole conversation,
compare tasks, or find the ones that went badly. This sends the same events to Langfuse,
a trace store with a viewer, so that real use can be read and each failure turned into a
test (the book's chapter on a world that does not hold still).

It is off unless LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set. Nothing here is
needed for Odysseus to work, and no failure here may break a task.

What leaves the machine when it is on: the owner's messages, the model's replies, and
what tools returned, which includes the text of mail the model read. That is a copy of
private content held by one more company, or on the owner's own server if Langfuse is
self-hosted. Two things are removed before anything is sent:

  secrets    every setting that is a key or token, wherever it appears, and anything shaped
             like a card number or a model key
  contents   what the mail, calendar and app tools returned. Each such text is replaced by a
             note of its length, so a trace shows that mail was read, how much, and what
             happened next, and not the mail itself. LANGFUSE_FULL_CONTENT=1 keeps the text.

The owner's own messages and the model's replies are sent, because reading them is the
point. A reply that quotes an email therefore carries that much of it.

The model and tool calls are captured by the instrumentation Langfuse recommends for the
Claude Agent SDK (openinference). What is added here is the task around them, the
conversation it belongs to, and scores computed by code: how it ended, what it cost, how
many steps, and what the gate did.
"""
from __future__ import annotations

import json
import re
import threading
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterator

_SHAPES = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{8,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|(?i:\bBearer\s+[A-Za-z0-9._~+/=-]{12,})"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|\b(?:\d[ -]?){13,16}\b"
    r"|\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"
)
REDACTED = "[removed]"


def scrub(text: str, secrets: tuple[str, ...]) -> str:
    for s in secrets:
        if s and s in text:
            text = text.replace(s, REDACTED)
    return _SHAPES.sub(REDACTED, text)


def _map_usage(usage: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(usage, dict) or not usage:
        return None
    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or usage.get("input") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or usage.get("output") or 0)
    cached = int(usage.get("cache_read_input_tokens") or usage.get("input_cached_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or usage.get("input_cache_creation") or 0)
    mapped: dict[str, int] = {"input": inp, "output": out}
    if cached:
        mapped["input_cached_tokens"] = cached
    if cache_write:
        mapped["input_cache_creation"] = cache_write
    mapped["total"] = int(usage.get("total") or (inp + out + cached + cache_write))
    return mapped


class _Observation:
    """Safe child-span wrapper (generation or tool); no-op when tracing is off and never raises."""

    def __init__(self, span: Any = None, clean_payload: Any = None):
        self._span = span
        self._clean_payload = clean_payload or (lambda v, limit=4000: str(v)[:limit])

    def finish(
        self,
        *,
        output: Any = None,
        model: str | None = None,
        usage: dict[str, Any] | None = None,
        cost_usd: float | None = None,
        completion_start_time: Any = None,
        level: str | None = None,
        is_error: bool = False,
        status_message: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._span is None:
            return
        kwargs: dict[str, Any] = {}
        if output is not None:
            kwargs["output"] = self._clean_payload(output, limit=8000)
        if model:
            kwargs["model"] = model
        mapped_usage = _map_usage(usage)
        if mapped_usage is not None:
            kwargs["usage_details"] = mapped_usage
        if cost_usd is not None:
            kwargs["cost_details"] = {"total": round(float(cost_usd), 6)}
        if completion_start_time is not None:
            kwargs["completion_start_time"] = completion_start_time
        eff_level = level or ("ERROR" if is_error else None)
        if eff_level:
            kwargs["level"] = eff_level
        if status_message is not None:
            kwargs["status_message"] = self._clean_payload(status_message, limit=400)
        if metadata:
            kwargs["metadata"] = metadata
        if not kwargs:
            return
        try:
            self._span.update(**kwargs)
        except Exception:
            pass


class _Task:
    """One task being traced. Every method is safe to call when tracing is off."""

    def __init__(self, client: Any = None, span: Any = None, clean: Any = None):
        self._client, self._span, self._clean = client, span, clean or (lambda t: t)

    def end(self, output: str, **scores: Any) -> None:
        if self._client is None:
            return
        try:
            self._span.update(output=self._clean(output)[:8000])
            for name, value in scores.items():
                if value is None:
                    continue
                kind = "CATEGORICAL" if isinstance(value, str) else "BOOLEAN" if isinstance(value, bool) else "NUMERIC"
                self._client.score_current_trace(name=name, value=(1 if value else 0) if isinstance(value, bool) else value, data_type=kind)
        except Exception:
            pass     # a trace that cannot be written must never end a task


class Tracing:
    def __init__(self, public_key: str = "", secret_key: str = "", base_url: str = "", secrets: tuple[str, ...] = (), environment: str = "live",
                 full_content: bool = False):
        self.on = False
        self._client = None
        self._full = full_content
        self._lock = threading.Lock()
        self._private: deque[tuple[str, ...]] = deque(maxlen=800)     # recent texts read from the accounts, in each form they may appear
        self._secrets = tuple(s for s in (*secrets, secret_key, public_key) if s and len(s) >= 6)
        if not (public_key and secret_key):
            return
        try:
            from langfuse import Langfuse
            from openinference.instrumentation.claude_agent_sdk import ClaudeAgentSDKInstrumentor
            self._client = Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url or None, environment=environment,
                                    mask_otel_spans=self._mask)
            ClaudeAgentSDKInstrumentor().instrument()
            self.on = True
        except Exception as e:      # missing packages or a bad setting: run without tracing and say so once
            print(f"odysseus tracing off: {type(e).__name__}: {str(e)[:200]}", flush=True)
            self._client = None

    def hide(self, text: str) -> None:
        """Called with each thing read from the owner's accounts. From now on it is kept out of what is sent."""
        if self._full or len(text) < 40:
            return
        once = json.dumps(text, ensure_ascii=False)[1:-1]            # as it appears inside a JSON string
        twice = json.dumps(once, ensure_ascii=False)[1:-1]           # and inside JSON that is itself inside a JSON string
        ascii_once = json.dumps(text)[1:-1]
        entry = (f"[{len(text)} characters read from the owner's accounts; not recorded]",
                 *dict.fromkeys((text, once, twice, ascii_once, json.dumps(ascii_once)[1:-1])))
        with self._lock:
            self._private.append(entry)

    def clean(self, text: str) -> str:
        with self._lock:
            snapshot = tuple(self._private)
        for note, *forms in snapshot:
            for form in forms:
                if form in text:
                    text = text.replace(form, note)
        return scrub(text, self._secrets)

    def _mask(self, *, params: Any) -> Any:
        """Called on every batch before it is sent. Removes secrets from every text value of every span."""
        from langfuse import MaskOtelSpansResult, OtelSpanPatch
        patches = {}
        for ident, span in params.spans.items():
            changed = {}
            for key, value in (span.attributes or {}).items():
                if isinstance(value, str):
                    clean = self.clean(value)
                    if clean != value:
                        changed[key] = clean
            if changed:
                patches[ident] = OtelSpanPatch(set_attributes=changed)
        return MaskOtelSpansResult(span_patches=patches) if patches else None

    def check(self) -> bool:
        try:
            return bool(self._client and self._client.auth_check())
        except Exception:
            return False

    def _clean_payload(self, val: Any, limit: int = 4000) -> str:
        """Serialize a span payload, scrub secrets and private account contents, and cap length."""
        if isinstance(val, str):
            text = val
        else:
            try:
                text = json.dumps(val, ensure_ascii=False)
            except Exception:
                text = str(val)
        return self.clean(text)[:limit]

    @contextmanager
    def generation(
        self,
        name: str,
        *,
        model: str = "",
        input: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[_Observation]:
        """Wrap one LLM call as a child generation span under the active trace."""
        if not self.on or self._client is None:
            yield _Observation()
            return
        try:
            cm = self._client.start_as_current_observation(
                name=name,
                as_type="generation",
                model=model or None,
                input=self._clean_payload(input) if input is not None else None,
                metadata=metadata or None,
            )
            span = cm.__enter__()
        except Exception:
            yield _Observation()
            return
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield _Observation(span, self._clean_payload)
        except BaseException as exc:
            exc_info = (type(exc), exc, exc.__traceback__)
            raise
        finally:
            try:
                cm.__exit__(*exc_info)
            except Exception:
                pass

    @contextmanager
    def tool(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[_Observation]:
        """Wrap one tool call as a child tool span under the active trace."""
        if not self.on or self._client is None:
            yield _Observation()
            return
        try:
            cm = self._client.start_as_current_observation(
                name=name,
                as_type="tool",
                input=self._clean_payload(input) if input is not None else None,
                metadata=metadata or None,
            )
            span = cm.__enter__()
        except Exception:
            yield _Observation()
            return
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield _Observation(span, self._clean_payload)
        except BaseException as exc:
            exc_info = (type(exc), exc, exc.__traceback__)
            raise
        finally:
            try:
                cm.__exit__(*exc_info)
            except Exception:
                pass

    @contextmanager
    def task(self, text: str, session: str = "", tags: tuple[str, ...] = (), user: str = "owner") -> Iterator[_Task]:
        """Wrap one task. The model and tool calls made inside it appear beneath it in the trace."""
        if not self.on:
            yield _Task()
            return
        try:
            from langfuse import propagate_attributes
            outer = self._client.start_as_current_observation(name="task", as_type="agent", input=self.clean(text)[:8000])
            attrs = propagate_attributes(user_id=user or "owner", session_id=session or None, tags=list(tags) or None, trace_name="task")
            span = outer.__enter__()
            try:
                attrs.__enter__()
            except Exception:
                try:
                    outer.__exit__(None, None, None)
                except Exception:
                    pass
                raise
        except Exception:
            yield _Task()
            return
        try:
            yield _Task(self._client, span, self.clean)
        finally:
            try:
                attrs.__exit__(None, None, None)
            except Exception:
                pass
            try:
                outer.__exit__(None, None, None)
            except Exception:
                pass

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.flush()
                self._client.shutdown()
            except Exception:
                pass
