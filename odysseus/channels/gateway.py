"""Unified Channel Gateway Protocol & Router.

Unifies message deduplication, rate limiting, button-vs-text approval fallback, and event
dispatch across all messaging transports (Telegram, WhatsApp, Vobiz, iMessage/Linq, Web PWA,
and future Slack/Mobile adapters) behind ONE clean `ChannelAdapter` protocol.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

from ..journal import Journal


class ChannelAdapter(Protocol):
    name: str
    supports_buttons: bool
    supports_files: bool

    async def send(self, text: str) -> None: ...
    async def draft(self, draft_id: int, text: str) -> None: ...
    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None: ...


@dataclass(frozen=True)
class InboundEvent:
    channel: str
    message_id: str
    user_id: int
    text: str
    chat: Any
    chat_id: int | None = None
    addressed: bool = True
    guest_name: str = ""
    timestamp: float = 0.0


class ChannelRouter:
    """Shared inbound router with bounded deduplication, per-user rate limiting, and dispatch."""

    def __init__(
        self,
        handler: Any,
        journal: Journal,
        *,
        dedup_size: int = 1000,
        rate_limit_per_min: int = 60,
        clock: Callable[[], float] = time.time,
    ):
        self._handler = handler
        self._journal = journal
        self._seen: deque[str] = deque(maxlen=max(100, int(dedup_size)))
        self._rate_limit = max(1, int(rate_limit_per_min))
        self._hits: dict[tuple[str, int], list[float]] = {}
        self._clock = clock

    def is_duplicate(self, channel: str, message_id: str) -> bool:
        if not message_id:
            return False
        key = f"{channel}:{message_id}"
        if key in self._seen:
            return True
        self._seen.append(key)
        return False

    def allow_rate(self, channel: str, user_id: int) -> bool:
        now = self._clock()
        k = (channel, int(user_id))
        recent = [t for t in self._hits.get(k, []) if now - t < 60.0]
        if len(recent) >= self._rate_limit:
            self._hits[k] = recent
            return False
        recent.append(now)
        self._hits[k] = recent
        return True

    async def route(self, event: InboundEvent) -> str:
        """Route one normalized inbound event. Returns: ok | duplicate | rate_limited | empty."""
        text = (event.text or "").strip()
        if not text:
            return "empty"
        if self.is_duplicate(event.channel, event.message_id):
            return "duplicate"
        if not self.allow_rate(event.channel, event.user_id):
            self._journal.write("channel", channel=event.channel, outcome="rate_limited", user_id=event.user_id)
            return "rate_limited"
        if event.chat_id is not None and hasattr(self._handler, "handle_group"):
            await self._handler.handle_group(
                event.user_id, event.chat_id, text, event.chat,
                addressed=event.addressed, guest_name=event.guest_name,
            )
        else:
            await self._handler.handle(event.user_id, text, event.chat)
        return "ok"

    async def route_decision(self, channel: str, user_id: int, approval_id: str, approved: bool, thread: bool = False) -> str:
        self._journal.write("channel", channel=channel, outcome="decision", approved=approved, user_id=user_id)
        return await self._handler.handle_decision(user_id, approval_id, approved, thread=thread)
