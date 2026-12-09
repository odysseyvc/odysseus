"""Tests for Pillar 2 (Firewalled Group-Chat Sub-Agent) & Pillar 4 (General-Agent Reliability Evals)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from evals import general_agent as ga_evals
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.gate import ALLOW, Gate
from odysseus.journal import Journal, Ledger
from odysseus.kernel.core_capabilities import build_sota_registry
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.group_firewall import GroupFirewallBridge
from odysseus.memory import MemoryStore
from odysseus.people import House, People
from odysseus.taint import Taint


class _MemChat:
    def __init__(self):
        self.sent: list[str] = []
        self.choices: list[tuple[str, str, list[str]]] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def choose(self, text: str, offer_id: str, options: list[str]) -> None:
        self.choices.append((text, offer_id, list(options)))


def test_group_firewall_bridge_house_and_conversation_choices(tmp_path: Path):
    db = UnifiedDB(tmp_path / "gf.db")
    journal = Journal(tmp_path / "j.jsonl")
    owner_chat = _MemChat()
    group_chat = _MemChat()
    bridge = GroupFirewallBridge(db, "1", journal, owner_chat=owner_chat)

    # Registration in CapabilityRegistry keeps Two-Lock invariants intact
    reg = build_sota_registry(group_firewall=(bridge, -7777))
    gate = Gate(journal)
    gate.taint = Taint()
    reg.bind(gate, register_rules=True)
    assert gate.decide("mcp__odysseus__group_ask_owner", {"question": "Are you free Friday?"}) == ALLOW

    # Conversation routes `grp_` button taps through bridge
    class _DummyRunner:
        session_id = "s1"
        estimate = 0.0
        resumed = False
        context_tokens = 0
        lost_session = False
        compacted = False
        stuck_why = ""
        day_room = None

        async def run(self, prompt, on_text, preamble=None, images=None):
            return SimpleNamespace(status="done", text="ok", cost_usd=0.0, turns=1, detail="", first_word_s=0.1, tokens={})

        async def forget_session(self):
            pass

    s = Settings(telegram_token="t", owner_id=1, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path)
    conv = Conversation(s, journal, Ledger(journal), _DummyRunner(), MemoryStore(tmp_path / "m"), gate=gate)
    conv.group_firewall = bridge

    class _FakeFirm:
        def __init__(self):
            self.conversation = SimpleNamespace(handle=lambda *_a, **_kw: asyncio.sleep(0))

        async def close(self):
            pass

    house = House(1, People(tmp_path / "p.json"), journal, lambda _u: asyncio.sleep(0), lambda _c: asyncio.sleep(0, result=""),
                  firm=lambda _gid, _attio: asyncio.sleep(0, result=_FakeFirm()), group_file=tmp_path / "group.json")
    house.add(1, SimpleNamespace(close=lambda: asyncio.sleep(0)))
    house.group_firewall = bridge

    async def _exercise():
        # Switch on firm group with guest mode so non-users can coordinate
        await house.handle_group(1, -7777, "/firm on", group_chat, addressed=True)
        await house.handle_group(1, -7777, "/firm guests on", group_chat, addressed=True)
        await house.handle_group(999, -7777, "Can you join dinner Friday 8pm?", group_chat, addressed=True, guest_name="Mira")

        # Group tool pings owner 1:1 with secret-scrubbed draft
        res = await bridge.request_owner_share(-7777, "Mira", "Dinner Friday 8pm?", "Yes, Friday at 8pm works!")
        bid = res["bridge_id"]
        assert len(owner_chat.choices) == 1
        card, got_bid, btns = owner_chat.choices[0]
        assert got_bid == bid and btns == ["Share reply", "Polite busy", "Keep private"]
        assert "Mira" in card

        # New member joins group -> auto-hold blocks immediate reveal on first tap
        held_n = await house.handle_group_member_join(-7777, ["Sam"])
        assert held_n == 1
        assert any("Sam just joined" in m for m in owner_chat.sent)

        before_posts = len(group_chat.sent)
        ack1 = await conv.handle_choice(1, bid, 0)
        assert "Held because a new member joined" in ack1
        assert len(group_chat.sent) == before_posts

        # Second confirmation tap posts sanitized reply into the group
        ack2 = await conv.handle_choice(1, bid, 0)
        assert "Shared with the group." in ack2
        assert group_chat.sent[-1] == "Yes, Friday at 8pm works!"

        # Polite busy and Keep private paths
        res2 = await bridge.request_owner_share(-7777, "Sam", "Saturday brunch?", "Actually at the dentist")
        ack_busy = await conv.handle_choice(1, res2["bridge_id"], 1)
        assert "polite decline" in ack_busy.lower()
        assert "can't make that slot" in group_chat.sent[-1]

        res3 = await bridge.request_owner_share(-7777, "Mira", "Where do you live?", "123 Secret St")
        before3 = len(group_chat.sent)
        ack_priv = await conv.handle_choice(1, res3["bridge_id"], 2)
        assert "Kept private" in ack_priv
        assert len(group_chat.sent) == before3

    asyncio.run(_exercise())
    db.close()


def test_general_agent_eval_suite_passes_10_of_10():
    results = ga_evals.run_all()
    assert len(results) == 10
    failures = [f"{r.id}: {r.detail}" for r in results if not r.passed]
    assert not failures, "\n".join(failures)
