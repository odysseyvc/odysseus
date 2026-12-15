"""Interactive clarify primitive and deadlock-free messaging reply state machine."""
from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable

from ..redact import redact_secrets
from .registry import READ, CapabilityRegistry, CapabilitySpec


class ClarifyResolutionKind(str, Enum):
    RESOLVED = "resolved"
    REJECTED_SELECTION = "rejected_selection"
    REJECTED_PROSE = "rejected_prose"


@dataclass(frozen=True)
class ClarifyQuestion:
    question: str
    options: list[str] = field(default_factory=list)
    multi_select: bool = False
    recommended_index: int | None = None


@dataclass(frozen=True)
class ClarifyRequest:
    id: str
    questions: list[ClarifyQuestion]

    @classmethod
    def build(cls, raw_questions: list[dict[str, Any]]) -> "ClarifyRequest":
        if not isinstance(raw_questions, list) or not (1 <= len(raw_questions) <= 5):
            raise ValueError("ClarifyRequest requires 1 to 5 questions.")
        qs: list[ClarifyQuestion] = []
        for item in raw_questions:
            if not isinstance(item, dict):
                raise ValueError("Each question must be an object.")
            q_text = redact_secrets(str(item.get("question") or "").strip())
            if not q_text:
                raise ValueError("Question text cannot be empty.")
            opts = [redact_secrets(str(o).strip()) for o in (item.get("options") or []) if str(o).strip()]
            rec_idx: int | None = None
            cleaned_opts: list[str] = []
            for idx, opt in enumerate(opts):
                if opt.startswith("(Recommended)"):
                    rec_idx = idx
                    opt = opt[len("(Recommended)"):].strip()
                elif "(Recommended)" in opt:
                    rec_idx = idx
                    opt = opt.replace("(Recommended)", "").strip()
                cleaned_opts.append(opt)
            if item.get("recommended_index") is not None:
                try:
                    rec_idx = int(item["recommended_index"])
                except (TypeError, ValueError):
                    pass
            qs.append(ClarifyQuestion(
                question=q_text,
                options=cleaned_opts,
                multi_select=bool(item.get("multi_select")),
                recommended_index=rec_idx,
            ))
        return cls(id="clr_" + secrets.token_hex(4), questions=qs)


class ClarifyStateMachine:
    """Renders 1-5 structured questions and resolves numeric, label, skip, or free-prose replies."""

    def __init__(self) -> None:
        self._active: ClarifyRequest | None = None
        self._answers: dict[int, Any] = {}
        self._idx: int = 0

    @property
    def active(self) -> ClarifyRequest | None:
        return self._active

    def start(self, request: ClarifyRequest) -> str:
        self._active = request
        self._answers = {}
        self._idx = 0
        lines: list[str] = []
        for qi, q in enumerate(request.questions, start=1):
            prefix = f"{qi}. " if len(request.questions) > 1 else ""
            lines.append(f"{prefix}{q.question}")
            for oi, opt in enumerate(q.options, start=1):
                tag = " (Recommended)" if q.recommended_index == oi - 1 else ""
                lines.append(f"  {oi}) {opt}{tag}")
            if q.options:
                hint = "Reply with numbers (e.g. 1,3)" if q.multi_select else "Reply with a number"
                lines.append(f"  ({hint}, option name, or 'skip')")
        return "\n".join(lines)

    def _finish_or_advance(self, req: ClarifyRequest, answer: Any) -> tuple[ClarifyResolutionKind, dict[str, Any] | str]:
        self._answers[self._idx] = answer
        self._idx += 1
        if self._idx < len(req.questions):
            nq = req.questions[self._idx]
            return (
                ClarifyResolutionKind.REJECTED_SELECTION,
                f"Got it ({self._idx}/{len(req.questions)}). Question {self._idx + 1}: {nq.question}",
            )
        answers = dict(self._answers)
        self._active = None
        self._answers = {}
        self._idx = 0
        return ClarifyResolutionKind.RESOLVED, {"id": req.id, "skipped": False, "answers": answers}

    def handle_reply(self, text: str) -> tuple[ClarifyResolutionKind, dict[str, Any] | str]:
        if self._active is None:
            return ClarifyResolutionKind.REJECTED_PROSE, str(text or "")
        req = self._active
        raw = str(text or "").strip()
        low = raw.lower()
        if not raw:
            return ClarifyResolutionKind.REJECTED_SELECTION, "Please choose an option number or say 'skip'."
        if low in ("skip", "/skip"):
            answers = dict(self._answers)
            self._active = None
            self._answers = {}
            self._idx = 0
            return ClarifyResolutionKind.RESOLVED, {"id": req.id, "skipped": True, "answers": answers}

        q = req.questions[self._idx]
        if not q.options:
            return self._finish_or_advance(req, raw)

        # Numeric index or multi-select indices ("1" or "1, 3")
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
        if tokens and all(t.isdigit() for t in tokens):
            indices = [int(t) for t in tokens]
            if any(i < 1 or i > len(q.options) for i in indices):
                return (
                    ClarifyResolutionKind.REJECTED_SELECTION,
                    f"Please pick a number between 1 and {len(q.options)}, or reply normally to cancel.",
                )
            if len(indices) > 1 and not q.multi_select:
                return (
                    ClarifyResolutionKind.REJECTED_SELECTION,
                    "Please pick a single option number, or say 'skip'.",
                )
            picked = [q.options[i - 1] for i in dict.fromkeys(indices)]
            return self._finish_or_advance(req, picked if q.multi_select else picked[0])

        # Exact case-insensitive label match
        for opt in q.options:
            if low == opt.lower():
                return self._finish_or_advance(req, [opt] if q.multi_select else opt)

        # Free prose while an option prompt is pending auto-cancels clarify so chat never deadlocks
        self._active = None
        self._answers = {}
        self._idx = 0
        return ClarifyResolutionKind.REJECTED_PROSE, raw


