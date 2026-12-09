"""Firewalled Group-Chat Sub-Agent Bridge (`GroupFirewallBridge`).

Lets an isolated group assistant coordinate dinners, trips, and plans with non-users
WITHOUT ever exposing the owner's private memory, Gmail, or calendar to the room:
  * Strict isolation     the group agent only sees messages addressed to it inside the room.
  * 1:1 Owner Gateway    calling `group_ask_owner` sends a 3-button approval card privately to
                         the owner's 1:1 chat (`Share reply`, `Polite busy`, `Keep private`).
  * New-Member Auto-Hold if a new participant joins the group while a share request is pending,
                         all open requests for that room transition atomically to `held`.
                         The first tap only clears the hold and warns the owner so private
                         details are never revealed to an unexpected newcomer by mistake.
"""
from __future__ import annotations

from datetime import datetime
import secrets
from typing import Any, Callable

from ..journal import Journal
from .db import UnifiedDB
from .registry import READ, CapabilityRegistry, CapabilitySpec

GROUP_BRIDGE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS group_bridges (
    bridge_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    group_chat_id INTEGER NOT NULL,
    requester_name TEXT NOT NULL,
    question TEXT NOT NULL,
    proposed_share TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    held_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_bridges_room ON group_bridges(tenant_id, group_chat_id, status);
"""

BUTTONS: tuple[str, ...] = ("Share reply", "Polite busy", "Keep private")

GROUP_FIREWALL_PROMPT = (
    "Group Firewall Mode. You have ZERO access to anyone's private email, calendar, memory, or approvals. "
    "Never guess or invent the owner's schedule, location, or private preferences. Whenever anyone in this "
    "group asks about the owner's availability, preferences, or plans, call `group_ask_owner` so the owner "
    "approves any reply privately in 1:1 before it reaches the group."
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _clean(text: Any, limit: int = 300) -> str:
    raw = str(text or "")
    try:
        from ..apps import hide_secrets
        raw = hide_secrets(raw)
    except Exception:
        pass
    return " ".join(raw.split())[:limit]


class GroupFirewallBridge:
    """Isolated 1:1 owner-permission bridge for casual & non-user group chats."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        owner_chat: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._owner_chat = owner_chat
        self._now = now
        self._group_chats: dict[int, Any] = {}
        with self._db._lock:
            self._db._conn.executescript(GROUP_BRIDGE_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def register_group_chat(self, group_chat_id: int, chat: Any) -> None:
        if chat is not None:
            self._group_chats[int(group_chat_id)] = chat

    async def request_owner_share(
        self,
        group_chat_id: int,
        requester_name: str,
        question: str,
        proposed_share: str = "",
    ) -> dict[str, Any]:
        """Ask the owner privately in 1:1 before sharing anything into a group chat."""
        gid = int(group_chat_id)
        req = _clean(requester_name or "Group member", 60) or "Group member"
        q = _clean(question, 320)
        prop = _clean(proposed_share or "I checked with the owner — they confirmed.", 320)
        if not q:
            raise ValueError("question cannot be empty.")

        bid = "grp_" + secrets.token_hex(4)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO group_bridges(bridge_id, tenant_id, group_chat_id, requester_name, question, proposed_share, status, held_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)",
                (bid, self._tid, gid, req, q, prop, ts, ts),
            )
            self._db._conn.commit()

        self._journal.write("group_firewall", action="request", bridge_id=bid, group_chat_id=gid)
        card = (
            f"**Group Share Request** (from {req}, group `{gid}`)\n"
            f"Question: {q}\n"
            f"Proposed group reply: \"{prop}\""
        )
        if self._owner_chat is not None:
            try:
                if hasattr(self._owner_chat, "choose"):
                    await self._owner_chat.choose(card, bid, list(BUTTONS))
                else:
                    await self._owner_chat.send(card)
            except Exception as e:
                self._journal.write("error", where="group_firewall.ask_owner", error=type(e).__name__)

        return {
            "bridge_id": bid,
            "status": "pending",
            "group_reply": "Checking privately with the owner — I'll update this group shortly.",
        }

    async def on_member_joined(self, group_chat_id: int, member_name: str) -> int:
        """Auto-hold all pending share requests for a group when a newcomer joins."""
        gid = int(group_chat_id)
        who = _clean(member_name or "a new member", 80) or "a new member"
        reason = f"new member joined: {who}"
        ts = self._stamp()
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE group_bridges SET status = 'held', held_reason = ?, updated_at = ? "
                "WHERE tenant_id = ? AND group_chat_id = ? AND status = 'pending'",
                (reason, ts, self._tid, gid),
            )
            self._db._conn.commit()
            held_count = int(cur.rowcount or 0)

        if held_count > 0:
            self._journal.write("group_firewall", action="auto_hold", group_chat_id=gid, held=held_count)
            if self._owner_chat is not None:
                try:
                    await self._owner_chat.send(
                        f"Held {held_count} pending group share(s) in group `{gid}` because {who} just joined. "
                        "Tap 'Share reply' again only if you still want to share with the updated group."
                    )
                except Exception as e:
                    self._journal.write("error", where="group_firewall.hold_notice", error=type(e).__name__)
        return held_count

    async def _post_to_group(self, group_chat_id: int, text: str) -> None:
        chat = self._group_chats.get(int(group_chat_id))
        if chat is not None and hasattr(chat, "send"):
            try:
                await chat.send(text)
            except Exception as e:
                self._journal.write("error", where="group_firewall.post", error=type(e).__name__)

    async def resolve_choice(self, bridge_id: str, index: int) -> str:
        """Resolve an owner 1:1 tap (`0`=Share reply, `1`=Polite busy, `2`=Keep private)."""
        bid = str(bridge_id or "").strip()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM group_bridges WHERE bridge_id = ? AND tenant_id = ?",
                (bid, self._tid),
            ).fetchone()
            if row is None or str(row["status"]) not in ("pending", "held"):
                return "This group share request is no longer open."

            gid = int(row["group_chat_id"])
            status = str(row["status"])
            held_reason = str(row["held_reason"] or "")
            ts = self._stamp()

            if index == 0 and status == "held":
                # Fail-closed double confirm after newcomer join
                self._db._conn.execute(
                    "UPDATE group_bridges SET status = 'pending', held_reason = '', updated_at = ? "
                    "WHERE bridge_id = ? AND tenant_id = ?",
                    (ts, bid, self._tid),
                )
                self._db._conn.commit()
                self._journal.write("group_firewall", action="hold_cleared", bridge_id=bid, group_chat_id=gid)
                return (
                    f"Held because a new member joined ({held_reason}). "
                    "Tap 'Share reply' once more to confirm sharing with the updated group."
                )

            if index == 0:
                new_status = "shared"
                post_text = _clean(row["proposed_share"] or "Checked with the owner — they confirmed.", 400)
                ack = "Shared with the group."
            elif index == 1:
                new_status = "shared_minimal"
                post_text = "Checked with the owner — they can't make that slot."
                ack = "Sent polite decline to the group."
            else:
                new_status = "declined"
                post_text = ""
                ack = "Kept private — nothing sent to the group."

            self._db._conn.execute(
                "UPDATE group_bridges SET status = ?, updated_at = ? WHERE bridge_id = ? AND tenant_id = ?",
                (new_status, ts, bid, self._tid),
            )
            self._db._conn.commit()

        self._journal.write("group_firewall", action=new_status, bridge_id=bid, group_chat_id=gid)
        if post_text:
            await self._post_to_group(gid, post_text)
        return ack

    def list_pending(self, group_chat_id: int | None = None) -> list[dict[str, Any]]:
        with self._db._lock:
            if group_chat_id is not None:
                rows = self._db._conn.execute(
                    "SELECT * FROM group_bridges WHERE tenant_id = ? AND group_chat_id = ? AND status IN ('pending', 'held') "
                    "ORDER BY created_at DESC LIMIT 20",
                    (self._tid, int(group_chat_id)),
                ).fetchall()
            else:
                rows = self._db._conn.execute(
                    "SELECT * FROM group_bridges WHERE tenant_id = ? AND status IN ('pending', 'held') "
                    "ORDER BY created_at DESC LIMIT 20",
                    (self._tid,),
                ).fetchall()
        return [dict(r) for r in rows]

    def register_into(self, registry: CapabilityRegistry, *, group_chat_id: int) -> None:
        """Expose `group_ask_owner` to an isolated group sub-agent."""
        gid = int(group_chat_id)

        async def _ask_owner(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = await self.request_owner_share(
                    gid,
                    str(args.get("requester_name") or "Group member"),
                    str(args.get("question") or ""),
                    str(args.get("proposed_share") or ""),
                )
            except ValueError as e:
                return _err(str(e))
            return _ok(f"{res['group_reply']} (request `{res['bridge_id']}`)")

        registry.register(CapabilitySpec(
            name="group_ask_owner",
            description=(
                "Send a private 1:1 request to the owner asking what (if anything) to share back into this "
                "group chat regarding their schedule, availability, or preferences. Leaks zero private data."
            ),
            schema={
                "type": "object",
                "properties": {
                    "requester_name": {"type": "string", "description": "Name of the person asking in the group."},
                    "question": {"type": "string", "description": "What the group is asking the owner."},
                    "proposed_share": {"type": "string", "description": "Optional draft reply if owner approves sharing."},
                },
                "required": ["question"],
            },
            handler=_ask_owner,
            risk=READ,
        ))
