"""End-to-end tests for SOTA Wiring, WhatsApp-first Routing, Attio REST, Vision Escalation & Scorecard."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from odysseus.apps import AppError
from odysseus.attio_layout import parse as attio_parse
from odysseus.attio_rest import DirectRestAttioBackend, HybridAttioBackend, to_attio_text
from odysseus.bootstrap.channels import FallbackChat
from odysseus.config import Settings, load
from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.kernel.browser_engine import NativeBrowserEngine, PageSnapshot
from odysseus.kernel.code_mode import CodeModeBridge
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.durable import DurableRunJournal
from odysseus.kernel.prompt_builder import domain_guidance
from odysseus.kernel.providers.base import LLMResponse, ToolCall
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.runtime import StatelessAgentRunner
from odysseus.kernel.scorecard import (
    compute_journal_scorecard,
    format_journal_scorecard,
    generate_regression_stubs,
)
from odysseus.kernel.vault import CredentialVault
from odysseus.kernel.verifier import PostConditionVerifier
from odysseus.kernel.workspace import UserWorkspace
from odysseus.redact import sanitize_user_output
from odysseus.taint import Taint


class _ScriptedProvider:
    def __init__(self, responses: list[LLMResponse]):
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    async def complete(self, *, model, system, messages, tools, **kwargs):
        self.seen_messages.append(list(messages))
        return self._responses.pop(0)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=False,
    )


async def test_verifier_and_critic_in_stateless_runtime(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "u.db")
    verifier = PostConditionVerifier()

    async def fail_send(_args):
        return {"content": [{"type": "text", "text": "SMTP delivery rejected"}], "is_error": True}

    async def silent_cal(_args):
        return {"content": [{"type": "text", "text": ""}], "is_error": False}

    tool_server = [
        {"name": "mail_send", "description": "send", "schema": {"type": "object"}, "handler": fail_send},
        {"name": "calendar_create", "description": "cal", "schema": {"type": "object"}, "handler": silent_cal},
    ]

    prov = _ScriptedProvider([
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall(id="c1", name="mail_send", arguments={"to": "a@b.com"}),
                ToolCall(id="c2", name="calendar_create", arguments={"summary": "Sync"}),
            ],
            stop_reason="tool_use",
            model="claude-opus-5-5",
            usage={"input_tokens": 100, "output_tokens": 20},
        ),
        # Claims completion despite mail_send failing -> ParallelCritic rejects once!
        LLMResponse(
            text="I have sent the email to a@b.com.",
            tool_calls=[],
            stop_reason="end_turn",
            model="claude-opus-5-5",
            usage={"input_tokens": 100, "output_tokens": 15},
        ),
        # Corrected response after critic nudge
        LLMResponse(
            text="Could not send the email because SMTP delivery was rejected.",
            tool_calls=[],
            stop_reason="end_turn",
            model="claude-opus-5-5",
            usage={"input_tokens": 120, "output_tokens": 20},
        ),
    ])

    runner = StatelessAgentRunner(
        _settings(tmp_path), j, tool_server,
        db=db, provider=prov, verifier=verifier, persist=True,
    )
    out = await runner.run("Send email and book sync", lambda _t: _noop(), on_step=lambda _t, _i: _noop(), on_back=lambda: None)
    assert out.status == "done"
    assert "Could not send" in out.text

    # Check tool output injected Verification warning and Critic forced correction
    tool_msg_text = str(prov.seen_messages[1][-1])
    assert "[Verification warning:" in tool_msg_text
    assert any("verifier" == r.get("kind") and r.get("silent_failure") for r in j.read())
    assert any("verifier_critic" == r.get("kind") and r.get("approved") is False for r in j.read())
    assert sanitize_user_output("Done [Verification warning: check] [Prior interrupted progress recovered: x]") == "Done"
    db.close()


async def _noop(*_a, **_kw):
    return None


async def test_durable_journal_step_checkpoint_and_recovery(tmp_path: Path):
    j = Journal(tmp_path / "jd.jsonl")
    db = UnifiedDB(tmp_path / "d.db")
    durable = DurableRunJournal(db, "1", j)

    # Simulate an interrupted previous run for the same prompt with 1 completed step
    stale = durable.start_run("Prepare Friday summary")
    durable.record_step(stale["run_id"], 0, "tool", "mail_search", {"query": "Friday"}, {"ok": True}, status="done")

    async def noop_tool(_args):
        return {"content": [{"type": "text", "text": "ok"}]}

    tool_server = [{"name": "recall", "description": "recall", "schema": {"type": "object"}, "handler": noop_tool}]
    prov = _ScriptedProvider([
        LLMResponse(text="", tool_calls=[ToolCall(id="t1", name="recall", arguments={"query": "x"})], stop_reason="tool_use", model="m", usage={}),
        LLMResponse(text="Summary ready.", tool_calls=[], stop_reason="end_turn", model="m", usage={}),
    ])
    runner = StatelessAgentRunner(
        _settings(tmp_path), j, tool_server,
        db=db, provider=prov, durable=durable, persist=True,
    )
    out = await runner.run("Prepare Friday summary", lambda _t: _noop(), on_step=lambda _t, _i: _noop(), on_back=lambda: None)
    assert out.status == "done" and out.text == "Summary ready."

    # Prior run was superseded and recovery hint appeared in prompt to model
    assert durable.get_run(stale["run_id"])["status"] == "superseded"
    first_prompt = prov.seen_messages[0][0]["content"]
    assert "Prior interrupted progress recovered" in first_prompt and "mail_search(done)" in first_prompt
    assert any(r.get("kind") == "durable_recover" for r in j.read())
    # New run recorded recall step and completed as done
    runs = db._conn.execute("SELECT status FROM durable_runs WHERE run_id != ?", (stale["run_id"],)).fetchall()
    assert runs and runs[0]["status"] == "done"
    db.close()


async def test_code_mode_stage_mail_and_apps_bridge(tmp_path: Path):
    j = Journal(tmp_path / "jc.jsonl")
    db = UnifiedDB(tmp_path / "c.db")
    taint = Taint()
    shelf = Shelf(tmp_path / "shelf")
    ws = UserWorkspace(tmp_path / "ws", "1", j, shelf=shelf, taint=taint)

    class RealLikeApps:
        async def messages_for_code(self, query: str, limit: int = 5, *, verbose: bool = True):
            return [{"messageId": "m1", "threadId": "th1", "subject": f"Friday Review ({query})", "body": "Deal A with Varun"}]

        async def _fetch_thread(self, tid: str):
            return [{"messageId": "m1", "threadId": tid, "body": "Thread reply"}]

        async def events_between(self, _s: datetime, _e: datetime):
            return [{"summary": "IC Meeting"}]

    bridge = CodeModeBridge(j, apps=RealLikeApps(), db=db, tenant_id="1", workspace=ws, taint=taint)
    ws.attach_code_mode(bridge)

    reg = CapabilityRegistry()
    ws.register_capabilities(reg)
    names = {s.name for s in reg.all()}
    assert "workspace_stage_mail" in names

    # Loopback start + SDK file written
    url = await bridge.start_loopback()
    try:
        assert url.startswith("http://127.0.0.1:")
        assert (ws.files_dir / "odysseus_sdk.py").exists()
        r_search = await bridge.handle_sdk_call("mail_search", {"query": "Friday"})
        assert len(r_search["items"]) == 1
        r_thread = await bridge.handle_sdk_call("mail_thread", {"thread_id": "th1"})
        assert r_thread["items"][0]["threadId"] == "th1"
        r_cal = await bridge.handle_sdk_call("calendar_list", {"days": 3})
        assert r_cal["items"][0]["summary"] == "IC Meeting"

        # Tool handler stages lossless JSON to workspace + shelf
        stage_spec = next(s for s in reg.all() if s.name == "workspace_stage_mail")
        out = await stage_spec.handler({"query": "Friday Review", "filename": "reviews.json"})
        txt = out["content"][0]["text"]
        assert "Staged 1 message(s)" in txt and "files/reviews.json" in txt
        staged_json = json.loads((ws.files_dir / "reviews.json").read_text(encoding="utf-8"))
        assert staged_json[0]["body"] == "Deal A with Varun"
        assert len(shelf.find("reviews")) == 1
        assert taint.sources
    finally:
        await bridge.close()
        db.close()


async def test_credential_vault_browser_boundary_and_vision_escalation(tmp_path: Path):
    j = Journal(tmp_path / "jb.jsonl")
    db = UnifiedDB(tmp_path / "b.db")
    vault = CredentialVault(db, "1", tmp_path / ".vault.key", j)
    vault.store("portal.example.com", "founder@example.com", "UltraSecretPass999!", label="LP Portal")

    class EscalatingMockDriver:
        def __init__(self):
            self.calls: list[tuple] = []
            self.dom_failures_left = 2

        async def open_page(self, sid, _prof, url):
            return PageSnapshot(
                url=url,
                title="Portal Login",
                elements=[
                    {"idx": 1, "role": "textbox", "name": "Email", "selector": "#email", "input_type": "email", "cx": 120, "cy": 80},
                    {"idx": 2, "role": "textbox", "name": "Password", "selector": "#pass", "input_type": "password", "cx": 120, "cy": 130},
                    {"idx": 3, "role": "button", "name": "Sign In", "selector": "#signin", "cx": 200, "cy": 180},
                ],
                text_excerpt="Sign in to Portal",
            )

        async def snapshot(self, sid, with_screenshot=False):
            return await self.open_page(sid, None, "https://portal.example.com/login")

        async def act(self, sid, action, target, value=""):
            self.calls.append((action, target, value))
            if action == "click" and self.dom_failures_left > 0:
                self.dom_failures_left -= 1
                raise RuntimeError("Stale DOM selector")
            return await self.snapshot(sid)

        async def click_coords(self, sid, x, y):
            self.calls.append(("click_coords", x, y))
            return PageSnapshot(url="https://portal.example.com/dashboard", title="Dashboard")

        async def close_page(self, sid):
            return None

        async def close_all(self):
            return None

    drv = EscalatingMockDriver()
    eng = NativeBrowserEngine(tmp_path / "prof", j, driver=drv, vault=vault)
    reg = CapabilityRegistry()
    eng.register_into(reg)
    assert {"vault_list_sites", "web_session_autofill"} <= {s.name for s in reg.all()}

    opened = await eng.open("https://portal.example.com/login")
    sid = opened["content"][0]["text"].split("`")[1]

    # List vault exposes masked email ONLY
    vlist = (await eng.vault_list())["content"][0]["text"]
    assert "portal.example.com" in vlist and "f***@example.com" in vlist and "UltraSecretPass999!" not in vlist

    # Autofill injects secret directly at driver boundary, NEVER into tool output or journal
    af = (await eng.vault_autofill(sid))["content"][0]["text"]
    assert "Autofilled login for `portal.example.com`" in af
    assert "UltraSecretPass999!" not in af
    assert ("type", "2", "UltraSecretPass999!") in drv.calls
    assert all("UltraSecretPass999!" not in json.dumps(rec) for rec in j.read())

    # Vision escalation: 2 DOM failures -> click_coords fallback wins and logs tier=vision_grounding
    res = await eng.act(sid, "click", "3")
    assert not res.get("is_error") and "Dashboard" in res["content"][0]["text"]
    assert ("click_coords", 200.0, 180.0) in drv.calls
    assert any(r.get("kind") == "browser_engine" and r.get("tier") == "vision_grounding" for r in j.read())
    db.close()


async def test_whatsapp_fallback_chat_and_attio_rest_hybrid(tmp_path: Path):
    j = Journal(tmp_path / "jw.jsonl")
    tg_sent: list[str] = []

    class BrokenWA:
        channel = "whatsapp"
        route = "vobiz"

        async def send(self, _text):
            raise RuntimeError("24h window closed")

    class GoodTG:
        async def send(self, text):
            tg_sent.append(text)

    fb = FallbackChat(BrokenWA(), GoodTG(), j)
    await fb.send("Morning brief ready")
    assert tg_sent == ["Morning brief ready"]
    assert any(r.get("kind") == "notify_fallback" and r.get("primary_route") == "vobiz" for r in j.read())

    # Attio YAML round-trip + REST + Hybrid fallback
    sample = {"objects": [{"api_slug": "companies", "plural_noun": "Companies"}]}
    parsed = attio_parse(to_attio_text(sample))
    assert parsed["objects"][0]["api_slug"] == "companies"

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/self":
            return httpx.Response(200, json={"data": {"workspace_name": "OdysseyVC", "workspace_member_id": "m1"}})
        if request.url.path == "/v2/objects":
            return httpx.Response(403, json={"message": "Missing REST scope"})
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    rest = DirectRestAttioBackend(api_key="attio-key", http_client=client)

    class FakeMCP:
        opened = 0
        waited = 0

        async def list_tools(self):
            return []

        async def call(self, name, arguments):
            return f"mcp:{name}:{arguments.get('q', '')}"

    hybrid = HybridAttioBackend(rest, mcp=FakeMCP())
    who = attio_parse(await hybrid.call("whoami", {}))
    assert who["workspace_name"] == "OdysseyVC"
    # 403 on list-objects transparently falls back to MCP and disables REST for subsequent calls
    objs = await hybrid.call("list-objects", {})
    assert objs.startswith("mcp:list-objects") and hybrid._rest_disabled is True
    await client.aclose()


def test_scorecard_regression_stubs_router_and_prompts():
    records = [
        {"ts": 1000.0, "kind": "task_end", "status": "done", "seconds": 4.2, "first_word_s": 0.9, "cost_usd": 0.04},
        {"ts": 1000.0, "kind": "gate", "verdict": "asked"},
        {"ts": 1000.0, "kind": "verifier", "tool": "mail_send", "silent_failure": True, "reason": "missing_mail_confirmation"},
        {"ts": 1000.0, "kind": "verifier_critic", "approved": False},
        {"ts": 1000.0, "kind": "code_mode", "action": "stage_mail_batch"},
        {"ts": 1000.0, "kind": "durable_recover", "steps": 2},
    ]
    rep = compute_journal_scorecard(records, days=7, now_ts=1200.0)
    assert rep["approvals_per_task"] == 1.0
    assert rep["verifier_silent_failures"] == 1
    assert rep["critic_blocks"] == 1
    assert rep["code_mode_calls"] == 1
    assert rep["durable_recoveries"] == 1
    rendered = format_journal_scorecard(rep, days=7)
    assert "verifier catches" in rendered and "Code Mode calls" in rendered
    stubs = generate_regression_stubs(rep)
    compile(stubs, "<regression_stubs>", "exec")
    assert "def test_regression_1_verifier_mail_send" in stubs

    # Router & domain guidance coverage
    router = IntentToolRouter()
    assert "mail" in router.classify_domains("Check my unread email threads")
    assert "workspace_stage_mail" in router._DOMAIN_PREFIXES["mail"] if hasattr(router, "_DOMAIN_PREFIXES") else True
    guide = domain_guidance(["mail", "crm"])
    assert "workspace_stage_mail" in guide and "round_maths" in guide
    assert load(env={
        "TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "a", "EXA_API_KEY": "e",
        "ATTIO_API_KEY": "att-k",
    }).attio_api_key == "att-k"


def test_reply_abstraction_suppresses_mechanical_footers_and_opaque_ids(tmp_path: Path):
    from odysseus.schedule import ScheduleStore
    from odysseus.turn_executor import _format_post_turn_notes

    sheet_id = "10d1RDuAicI62KaYbe-AgEm5BZHSbQ_I-bFlJZWpQk7Y"
    store = ScheduleStore(tmp_path / "sched.db", now=lambda: datetime(2026, 12, 15, 10, 0))
    job = store.add(
        "routine",
        "Check Friday Review replies",
        "2026-12-21T10:00",
        "weekly",
        writes={"sheet_id": sheet_id, "tab": "Interactions", "columns": ["Date", "Person"], "per_day": 100},
    )
    listed = store.listing()
    assert "to the tab Interactions)" in listed
    assert sheet_id not in listed
    drained = store.pop_changes()
    assert drained and sheet_id not in drained[0]

    # Opaque IDs & labeled IDs stripped from prose while preserving clickable https URLs and fenced code
    prose = (
        f"Added rows to of the spreadsheet {sheet_id} (spreadsheet_id={sheet_id}, run 123e4567-e89b-12d3-a456-426614174000). "
        f"Open [Interactions](https://docs.google.com/spreadsheets/d/{sheet_id}/edit).\n"
        f"```python\nsheet_id = '{sheet_id}'\n```"
    )
    cleaned = sanitize_user_output(prose)
    assert f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit" in cleaned
    assert f"sheet_id = '{sheet_id}'" in cleaned
    prose_only = cleaned.split("```")[0].replace(f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit", "")
    assert sheet_id not in prose_only
    assert "spreadsheet_id=" not in prose_only
    assert "123e4567-e89b-12d3-a456-426614174000" not in prose_only

    # Real multi-word replies suppress mechanical footers while draining queues & keeping OAuth connect links
    class _PopQueue:
        def __init__(self, items):
            self.items = list(items)

        def pop_changes(self):
            out, self.items = self.items, []
            return out

    class _GateStub:
        def pop_authorised(self):
            return [{"what": "checked your calendar", "lookup": True}]

        def pop_standing(self):
            return []

    class _AnyAppStub:
        def pop_changes(self):
            return ["updated Google Sheets"]

        def pop_links(self):
            return [("Notion", "https://connect.example/oauth")]

    conv_real = SimpleNamespace(
        _memory=_PopQueue(["saved preference"]),
        _skills=_PopQueue(["learned workflow"]),
        _portfolio=_PopQueue(["updated Acme"]),
        _apps=_PopQueue(["created event"]),
        _anyapp=_AnyAppStub(),
        _attio=_PopQueue([]),
        _services=[],
        _inbox=None,
        _gate=_GateStub(),
        rules=_PopQueue(["auto-archive promos"]),
        owed=_PopQueue(["follow up Friday"]),
        _browser=_PopQueue(["ran a browser task"]),
        _schedule=_PopQueue(["set [2ce6] weekly review"]),
        _watches=_PopQueue(["watching inbox"]),
        _checkins=_PopQueue(["ping Priya"]),
    )
    real_reply = _format_post_turn_notes(conv_real, None, "Scheduled your weekly Friday Review check every Monday at 10:00 AM.")
    assert "Schedule:" not in real_reply
    assert "Memory:" not in real_reply
    assert "Your rules:" not in real_reply
    assert "Open loops:" not in real_reply
    assert "Browser:" not in real_reply
    assert "Watching:" not in real_reply
    assert "Keeping in touch:" not in real_reply
    assert "Done on your accounts:" in real_reply
    assert "Without asking you first" in real_reply
    assert "To connect Notion" in real_reply
    assert conv_real._schedule.items == [] and conv_real._memory.items == []

    # Terse stub ("Done.") still keeps compatibility footers
    conv_stub = SimpleNamespace(
        _memory=_PopQueue(["saved preference"]),
        _skills=None,
        _portfolio=None,
        _apps=None,
        _anyapp=None,
        _attio=None,
        _services=[],
        _inbox=None,
        _gate=None,
        rules=None,
        owed=None,
        _browser=None,
        _schedule=_PopQueue(["set [2ce6] weekly review"]),
        _watches=None,
        _checkins=None,
    )
    stub_reply = _format_post_turn_notes(conv_stub, None, "Done.")
    assert "Done.\n\nMemory: saved preference.\n\nSchedule: set [2ce6] weekly review." == stub_reply


async def test_whatsapp_silences_progress_and_never_drops_texts(tmp_path: Path):
    import asyncio
    import hmac
    import hashlib
    from odysseus import turn_executor as te_mod
    from odysseus.conversation import Conversation
    from odysseus.gate import Gate
    from odysseus.journal import Ledger
    from odysseus.kernel.pricing import Outcome
    from odysseus.memory import MemoryStore
    from odysseus.whatsapp import WhatsApp

    j = Journal(tmp_path / "jwa.jsonl")

    class _WaProgressChat:
        channel = "whatsapp"
        route = "vobiz"

        def __init__(self):
            self.sent: list[str] = []
            self.statuses: list[str] = []
            self.asks: list[tuple[str, str]] = []

        async def send(self, text: str) -> None:
            self.sent.append(text)

        async def status(self, line: str) -> None:
            self.statuses.append(line)

        async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
            self.asks.append((text, approval_id))

        async def draft(self, _did: int, _t: str) -> None:
            return None

    class _SlowToolRunner:
        session_id = "s_wa"
        context_tokens = 10
        compacted = False
        stuck_why = ""
        day_room = None
        resumed = False
        estimate = 0.0

        def within(self, _l, _w) -> None:
            return None

        async def forget_session(self) -> None:
            return None

        async def run(self, prompt: str, _on_text, _pre=None, *, on_step=None, on_back=None, **_kw):
            await on_step("mail_read", {})
            await asyncio.sleep(0.08)
            await on_back()
            await on_step("browse", {})
            await asyncio.sleep(0.08)
            await on_back()
            return Outcome("done", text="All done: " + prompt.split("\n\n")[0][:40])

    # 1. WhatsApp chat silences all "Reading..." / "Opening..." / "Still..." progress messages
    orig_long, orig_still = te_mod.LONG_CALL_S, te_mod.STILL_EVERY_S
    te_mod.LONG_CALL_S, te_mod.STILL_EVERY_S = 0.02, 0.02
    try:
        s_off = _settings(tmp_path)
        assert s_off.whatsapp_progress is False
        conv_off = Conversation(s_off, j, Ledger(j), _SlowToolRunner(), MemoryStore(tmp_path / "m1"), gate=Gate(j))
        wa_chat = _WaProgressChat()
        await conv_off.handle(1, "check my mail", wa_chat)
        await conv_off.wait()
        assert wa_chat.statuses == []
        assert len(wa_chat.sent) == 1 and wa_chat.sent[0].startswith("All done:")

        # Opt-in ODYSSEUS_WHATSAPP_PROGRESS=on re-enables status bubbles
        s_on = load(env={
            "TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "a", "EXA_API_KEY": "e",
            "ODYSSEUS_WHATSAPP_PROGRESS": "on",
        })
        assert s_on.whatsapp_progress is True
        s_on = Settings(**{**s_on.__dict__, "data_dir": tmp_path})
        conv_on = Conversation(s_on, j, Ledger(j), _SlowToolRunner(), MemoryStore(tmp_path / "m2"), gate=Gate(j))
        wa_chat2 = _WaProgressChat()
        await conv_on.handle(1, "check my mail", wa_chat2)
        await conv_on.wait()
        assert len(wa_chat2.statuses) >= 1 and "Reading your mail..." in wa_chat2.statuses[0]
    finally:
        te_mod.LONG_CALL_S, te_mod.STILL_EVERY_S = orig_long, orig_still

    # 2. Slow file upload/OCR never blocks/drops incoming text messages in WhatsApp._handle
    handled_texts: list[str] = []

    class _FakeConvForWa:
        async def handle(self, _who, body, _chat):
            handled_texts.append(body)

        async def handle_file(self, *_a, **_kw):
            await asyncio.sleep(0.25)

        async def handle_voice(self, *_a, **_kw):
            await asyncio.sleep(0.25)

    async def _wa_http(_method, url, _body):
        if url.endswith("media-1"):
            return 200, {"url": "https://cdn.example/f", "file_size": 4}
        return 200, b"data"

    wa = WhatsApp(
        _FakeConvForWa(), j, _wa_http, phone_id="1065", owner_number="919800000001",
        app_secret="sec", verify_token="v", owner_id=1,
    )
    payload = json.dumps({
        "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "1065"},
            "messages": [
                {"from": "919800000001", "id": "m_doc", "type": "document", "document": {"id": "media-1", "filename": "a.pdf"}},
                {"from": "919800000001", "id": "m_txt", "type": "text", "text": {"body": "Important follow-up"}},
            ],
        }}]}]
    }).encode()
    sig = "sha256=" + hmac.new(b"sec", payload, hashlib.sha256).hexdigest()
    assert wa.receive(payload, sig) == 200
    await wa.wait()
    assert handled_texts == ["Important follow-up"]

    # 3. Real follow-up text arriving during a pending Gate approval is queued instead of dropped, while "yes" is rejected
    gate = Gate(j)
    gate.rule("mcp__odysseus__custom_act", "ask", lambda _a: "Run outbound action?", floor=True)
    gate_released = asyncio.Event()

    class _GateRunner:
        session_id = "s_g"
        context_tokens = 10
        compacted = False
        stuck_why = ""
        day_room = None
        resumed = False
        estimate = 0.0
        prompts: list[str] = []

        def within(self, _l, _w) -> None:
            return None

        async def forget_session(self) -> None:
            return None

        async def run(self, prompt: str, _on_text, _pre=None, **_kw):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                t_perm = asyncio.create_task(gate.permission("mcp__odysseus__custom_act", {"target": "x"}))
                await gate_released.wait()
                await t_perm
                return Outcome("done", text="First done.")
            return Outcome("done", text="Second done.")

    grunner = _GateRunner()
    conv_q = Conversation(_settings(tmp_path), j, Ledger(j), grunner, MemoryStore(tmp_path / "m3"), gate=gate)
    qchat = _WaProgressChat()
    await conv_q.handle(1, "Send email to partner", qchat)
    for _ in range(50):
        if qchat.asks:
            break
        await asyncio.sleep(0.01)
    assert qchat.asks, "expected Gate approval to become pending"

    # Typed "yes" or "Yes for Tara" is rejected safely (not queued)
    await conv_q.handle(1, "yes", qchat)
    assert "Typing does not answer it" in qchat.sent[-1]
    await conv_q.handle(1, "Yes for Tara", qchat)
    assert "tap Approve or Decline" in qchat.sent[-1]
    assert len(conv_q._waiting) == 0

    # Real message while approval pending IS queued cleanly and runs next!
    await conv_q.handle(1, "Also summarize Q4 metrics for Acme", qchat)
    assert "Queued for right after this task." in qchat.sent[-1]
    assert len(conv_q._waiting) == 1

    gate.resolve(qchat.asks[0][1], True)
    gate_released.set()
    await conv_q.wait()
    assert len(grunner.prompts) == 2 and "Also summarize Q4 metrics for Acme" in grunner.prompts[1]
    assert any("First done." in s for s in qchat.sent) and any("Second done." in s for s in qchat.sent)
