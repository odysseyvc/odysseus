"""Session-ID turn lease serialization with pending-waiter eviction safety and mid-turn rebinding."""
from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass


class TurnLeaseTimeoutError(TimeoutError):
    """Raised when a session turn lease cannot be acquired within timeout."""


@dataclass(frozen=True)
class LeaseToken:
    session_id: str
    token_id: str


@dataclass
class _LeaseEntry:
    lock: asyncio.Lock
    owner_token: str | None = None
    pending_acquires: int = 0


class SessionTurnLeaseRegistry:
    """Serializes active turns per `session_id` across WhatsApp, Telegram, and deferred approvals."""

    def __init__(self) -> None:
        self._entries: dict[str, _LeaseEntry] = {}

    def _evict_idle(self) -> None:
        stale = [
            sid
            for sid, ent in list(self._entries.items())
            if not ent.lock.locked() and ent.pending_acquires == 0 and ent.owner_token is None
        ]
        for sid in stale:
            self._entries.pop(sid, None)

    async def acquire(self, session_id: str, *, timeout_s: float = 5.0) -> LeaseToken:
        sid = str(session_id or "default")
        self._evict_idle()
        ent = self._entries.setdefault(sid, _LeaseEntry(lock=asyncio.Lock()))
        ent.pending_acquires += 1
        try:
            await asyncio.wait_for(ent.lock.acquire(), timeout=max(0.01, float(timeout_s)))
        except asyncio.TimeoutError as exc:
            raise TurnLeaseTimeoutError(f"Session lease busy for {sid!r}") from exc
        finally:
            ent.pending_acquires = max(0, ent.pending_acquires - 1)
        tok = secrets.token_hex(6)
        ent.owner_token = tok
        return LeaseToken(session_id=sid, token_id=tok)

    def rebind(self, token: LeaseToken, new_session_id: str) -> LeaseToken:
        """Atomically move an active lease entry when a session ID rotates mid-turn."""
        new_sid = str(new_session_id or "default")
        if new_sid == token.session_id:
            return token
        old_ent = self._entries.get(token.session_id)
        if old_ent is None or old_ent.owner_token != token.token_id:
            return token
        # Only rebind if destination is unowned; transfer lock & owner token cleanly
        dest = self._entries.get(new_sid)
        if dest is not None and (dest.lock.locked() or dest.pending_acquires > 0):
            return token
        self._entries.pop(token.session_id, None)
        self._entries[new_sid] = old_ent
        return LeaseToken(session_id=new_sid, token_id=token.token_id)

    def release(self, token: LeaseToken) -> None:
        ent = self._entries.get(token.session_id)
        if ent is None or ent.owner_token != token.token_id:
            return
        ent.owner_token = None
        if ent.lock.locked():
            ent.lock.release()
        self._evict_idle()