class ClarifyBroker:
    """Async bridge letting the `clarify` tool ask structured questions in chat and resolve replies cleanly."""

    def __init__(self, *, timeout_s: float = 300.0) -> None:
        self._sm = ClarifyStateMachine()
        self._waiter: asyncio.Future[dict[str, Any]] | None = None
        self._send: Callable[[str], Awaitable[None]] | None = None
        self._timeout_s = max(5.0, float(timeout_s))

    @property
    def pending(self) -> bool:
        return self._sm.active is not None and self._waiter is not None and not self._waiter.done()

    def set_sender(self, send_cb: Callable[[str], Awaitable[None]] | None) -> None:
        self._send = send_cb

    def cancel(self, reason: str = "stopped") -> None:
        self._sm._active = None
        w = self._waiter
        if w is not None and not w.done():
            w.set_result({"status": "cancelled", "reason": reason})

    def take_reply(self, text: str) -> tuple[ClarifyResolutionKind, str]:
        kind, payload = self._sm.handle_reply(text)
        w = self._waiter
        if kind == ClarifyResolutionKind.RESOLVED:
            if w is not None and not w.done():
                w.set_result({"status": "resolved", "payload": payload})
            return kind, ""
        if kind == ClarifyResolutionKind.REJECTED_SELECTION:
            return kind, str(payload)
        if w is not None and not w.done():
            w.set_result({"status": "cancelled", "reason": "prose", "prose": str(payload)})
        return kind, str(payload)

    async def ask(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._send is None:
            return {"content": [{"type": "text", "text": "Clarify is unavailable in unattended/background mode. Ask the owner in your reply instead."}]}
        try:
            req = ClarifyRequest.build(args.get("questions") or [])
        except ValueError as exc:
            return {"content": [{"type": "text", "text": f"Invalid clarify payload: {exc}"}], "is_error": True}
        rendered = self._sm.start(req)
        self._waiter = asyncio.get_running_loop().create_future()
        try:
            await self._send(rendered)
            res = await asyncio.wait_for(self._waiter, timeout=self._timeout_s)
        except asyncio.TimeoutError:
            self.cancel("timeout")
            return {"content": [{"type": "text", "text": "The owner did not respond to the clarification question in time."}]}
        except asyncio.CancelledError:
            self.cancel("cancelled")
            raise
        finally:
            self._waiter = None
        if res.get("status") == "resolved":
            return {"content": [{"type": "text", "text": json.dumps(res.get("payload") or {}, ensure_ascii=False)}]}
        if res.get("reason") == "prose":
            return {"content": [{"type": "text", "text": "The owner bypassed clarification with a new message. Continue from their latest message."}]}
        return {"content": [{"type": "text", "text": f"Clarification ended ({res.get('reason') or 'cancelled'})."}]}

    def register_into(self, registry: CapabilityRegistry) -> None:
        registry.register(CapabilitySpec(
            name="clarify",
            description=(
                "Ask the owner 1-5 quick structured clarifying questions with numbered options before proceeding on "
                "an ambiguous request. Only use when genuinely blocked on a missing preference; never use in background mode."
            ),
            schema={
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {"type": "string"},
                                "options": {"type": "array", "items": {"type": "string"}},
                                "multi_select": {"type": "boolean"},
                            },
                            "required": ["question"],
                        },
                    },
                },
                "required": ["questions"],
            },
            handler=self.ask,
            risk=READ,
        ))
