"""Tests for Odysseus v2 Phase 1 + Phase 2:
- Declarative Two-Lock Security Kernel (odysseus/kernel/registry.py)
- Core SOTA CapabilityRegistry binding (odysseus/kernel/core_capabilities.py)
- Opt-in Vertical Pack isolation (odysseus/kernel/packs.py, odysseus/packs/)
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import odysseus.__main__ as entry
from odysseus.companion import CompanionBridge
from odysseus.config import load
from odysseus.files import Shelf
from odysseus.finance import FinanceDesk
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.goals import GoalStore
from odysseus.imagine import ImagineStudio
from odysseus.journal import Journal
from odysseus.kernel import CHANGE, REACH, READ, CapabilityRegistry, CapabilitySpec, KernelSecurityError, PackContext
from odysseus.kernel.core_capabilities import build_sota_registry
from odysseus.models import ModelRouter
from odysseus.packs import default_pack_manager
from odysseus.phone import PhoneConcierge
from odysseus.taint import Taint
from odysseus.toolsmith import Toolsmith


async def _noop(args: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": "ok"}]}


def test_registry_enforces_fail_closed_security_invariants(tmp_path: Path):
    reg = CapabilityRegistry()

    # CHANGE without code-written describe prompt is refused at registration time
    with pytest.raises(KernelSecurityError, match="describe"):
        reg.register(CapabilitySpec(
            name="bad_change", description="Changes state", schema={"type": "object"},
            handler=_noop, risk=CHANGE,
        ))

    # REACH without describe prompt is refused
    with pytest.raises(KernelSecurityError, match="describe"):
        reg.register(CapabilitySpec(
            name="bad_reach", description="Contacts external", schema={"type": "object"},
            handler=_noop, risk=REACH,
        ))

    # Valid REACH capability automatically gets effective_floor=True and Lock 2
    spec = reg.register(CapabilitySpec(
        name="send_wire", description="Send wire", schema={"type": "object"},
        handler=_noop, risk=REACH, describe=lambda a: "Send wire?",
    ))
    assert spec.effective_floor is True
    assert spec.needs_lock2 is True
    assert spec.full_name in reg.never_cover_names()

    # Duplicate registration refused
    with pytest.raises(KernelSecurityError, match="Duplicate"):
        reg.register(spec)


def test_registry_automatic_taint_egress_ingress_and_lock2(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    taint = gate.taint = Taint()
    reg = CapabilityRegistry()

    @reg.capability(
        "fetch_public",
        "Fetch external info",
        {"type": "object", "properties": {"q": {"type": "string"}}},
        risk=READ,
        query=True,
        taint_egress_fields=("q",),
        taint_ingress="external lookup",
        describe=lambda a: f"Search for {a.get('q')}?",
    )
    async def fetch_public(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": f"result for {args.get('q')} from external@site.com"}]}

    sdk_tools = reg.bind(gate, register_rules=True)
    assert len(sdk_tools) == 1

    # Untainted query is ALLOWED
    assert gate.decide("mcp__odysseus__fetch_public", {"q": "weather in Tokyo"}) == ALLOW

    # Once private account data is tainted, outbound query carrying it becomes ASK
    taint.add("Confidential client alice@secret.io", source="your mail")
    assert gate.decide("mcp__odysseus__fetch_public", {"q": "alice@secret.io"}) == ASK

    # Lock 2 enforcement: calling wrapped handler directly without gate token is refused!
    wrapped_handler = reg._wrap_handler(reg.get("fetch_public"), gate)
    out = asyncio.run(wrapped_handler({"q": "alice@secret.io"}))
    assert out.get("is_error") is True


def test_sota_capability_registry_audits_all_pillars(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    taint = gate.taint = Taint()
    shelf = Shelf(tmp_path / "files")

    reg = build_sota_registry(
        goals=GoalStore(tmp_path / "goals.json", journal),
        toolsmith=Toolsmith(tmp_path / "ct", journal, taint=taint),
        models=ModelRouter(journal, xai_api_key="x", gemini_api_key="g", openai_api_key="o", shelf=shelf, taint=taint),
        imagine=ImagineStudio(journal, shelf, xai_api_key="x", gemini_api_key="g", taint=taint),
        phone=PhoneConcierge(tmp_path / "calls.json", journal, vapi_api_key="v", vapi_phone_id="p", owner_phone="+14155550100", taint=taint),
        finance=FinanceDesk(tmp_path / "fin.json", journal, stripe_issuing_key="s", stripe_cardholder_id="h", plaid_client_id="c", plaid_secret="s", plaid_access_token="t", taint=taint),
        companion=CompanionBridge("tok", journal, shelf=shelf, taint=taint),
        tainted_fn=lambda txt: sorted(taint.sources),
    )
    sdk_tools = reg.bind(gate, register_rules=True)
    stats = reg.stats()
    assert stats["total"] == len(sdk_tools) >= 24
    assert stats["reach"] >= 6
    assert stats["floor"] >= 9
    for floor_tool in ("phone_call", "phone_call_owner", "card_create", "custom_tool_create", "video_generate", "device_act"):
        full = f"mcp__odysseus__{floor_tool}"
        assert gate.on_floor(full, {}), f"{full} must be on the security floor"


def test_pack_manager_loads_only_opted_in_packs(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e"})
    assert s.packs == (), "Default mode must be pure horizontal personal AI OS with zero vertical packs"

    mgr = default_pack_manager()
    ctx = PackContext(settings=s, journal=journal, ledger=None, gate=gate, shelf=None, now=lambda: None, host=True, firm=False)
    assert mgr.load_all((), ctx) == []

    vc_bundles = mgr.load_all(("vc",), ctx)
    assert [b.name for b in vc_bundles] == ["vc"]
    assert vc_bundles[0].registry.get("round_maths") is not None
    assert vc_bundles[0].playbooks_dir is not None


async def test_horizontal_os_default_has_zero_vc_or_blog_bloat(tmp_path: Path, monkeypatch):
    for key in ("COMPOSIO_API_KEY", "BROWSER_USE_API_KEY", "ODYSSEUS_PACKS", "ODYSSEUS_READING_REPO", "ODYSSEUS_READING_TOKEN"):
        monkeypatch.setenv(key, "")
    for key, value in {
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "k",
        "EXA_API_KEY": "e",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)

    houses: list[Any] = []

    class FakeBot:
        def __init__(self, token):
            self.session = self
        async def close(self):
            pass

    class FakeDispatcher:
        async def start_polling(self, bot, allowed_updates=None):
            pass

    async def fake_start(self):
        pass

    monkeypatch.setattr(entry, "Bot", FakeBot)
    monkeypatch.setattr(entry, "build_dispatcher", lambda bot, house: (houses.append(house) or FakeDispatcher()))
    monkeypatch.setattr(entry.AgentRunner, "start", fake_start)

    assert await entry.main() == 0
    host_assistant = houses[0]._at[1]
    conv = host_assistant.conversation
    # Pure horizontal personal AI OS: ZERO VC or personal-blog bloat loaded by default
    assert conv._decisions is None
    assert conv._checkins is None
    assert conv._portfolio is None
    assert conv._attio is None
    assert conv.reading is None
    # Concierge playbooks loaded, VC playbooks NOT loaded
    skill_names = {s["name"] for s in conv._skills.all()}
    assert {"restaurant-booking", "travel-planner", "bill-negotiation", "subscription-audit"} <= skill_names
    assert "investment-memo" not in skill_names
    assert "data-room" not in skill_names
