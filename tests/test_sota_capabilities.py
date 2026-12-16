"""Comprehensive tests for Sprints 1–3 SOTA capabilities:
- Sprint 1: Persistent Goal Engine (goals.py), Dynamic Toolsmith (toolsmith.py), versioned App Rollback (pages_out.py)
- Sprint 2: Multi-Model Frontier Router (models.py), Multimodal Creation Studio (imagine.py)
- Sprint 3: Live Phone Concierge (phone.py), Scoped Virtual Cards & Plaid (finance.py),
            Outbound Local Companion (companion.py), Safe Open Group Chats (people.py + whatsapp_group.py)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from odysseus.companion import CompanionBridge, DEVICE_ACT, DEVICE_SCREENSHOT, local_execute_action
from odysseus.config import load
from odysseus.files import Shelf
from odysseus.finance import CARD_CREATE, FinanceDesk
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.goals import GOAL_CREATE, GoalError, GoalStore
from odysseus.imagine import IMAGE_GENERATE, VIDEO_GENERATE, ImagineStudio
from odysseus.journal import Journal
from odysseus.models import ASK_GROK, ModelRouter
from odysseus.pages_out import Published, ROLLBACK
from odysseus.people import House, People
from odysseus.phone import PHONE_CALL, PhoneConcierge, normalize_e164, verify_twilio_signature
from odysseus.taint import Taint
from odysseus.toolsmith import TOOL_CREATE, TOOL_RUN, Toolsmith, ToolsmithError, inspect_code
from odysseus.whatsapp_group import WhatsAppGroups, chat_id_of


# --- Sprint 1: Persistent Goal Engine ------------------------------------------------------------

def test_goals_lifecycle_dependencies_and_wakes(tmp_path: Path):
    now_box = [datetime(2026, 12, 7, 10, 0)]
    journal = Journal(tmp_path / "journal.jsonl")
    woken_events: list[tuple[str, str]] = []

    async def on_wake(goal, reason):
        woken_events.append((goal["id"], reason))

    store = GoalStore(tmp_path / "goals.json", journal, now=lambda: now_box[0], on_wake=on_wake)
    g = store.create(
        "Plan Tokyo Trip",
        "Book flights and hotel under $3000",
        steps=[
            {"id": "s1", "title": "Compare flights"},
            {"id": "s2", "title": "Book hotel", "depends_on": ["s1"]},
        ],
        due_at="2026-12-20",
        max_usd=3000,
    )
    assert g["status"] == "active"
    assert len(g["steps"]) == 2

    # Dependency enforcement: s2 cannot complete before s1
    with pytest.raises(GoalError, match="depends on unfinished"):
        store.set_step(g["id"], "s2", "done")

    store.set_step(g["id"], "s1", "done", "Found ANA direct")
    store.update(g["id"], wait_kind="time", wake_at="2026-12-08T09:00", wait_detail="Check fare drop")
    assert store.get(g["id"])["status"] == "waiting"

    # Reload from disk (crash-safe atomic persistence)
    reloaded = GoalStore(tmp_path / "goals.json", journal, now=lambda: now_box[0])
    assert reloaded.get(g["id"])["status"] == "waiting"

    # Advance clock past wake_at
    now_box[0] = datetime(2026, 12, 8, 9, 5)
    due = store.check_due_wakes()
    assert len(due) == 1 and due[0][0]["id"] == g["id"]
    assert store.get(g["id"])["status"] == "active"

    # Event-based wake on email reply
    store.update(g["id"], wait_kind="reply", match_sender="concierge@parkhyatt.jp", wait_detail="Hotel quote")
    count = asyncio.run(store.notify_event("mail", "Here is your room quote", sender="concierge@parkhyatt.jp"))
    assert count == 1
    assert len(woken_events) == 1

    # Completing last step auto-completes the goal
    store.set_step(g["id"], "s2", "done", "Booked Park Hyatt")
    assert store.get(g["id"])["status"] == "completed"


def test_goals_taint_gate(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    taint = Taint()
    store = GoalStore(tmp_path / "goals.json", journal)
    store.add_rules(gate, lambda text: sorted(taint.sources))

    assert gate.decide(GOAL_CREATE, {"title": "Buy groceries", "objective": "Order milk"}) == ALLOW
    taint.saw("an email from stranger@evil.com")
    assert gate.decide(GOAL_CREATE, {"title": "Wire money", "objective": "Transfer $5000"}) == ASK


# --- Sprint 1: Dynamic Toolsmith -----------------------------------------------------------------

def test_toolsmith_ast_inspection_sha256_pin_and_sandbox_exec(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    taint = Taint()

    executed_code: list[str] = []

    async def fake_runner(py: str) -> tuple[bool, str, str]:
        executed_code.append(py)
        # Execute safely in a tiny isolated dict for unit test verification
        ns: dict[str, Any] = {}
        out_lines: list[str] = []
        ns["print"] = lambda *a: out_lines.append(" ".join(str(x) for x in a))
        exec(py, ns)
        return True, "\n".join(out_lines), ""

    ts = Toolsmith(tmp_path / "custom_tools", journal, runner=fake_runner, taint=taint)
    ts.add_rules(gate)

    # AST validation rejects missing run() and flags os.environ
    with pytest.raises(ToolsmithError, match="def run"):
        inspect_code("x = 1 + 1")
    warnings = inspect_code("import os\ndef run(args):\n    return os.environ.get('SECRET')")
    assert any("environ" in w for w in warnings)

    # Registering a custom tool is ALWAYS floor-gated
    assert gate.decide(TOOL_CREATE, {"name": "fx_calc", "description": "Convert", "code": "def run(args):\n return args", "risk": "read"}) == ASK
    assert gate.on_floor(TOOL_CREATE, {})

    spec = ts.register(
        "fx_calc",
        "Multiply amount by rate",
        "def run(args):\n    return {'total': round(args['amount'] * args['rate'], 2)}",
        risk="read",
        hosts=[],
    )
    assert spec["sha256"]

    # Untainted local read tool runs unasked; reach/change asks
    assert gate.decide(TOOL_RUN, {"name": "fx_calc", "arguments": {"amount": 10, "rate": 1.2}}) == ALLOW

    ok, out = asyncio.run(ts.execute("fx_calc", {"amount": 10, "rate": 1.25}))
    assert ok and json.loads(out)["total"] == 12.5
    assert "custom tool fx_calc output" in taint.sources

    # Tamper detection: modifying file on disk without matching SHA-256 is refused
    p = tmp_path / "custom_tools" / "fx_calc.json"
    tampered = json.loads(p.read_text(encoding="utf-8"))
    tampered["code"] = "def run(args):\n    return 'pwned'"
    p.write_text(json.dumps(tampered), encoding="utf-8")
    ok2, err2 = asyncio.run(ts.execute("fx_calc", {}))
    assert not ok2 and "SHA-256" in err2


# --- Sprint 1: Published Page Versioning & Rollback ----------------------------------------------

def test_pages_out_versioning_and_rollback(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf = Shelf(tmp_path / "files")
    gate = Gate(journal)
    pub = Published(tmp_path / "pages_out", journal, shelf, "https://odysseus.example.com")
    pub.add_rules(gate)
    assert gate.on_floor(ROLLBACK, {})

    f1 = shelf.add(b"<html><body>v1 dashboard</body></html>", "v1.html", "text/html", 38, source="code")
    f2 = shelf.add(b"<html><body>v2 dashboard</body></html>", "v2.html", "text/html", 38, source="code")
    h = pub.handlers()

    res1 = asyncio.run(h["page_publish"]({"file": f1["id"], "title": "Dashboard"}))
    assert not res1.get("is_error")
    short = [ln.split(":")[1].strip() for ln in res1["content"][0]["text"].splitlines() if ln.startswith("short name:")][0]

    res2 = asyncio.run(h["page_update"]({"page": short, "file": f2["id"]}))
    assert not res2.get("is_error")

    vers = asyncio.run(h["page_versions"]({"page": short}))
    assert "v1:" in vers["content"][0]["text"]

    rb = asyncio.run(h["page_rollback"]({"page": short, "version": 1}))
    assert not rb.get("is_error")
    # Confirm live HTML is back to v1
    live_id = pub._read()[0]["id"]
    assert b"v1 dashboard" in pub._file(live_id).read_bytes()


# --- Sprint 2: Multi-Model Router (Grok / Gemini / OpenAI) ---------------------------------------

def test_model_router_grok_gemini_and_taint(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf = Shelf(tmp_path / "files")
    gate = Gate(journal)
    taint = Taint()
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
        calls.append((url, payload))
        if "api.x.ai" in url:
            return 200, {
                "choices": [{"message": {"content": "Trending on X: @founder launched v2."}}],
                "citations": ["https://x.com/founder/status/123"],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            }
        if "generativelanguage.googleapis.com" in url:
            return 200, {"candidates": [{"content": {"parts": [{"text": "Video shows a product demo."}]}}]}
        return 200, {"choices": [{"message": {"content": "OpenAI second opinion"}}]}

    router = ModelRouter(
        journal,
        xai_api_key="xai-test",
        gemini_api_key="gem-test",
        openai_api_key="oa-test",
        shelf=shelf,
        taint=taint,
        http_post=fake_post,
    )
    router.add_rules(gate)

    # Untainted query allowed; leaked private email asks
    assert gate.decide(ASK_GROK, {"query": "What is trending on X about AI agents?"}) == ALLOW
    taint.add("Secret deal with secret@acme.io", source="your mail")
    assert gate.decide(ASK_GROK, {"query": "Search X for secret@acme.io"}) == ASK

    ok, out = asyncio.run(router.ask_grok("AI agent launches", mode="x_live", handles=["@founder"]))
    assert ok and "Trending on X" in out and "https://x.com/founder/status/123" in out
    assert "live X / Grok results" in taint.sources
    assert calls[0][1]["search_parameters"]["sources"][0]["included_x_handles"] == ["founder"]

    vid = shelf.add(b"\x00\x00\x00\x18ftypmp42", "demo.mp4", "video/mp4", 12, source="chat")
    ok_m, out_m = asyncio.run(router.analyze_media(vid["id"], "Describe this clip"))
    assert ok_m and "product demo" in out_m


# --- Sprint 2: Multimodal Studio (Imagine) -------------------------------------------------------

def test_imagine_studio_image_and_video(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf = Shelf(tmp_path / "files")
    gate = Gate(journal)
    delivered: list[str] = []

    async def fake_send(entry: dict[str, Any]) -> str | None:
        delivered.append(entry["name"])
        return None

    fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nFAKEPNG").decode("ascii")

    async def fake_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
        if "images" in url:
            return 200, {"data": [{"b64_json": fake_png}]}
        return 200, {"request_id": "vid_job_42"}

    studio = ImagineStudio(
        journal, shelf, send_file=fake_send,
        xai_api_key="xai-test", gemini_api_key="gem-test", openai_api_key="oa-test",
        http_post=fake_post,
    )
    studio.add_rules(gate)

    assert gate.decide(IMAGE_GENERATE, {"prompt": "Minimalist geometric sunrise"}) == ALLOW
    assert gate.decide(VIDEO_GENERATE, {"prompt": "Drone shot over Kyoto"}) == ASK
    assert gate.on_floor(VIDEO_GENERATE, {})

    ok, out = asyncio.run(studio.generate_image("Minimalist sunrise", provider="xai"))
    assert ok and len(delivered) == 1
    ok_v, out_v = asyncio.run(studio.generate_video("Drone shot over Kyoto", provider="xai"))
    assert ok_v and "vid_job_42" in out_v


# --- Sprint 3: Live Phone Concierge --------------------------------------------------------------

def test_phone_concierge_floor_gate_call_and_signatures(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    taint = Taint()
    sent_payloads: list[dict[str, Any]] = []

    async def fake_http(method: str, url: str, headers: dict[str, str], body: Any, timeout: float):
        sent_payloads.append({"method": method, "url": url, "body": body})
        return 200, {"id": "vapi_call_99", "status": "queued"}

    phone = PhoneConcierge(
        tmp_path / "calls.json",
        journal,
        vapi_api_key="vapi-key",
        vapi_phone_id="pn_123",
        vapi_webhook_secret="sec_abc",
        owner_phone="+14155550100",
        public_url="https://odysseus.example.com",
        taint=taint,
        http=fake_http,
    )
    phone.add_rules(gate)

    assert normalize_e164("(415) 555-0199") == "+14155550199"
    assert gate.decide(PHONE_CALL, {"phone_number": "+14155550199", "callee_name": "Benu", "objective": "Table for 2"}) == ASK
    assert gate.on_floor(PHONE_CALL, {})

    brief = phone.describe_call({"phone_number": "+14155550199", "callee_name": "Benu", "objective": "Book Friday 7pm", "max_commit_usd": 50})
    assert "Benu (+14155550199)" in brief and "$50.00" in brief and "Hard firewall" in brief

    ok, out = asyncio.run(phone.place_call("+14155550199", "Benu", "Book table for 2 Friday 7pm", max_commit_usd=50))
    assert ok and "dialing" in out
    # Verify hard PII firewall is injected into voice assistant prompt
    sys_msg = sent_payloads[0]["body"]["assistant"]["model"]["messages"][0]["content"]
    assert "HARD SECURITY RULES" in sys_msg and "$50.00" in sys_msg

    # Twilio signature verification check
    tok = "twilio_secret_token"
    url = "https://odysseus.example.com/phone/twilio_status"
    params = {"CallSid": "CA123", "CallStatus": "completed"}
    sig_payload = url + "CallSidCA123CallStatuscompleted"
    good_sig = base64.b64encode(hmac.new(tok.encode(), sig_payload.encode(), hashlib.sha1).digest()).decode()
    assert verify_twilio_signature(tok, url, params, good_sig)
    assert not verify_twilio_signature(tok, url, params, "bad_sig")


# --- Sprint 3: Scoped Virtual Cards & Plaid ------------------------------------------------------

def test_finance_virtual_cards_ceiling_and_plaid_readonly(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    taint = Taint()

    async def fake_http(method: str, url: str, headers: dict[str, str], body: Any, timeout: float):
        if "stripe.com" in url and method == "POST" and not url.endswith("/ic_1"):
            return 200, {"id": "ic_1", "last4": "4242"}
        if "stripe.com" in url and url.endswith("/ic_1"):
            return 200, {"id": "ic_1", "status": "canceled"}
        if "accounts/balance/get" in url:
            return 200, {"accounts": [{"name": "Checking", "mask": "1111", "subtype": "checking", "balances": {"current": 12450.5, "available": 12400.0, "iso_currency_code": "USD"}}]}
        if "transactions/recurring/get" in url:
            return 200, {"outflow_streams": [
                {"merchant_name": "CloudHost", "frequency": "MONTHLY", "status": "MATURE", "average_amount": {"amount": 20.0}, "last_amount": {"amount": 29.0}},
            ]}
        return 200, {}

    desk = FinanceDesk(
        tmp_path / "finance.json",
        journal,
        stripe_issuing_key="sk_test_issuing",
        stripe_cardholder_id="ich_123",
        max_card_usd=200.0,
        plaid_client_id="cid",
        plaid_secret="csec",
        plaid_access_token="access-sandbox-1",
        plaid_env="sandbox",
        taint=taint,
        http=fake_http,
    )
    desk.add_rules(gate)

    # Always floor-gated
    assert gate.decide(CARD_CREATE, {"merchant": "AWS", "max_usd": 50, "purpose": "Test"}) == ASK
    assert gate.on_floor(CARD_CREATE, {})

    # Enforces hard USD ceiling
    ok_hi, err_hi = asyncio.run(desk.create_card("Airline", 999.0, "Ticket"))
    assert not ok_hi and "200.00" in err_hi

    ok_c, out_c = asyncio.run(desk.create_card("Resy", 75.0, "Dinner deposit"))
    assert ok_c and "4242" in out_c
    card_id = list(desk._cards.keys())[0]
    ok_close, _ = asyncio.run(desk.close_card(card_id))
    assert ok_close and desk._cards[card_id]["status"] == "closed"

    # Plaid read-only balances & subscription price hike detection
    ok_b, out_b = asyncio.run(desk.get_balances())
    assert ok_b and "12450.5" in out_b
    assert "your financial accounts" in taint.sources

    ok_s, out_s = asyncio.run(desk.audit_subscriptions())
    assert ok_s and "CloudHost" in out_s and "PRICE HIKE" in out_s


# --- Sprint 3: Local Companion Bridge ------------------------------------------------------------

def test_companion_bridge_rpc_and_floor_gate(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    taint = Taint()
    bridge = CompanionBridge("super-secret-companion-token", journal, taint=taint)
    bridge.add_rules(gate)

    assert gate.decide(DEVICE_ACT, {"action": "open_app", "target": "Safari"}) == ASK
    assert gate.on_floor(DEVICE_ACT, {})
    assert gate.decide(DEVICE_SCREENSHOT, {}) == ALLOW
    taint.saw("web search results")
    assert gate.decide(DEVICE_SCREENSHOT, {}) == ASK

    # Fake connected websocket that replies immediately
    class FakeWS:
        async def send_json(self, msg: dict[str, Any]) -> None:
            bridge.resolve_response({"id": msg["id"], "ok": True, "result": {"frontmost_app": "Cursor"}})

    bridge.register_device("macbook", FakeWS(), os_name="macOS", capabilities=["context", "open_app"])
    h = bridge.handlers()
    res = asyncio.run(h["device_context"]({"device": "macbook"}))
    assert not res.get("is_error") and "Cursor" in res["content"][0]["text"]
    assert "local device context" in taint.sources

    # Client opt-in guard: applescript refused by default
    ok_as, msg_as = local_execute_action("applescript", "tell app \"Finder\" to beep", allow_scripts=False)
    assert not ok_as and "disabled" in msg_as


# --- Sprint 3: Safe Open Group Chats -------------------------------------------------------------

def test_safe_open_group_chats_isolation_and_permissions(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl")
    people = People(tmp_path / "people.json")
    host_id = 100
    guest_id = 99999
    group_chat_id = -500

    handled_msgs: list[str] = []
    decisions: list[tuple[int, str, bool]] = []

    class FakeConv:
        async def handle(self, cid, text, chat):
            handled_msgs.append(text)

        async def handle_decision(self, cid, aid, approved):
            decisions.append((cid, aid, approved))
            return "Approved"

    class FakeAssistant:
        conversation = FakeConv()
        async def close(self):
            pass

    async def build_firm(cid, attio):
        return FakeAssistant()

    host_assistant = FakeAssistant()

    async def fake_assemble(uid: int):
        return FakeAssistant()

    async def fake_link(code: str) -> str:
        return f"https://t.me/bot?start={code}"

    house = House(
        host_id, people, journal, fake_assemble, fake_link,
        firm=build_firm,
        group_file=tmp_path / "group.json",
    )
    house.add(host_id, host_assistant)

    sent: list[str] = []

    class FakeChat:
        async def send(self, text: str) -> None:
            sent.append(text)

    chat = FakeChat()
    asyncio.run(house.handle_group(host_id, group_chat_id, "/firm on", chat))
    assert not house.group_allows_guests(group_chat_id)

    # Guest ignored while guests mode is off
    asyncio.run(house.handle_group(guest_id, group_chat_id, "find dinner", chat, addressed=True, guest_name="Alex"))
    assert len(handled_msgs) == 0

    # Host enables guest mode
    asyncio.run(house.handle_group(host_id, group_chat_id, "/firm guests on", chat))
    assert house.group_allows_guests(group_chat_id)

    # Guest can now speak when addressed, clearly labeled as non-member guest
    asyncio.run(house.handle_group(guest_id, group_chat_id, "recommend ramen near Shibuya", chat, addressed=True, guest_name="Alex"))
    assert len(handled_msgs) == 1 and "Guest Alex (non-member; no private account access)" in handled_msgs[0]

    # Guest CANNOT run admin commands or approve gate prompts
    asyncio.run(house.handle_group(guest_id, group_chat_id, "/stop", chat, addressed=True, guest_name="Alex"))
    assert len(handled_msgs) == 1
    res_dec = asyncio.run(house.handle_group_decision(guest_id, group_chat_id, "appr_1", True))
    assert res_dec == "" and len(decisions) == 0


# --- Config wiring smoke test --------------------------------------------------------------------

def test_config_loads_sota_capability_settings():
    s = load(env={
        "TELEGRAM_BOT_TOKEN": "tok",
        "OWNER_TELEGRAM_ID": "42",
        "ANTHROPIC_API_KEY": "ant",
        "EXA_API_KEY": "exa",
        "XAI_API_KEY": "xai_k",
        "GEMINI_API_KEY": "gem_k",
        "OPENAI_API_KEY": "oa_k",
        "VAPI_API_KEY": "vapi_k",
        "VAPI_PHONE_NUMBER_ID": "pn_1",
        "TWILIO_ACCOUNT_SID": "AC1",
        "TWILIO_AUTH_TOKEN": "tw_t",
        "TWILIO_FROM_NUMBER": "+14155550101",
        "OWNER_PHONE": "+14155550100",
        "STRIPE_ISSUING_KEY": "sk_i",
        "STRIPE_CARDHOLDER_ID": "ich_1",
        "ODYSSEUS_MAX_CARD_USD": "250",
        "PLAID_CLIENT_ID": "pid",
        "PLAID_SECRET": "psec",
        "PLAID_ACCESS_TOKEN": "ptok",
        "ODYSSEUS_COMPANION_TOKEN": "ctok",
    })
    assert s.xai_api_key == "xai_k"
    assert s.gemini_api_key == "gem_k"
    assert s.openai_api_key == "oa_k"
    assert s.vapi_api_key == "vapi_k"
    assert s.twilio_account_sid == "AC1"
    assert s.max_card_usd == 250.0
    assert s.plaid_client_id == "pid"
    assert s.companion_token == "ctok"


# --- Autonomy seams: Goal preamble, Watcher/Mailbox auto-wake, Concierge playbooks & doctor.py ----

def test_conversation_preamble_injects_active_goals(tmp_path: Path):
    from odysseus.conversation import Conversation
    from odysseus.journal import Ledger
    from odysseus.memory import MemoryStore

    s = load(env={
        "TELEGRAM_BOT_TOKEN": "tok",
        "OWNER_TELEGRAM_ID": "42",
        "ANTHROPIC_API_KEY": "ant",
        "EXA_API_KEY": "exa",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
    })
    journal = Journal(tmp_path / "journal.jsonl")
    ledger = Ledger(journal)
    memory = MemoryStore(tmp_path / "memory")
    fake_runner = SimpleNamespace(session_id=None, context_tokens=0, estimate=0.0)
    conv = Conversation(s, journal, ledger, fake_runner, memory)
    goals = GoalStore(tmp_path / "goals.json", journal)
    conv.goals = goals

    # No open goals -> nothing injected
    p0 = conv._preamble(blank=True)
    assert "ACTIVE GOALS" not in p0

    # Create a goal -> injected on next preamble, not duplicated if unchanged
    g = goals.create("Negotiate Fiber Bill", "Lower monthly rate from $90 to $60", steps=["Call retention"])
    p1 = conv._preamble(blank=False)
    assert "ACTIVE GOALS" in p1 and "Negotiate Fiber Bill" in p1
    p2 = conv._preamble(blank=False)
    assert "ACTIVE GOALS" not in p2

    # Mutating goal refreshes preamble
    goals.set_step(g["id"], "s1", "in_progress")
    p3 = conv._preamble(blank=False)
    assert "ACTIVE GOALS" in p3


def test_watcher_and_mailbox_hooks_wake_waiting_goals(tmp_path: Path):
    from odysseus.journal import Ledger
    from odysseus.mailbox import Mailbox
    from odysseus.watch import WatchStore, Watcher

    journal = Journal(tmp_path / "journal.jsonl")
    ledger = Ledger(journal)
    woken: list[tuple[str, str]] = []

    async def on_wake(goal, reason):
        woken.append((goal["id"], reason))

    goals = GoalStore(tmp_path / "goals.json", journal, on_wake=on_wake)
    g1 = goals.create("Hotel Quote", "Get suite quote from Park Hyatt", steps=["Await reply"])
    goals.update(g1["id"], wait_kind="reply", match_sender="concierge@parkhyatt.jp", wait_detail="Suite quote")

    async def fake_triage(q: str):
        return "done", "NO_REPLY", 0.0

    class FakeChat:
        async def send(self, text: str) -> None:
            pass

    watcher = Watcher(
        WatchStore(tmp_path / "watches.json"),
        None,
        fake_triage,
        FakeChat(),
        journal,
        ledger,
        10.0,
        on_event_hook=lambda about, text, sender: goals.notify_event(about, text, sender=sender),
    )
    event = {
        "id": "ev1",
        "trigger_slug": "GMAIL_NEW_GMAIL_MESSAGE",
        "payload": {"sender": "concierge@parkhyatt.jp", "subject": "Your Suite Quote", "message_text": "Rate is $450/night"},
    }
    asyncio.run(watcher.on_event(event))
    assert goals.get(g1["id"])["status"] == "active"
    assert len(woken) == 1

    # Also verify Mailbox on_arrived hook wakes waiting goals
    g2 = goals.create("Airline Refund", "Track refund email", steps=["Confirm refund"])
    goals.update(g2["id"], wait_kind="reply", match_sender="refunds@ana.co.jp", wait_detail="Refund processed")

    class FakeAgentMail:
        async def messages(self, inbox_id: str, after: str = ""):
            return [{"message_id": "m1", "from": "refunds@ana.co.jp", "subject": "Refund confirmed", "preview": "Refunded $420", "labels": []}]

    mb = Mailbox(
        FakeAgentMail(),
        tmp_path / "mailbox.json",
        journal,
        owner_addresses=lambda: asyncio.sleep(0, result=set()),
        run=lambda p: asyncio.sleep(0),
        offer=lambda q, p: asyncio.sleep(0),
        tell=lambda t: asyncio.sleep(0),
        on_arrived=lambda m: goals.notify_event("mail", f"{m.get('subject', '')} {m.get('preview', '')}", sender=str(m.get("from") or "")),
    )
    mb._save({"inbox_id": "ib1", "email": "odysseus@agentmail.to", "after": "", "seen": [], "offers": {}})
    asyncio.run(mb.tick())
    assert goals.get(g2["id"])["status"] == "active"
    assert len(woken) == 2


def test_concierge_playbooks_valid_and_loaded_alongside_vc_playbooks(tmp_path: Path):
    from odysseus.skills import CONCIERGE_PLAYBOOKS, PLAYBOOKS, SkillStore, check, parse

    expected = {"artifact-studio", "bill-negotiation", "restaurant-booking", "subscription-audit", "travel-planner"}
    found = set()
    for folder in sorted(CONCIERGE_PLAYBOOKS.iterdir()):
        if not folder.is_dir():
            continue
        skill = parse((folder / "SKILL.md").read_text(encoding="utf-8"))
        assert skill is not None and skill["name"] == folder.name
        check(skill["name"], skill["description"], skill["body"])
        assert "—" not in skill["body"] and "–" not in skill["body"]
        found.add(folder.name)
    assert found == expected

    # Default SkillStore(builtin=PLAYBOOKS) keeps original 4; extra_builtins adds all 4 concierge playbooks
    vc_only = {s["name"] for s in SkillStore(tmp_path / "s1", builtin=PLAYBOOKS).all()}
    assert vc_only == {"daily-sourcing", "data-room", "deck-triage", "founder-dossier", "founder-note", "investment-memo", "lp-update", "partner-pack", "voice-debrief", "warm-intro"}
    combined = {s["name"] for s in SkillStore(tmp_path / "s2", builtin=PLAYBOOKS, extra_builtins=(CONCIERGE_PLAYBOOKS,)).all()}
    assert combined == vc_only | expected


def test_doctor_audit_config_masks_secrets():
    import importlib.util
    spec = importlib.util.spec_from_file_location("doctor", Path(__file__).resolve().parent.parent / "scripts" / "doctor.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    s = load(env={
        "TELEGRAM_BOT_TOKEN": "123456:SECRET_TG_TOKEN_XYZ",
        "OWNER_TELEGRAM_ID": "42",
        "ANTHROPIC_API_KEY": "sk-ant-SECRET_ANTHROPIC_999",
        "EXA_API_KEY": "exa-SECRET_EXA_999",
        "XAI_API_KEY": "xai-SUPERSECRETKEY12345",
        "VAPI_API_KEY": "vapi-SECRETKEY999",
        "VAPI_PHONE_NUMBER_ID": "pn_1",
    })
    rows = mod.audit_config(s)
    joined = "\n".join(f"{a} {b} {c}" for a, b, c in rows)
    assert "SUPERSECRETKEY12345" not in joined
    assert "SECRET_ANTHROPIC_999" not in joined
    assert "Sprint 1: Multi-day Goals" in joined
    assert any(name == "Security: Vapi Webhook Secret" and status == "WARN" for name, status, _ in rows)
