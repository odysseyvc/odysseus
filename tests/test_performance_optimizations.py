"""Verification tests for hot-path performance optimizations."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from odysseus import redact
from odysseus.agent import Outcome
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.gate import Gate, REFUSE
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.runtime import (
    AnthropicProvider,
    FallbackLLMProvider,
    LLMProvider,
    LLMResponse,
    OpenAICompatProvider,
    StatelessAgentRunner,
    get_shared_http_client,
)
from odysseus.memory import MemoryStore


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    kw: dict[str, Any] = {
        "telegram_token": "t",
        "owner_id": 1,
        "exa_api_key": "e",
        "anthropic_api_key": "k",
        "data_dir": tmp_path,
        "stop_grace_s": 0.1,
    }
    kw.update(overrides)
    return Settings(**kw)


# --- 1. Shared HTTP pool & provider lifecycle ---------------------------------------------------


def test_shared_http_client_reused_and_survives_single_close():
    async def _run() -> None:
        shared = get_shared_http_client()
        anth = AnthropicProvider("k-anth")
        oai = OpenAICompatProvider("k-oai")
        try:
            assert await anth._http() is shared
            assert await oai._http() is shared
            await anth.close()
            assert not shared.is_closed
            assert await oai._http() is shared
            assert not (await oai._http()).is_closed
        finally:
            await oai.close()

        custom = httpx.AsyncClient()
        anth_custom = AnthropicProvider("k-custom", http_client=custom)
        assert await anth_custom._http() is custom
        await anth_custom.close()
        assert custom.is_closed

    asyncio.run(_run())


def test_fallback_provider_precomputes_route_params():
    class _MinimalProv(LLMProvider):
        async def complete(self, *, model, system, messages, tools, max_tokens=4096):  # type: ignore[override]
            return LLMResponse(text="minimal")

    class _StreamingProv(LLMProvider):
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None, cache=True):  # type: ignore[override]
            if on_delta is not None:
                await on_delta("hi")
            return LLMResponse(text="stream")

    fb = FallbackLLMProvider([("min", _MinimalProv(), "m1"), ("stream", _StreamingProv(), "m2")])
    assert fb._route_params[0] == {"model", "system", "messages", "tools", "max_tokens"}
    assert "on_delta" in fb._route_params[1] and "cache" in fb._route_params[1]

    async def _run() -> None:
        async def _delta(_chunk: str) -> None:
            return None

        resp = await fb.complete(model="m1", system="", messages=[], tools=[], on_delta=_delta)
        assert resp.text == "minimal"

    asyncio.run(_run())


# --- 2. O(1) append_message instead of replace_messages on clean history -------------------------


def test_runner_appends_single_turn_without_replace_messages(tmp_path: Path):
    db = UnifiedDB(tmp_path / "runtime.sqlite")
    try:
        append_calls: list[tuple[str, str]] = []
        replace_calls = 0
        orig_append = db.append_message
        orig_replace = db.replace_messages

        def spy_append(tenant_id: str, session_id: str, role: str, content: Any, tokens: int = 0) -> int:
            append_calls.append((session_id, role))
            return orig_append(tenant_id, session_id, role, content, tokens=tokens)

        def spy_replace(tenant_id: str, session_id: str, messages: list[dict[str, Any]]) -> None:
            nonlocal replace_calls
            replace_calls += 1
            return orig_replace(tenant_id, session_id, messages)

        db.append_message = spy_append  # type: ignore[method-assign]
        db.replace_messages = spy_replace  # type: ignore[method-assign]

        class _StubProvider(LLMProvider):
            async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None, cache=True):  # type: ignore[override]
                return LLMResponse(text="ack", usage={"input_tokens": 12, "output_tokens": 4})

        journal = Journal(tmp_path / "journal.jsonl")
        runner = StatelessAgentRunner(
            _settings(tmp_path),
            journal,
            [],
            persist=True,
            db=db,
            provider=_StubProvider(),
            tenant_id="1",
        )

        async def _quiet(_t: str) -> None:
            return None

        async def _run() -> None:
            out1 = await runner.run("hello", _quiet)
            out2 = await runner.run("follow up", _quiet)
            assert out1.status == "done" and out1.text == "ack"
            assert out2.status == "done" and out2.text == "ack"

        asyncio.run(_run())

        sid = runner.session_id
        assert sid is not None
        assert replace_calls == 0
        assert append_calls == [(sid, "user"), (sid, "assistant"), (sid, "user"), (sid, "assistant")]
        stored = db.load_messages("1", sid)
        assert [m["role"] for m in stored] == ["user", "assistant", "user", "assistant"]
        assert stored[0]["content"] == "hello" and stored[2]["content"] == "follow up"
    finally:
        db.close()


# --- 3. Throttled stream scrubbing & say_long scrubbing ------------------------------------------


class _CaptureChat:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.drafts: list[tuple[int, str]] = []
        self.asks: list[tuple[str, str]] = []
        self.refers: str | None = None

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def draft(self, draft_id: int, text: str) -> None:
        self.drafts.append((draft_id, text))

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        self.asks.append((text, approval_id))


def test_conversation_on_text_throttles_scrubbing_and_scrubs_say_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    feed_calls = 0
    orig_feed = redact.StreamingThinkScrubber.feed

    def counted_feed(self: redact.StreamingThinkScrubber, snapshot: str) -> str:
        nonlocal feed_calls
        feed_calls += 1
        return orig_feed(self, snapshot)

    monkeypatch.setattr(redact.StreamingThinkScrubber, "feed", counted_feed)

    secret = "sk-ant-api03-supersecret1234567890"
    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    settings = _settings(tmp_path)

    class _BurstRunner:
        session_id = "sess_burst"
        context_tokens = 10
        compacted = False
        stuck_why = ""
        day_room = None
        resumed = False
        estimate = 0.0

        def within(self, _l: Any, _w: Any) -> None:
            return None

        async def forget_session(self) -> None:
            return None

        async def run(self, prompt: str, on_text: Any, preamble: Any = None, **_kw: Any) -> Outcome:
            assert on_text is not None
            # Emit 40 rapid snapshots containing <think> and an API key.
            prefix = "<think>internal chain of thought</think>"
            for i in range(1, 41):
                await on_text(prefix + f"Draft step {i} token key={secret}")
            # Final outcome forces a long message to trigger say_long.
            return Outcome(
                status="done",
                text="<think>hidden</think>" + ("word " * 1200) + f" key={secret}",
                cost_usd=0.01,
                turns=1,
            )

    conv = Conversation(settings, journal, Ledger(journal), _BurstRunner(), MemoryStore(tmp_path / "memory"), gate=gate)
    chat = _CaptureChat()

    async def _run() -> None:
        await conv.handle(1, "go", chat)
        await conv.wait()

    asyncio.run(_run())

    # Throttle must skip scrubbing most intermediate deltas inside the 0.8s draft interval:
    # first word triggers 1 scrub (establishing shown["words"]=True & shown["text"]), then remaining 39 are skipped.
    assert feed_calls <= 3, f"expected throttled scrub count <= 3, got {feed_calls}"
    # Neither drafts nor sent chunks may ever leak <think> text or the raw secret (even in say_long).
    all_out = [txt for _did, txt in chat.drafts] + chat.sent
    assert all_out
    for msg in all_out:
        assert "internal chain of thought" not in msg
        assert "hidden" not in msg
        assert secret not in msg
    assert any("[REDACTED]" in msg for msg in chat.sent)


# --- 4. UnifiedDB read-only connection pool & decoded vector cache -------------------------------


def test_unified_db_ro_pool_and_vector_cache_invalidation(tmp_path: Path):
    def _embed(text: str) -> list[float]:
        low = text.lower()
        return [
            1.0 if "alpha" in low else 0.0,
            1.0 if "beta" in low else 0.0,
            1.0 if "gamma" in low else 0.0,
        ]

    db = UnifiedDB(tmp_path / "mem.sqlite", embedder=_embed)
    try:
        m1 = db.save_memory("t1", "Alpha milestone note", kind="fact")
        db.save_memory("t1", "Beta launch plan", kind="fact")

        # Read paths use bounded mode=ro pool for file DBs.
        hits = db.search_memory("t1", "alpha", limit=5)
        assert hits and hits[0]["id"] == m1
        assert len(db._ro_all) >= 1

        # Second search reuses decoded _mem_cache for tenant "t1".
        cached_entry = db._mem_cache.get("t1")
        assert cached_entry is not None
        assert len(cached_entry) == 2

        # save_memory invalidates tenant cache; new entry is reflected on next search.
        m3 = db.save_memory("t1", "Gamma priority item", kind="fact")
        assert "t1" not in db._mem_cache
        gamma_hits = db.search_memory("t1", "gamma", limit=5)
        assert gamma_hits and gamma_hits[0]["id"] == m3
        assert len(db._mem_cache["t1"]) == 3

        # delete_memory invalidates tenant cache and removes deleted vector from results.
        assert db.delete_memory("t1", m3)
        assert "t1" not in db._mem_cache
        post_del_ids = {h["id"] for h in db.search_memory("t1", "gamma alpha beta", limit=10)}
        assert m3 not in post_del_ids and m1 in post_del_ids
    finally:
        db.close()

    assert db._ro_all == []
    assert db._mem_cache == {}


# --- 5. Gate stat-cached deny.json sync ----------------------------------------------------------


def test_gate_stat_cached_deny_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    deny_path = tmp_path / "deny.json"
    deny_path.write_text(json.dumps(["bad_tool"]), encoding="utf-8")

    read_calls = 0
    orig_read_text = Path.read_text

    def counted_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self == deny_path:
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)

    gate = Gate(Journal(tmp_path / "journal.jsonl"))
    gate.set_deny_file(deny_path)
    assert read_calls == 1

    for _ in range(10):
        assert gate.decide("bad_tool", {}) == REFUSE
    # Repeated decide() calls with unchanged stat must not re-read deny.json from disk.
    assert read_calls == 1

    # Modifying deny.json updates mtime_ns/size and forces immediate reload.
    deny_path.write_text(json.dumps(["bad_tool", "second_tool_rule"]), encoding="utf-8")
    assert gate.decide("second_tool_rule", {}) == REFUSE
    assert read_calls == 2


# --- 6. Journal binary tail seek cold load on >600 KB file ---------------------------------------


def test_journal_cold_read_tail_binary_seek(tmp_path: Path):
    jpath = tmp_path / "large.jsonl"
    padding = "x" * 200
    now = time.time()
    with jpath.open("w", encoding="utf-8") as f:
        for i in range(3000):
            f.write(json.dumps({"ts": round(now - 3000 + i, 3), "kind": "step", "seq": i, "pad": padding}) + "\n")

    assert jpath.stat().st_size > 600 * 1024

    j = Journal(jpath)
    tail = j.read_tail(15)
    assert len(tail) == 15
    assert [r["seq"] for r in tail] == list(range(2985, 3000))


# --- 7. Max-perf uncorked pools, mixed read+write waves, parallel lookups & PRAGMAs ------------


def test_uncorked_pool_limits_constants_and_review_shared_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from odysseus import apps as apps_mod
    from odysseus import conversation as conv_mod
    from odysseus import review as review_mod
    from odysseus import web as web_mod

    client = get_shared_http_client()
    limits = client._transport._pool
    assert limits._max_connections == 256
    assert limits._max_keepalive_connections == 128

    assert apps_mod.EACH_AT_ONCE == 24
    assert apps_mod.ARCHIVE_AT_ONCE == 20
    assert web_mod.MANY_PER_S == 20
    assert conv_mod.DRAFT_INTERVAL_S == 0.35
    assert conv_mod.MAX_WAITING == 25
    assert _settings(tmp_path).background_jobs == 6

    captured: dict[str, Any] = {}

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.update(kw)

    import anthropic
    monkeypatch.setattr(anthropic, "AsyncAnthropic", _FakeAnthropic)
    call_fn = review_mod.anthropic_call("test-key")
    call_fn.warm()
    assert isinstance(captured.get("http_client"), anthropic.DefaultAsyncHttpxClient)


def test_unified_db_uncorked_ro_pool_and_memory_pragmas(tmp_path: Path):
    db = UnifiedDB(tmp_path / "fast.sqlite")
    try:
        assert db._ro_pool.maxsize == 32
        with db._read_conn() as conn:
            temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
            assert temp_store == 2  # MEMORY
        assert len(db._ro_all) >= 1
    finally:
        db.close()


def test_runner_executes_mixed_read_waves_concurrently_around_sequential_write(tmp_path: Path):
    from odysseus.gate import ALLOW
    from odysseus.kernel.registry import CHANGE, READ, CapabilityRegistry
    from odysseus.kernel.runtime import ToolCall

    j = Journal(tmp_path / "j.jsonl")
    gate = Gate(j)
    reg = CapabilityRegistry()
    events: list[tuple[str, str]] = []
    active_reads = 0
    max_concurrent_reads = 0

    def _make_reader(name: str):
        @reg.capability(name, f"Read {name}", {"type": "object", "properties": {}}, risk=READ, decide=ALLOW)
        async def _fn(_args: dict[str, Any]) -> dict[str, Any]:
            nonlocal active_reads, max_concurrent_reads
            active_reads += 1
            max_concurrent_reads = max(max_concurrent_reads, active_reads)
            events.append(("start", name))
            await asyncio.sleep(0.03)
            events.append(("end", name))
            active_reads -= 1
            return {"content": [{"type": "text", "text": name}]}
        return _fn

    for rname in ("web_search", "web_read", "recall", "mail_search"):
        _make_reader(rname)

    @reg.capability("write_c", "Mutate", {"type": "object", "properties": {}}, risk=CHANGE, decide=ALLOW, describe=lambda _a: "Mutate")
    async def write_c(_args: dict[str, Any]) -> dict[str, Any]:
        assert active_reads == 0, "mutating call must wait for prior read wave to complete"
        events.append(("start", "write_c"))
        await asyncio.sleep(0.01)
        events.append(("end", "write_c"))
        return {"content": [{"type": "text", "text": "write_c"}]}

    reg.bind(gate, register_rules=True)

    class _WaveProv(LLMProvider):
        def __init__(self) -> None:
            self.turn = 0

        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None, cache=True):  # type: ignore[override]
            self.turn += 1
            if self.turn == 1:
                names = ("web_search", "web_read", "write_c", "recall", "mail_search")
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(f"id_{n}", n, {}) for n in names],
                    stop_reason="tool_use",
                    usage={"input_tokens": 50, "output_tokens": 20},
                    raw_content=[{"type": "tool_use", "id": f"id_{n}", "name": n, "input": {}} for n in names],
                )
            return LLMResponse(text="done", usage={"input_tokens": 60, "output_tokens": 5})

    runner = StatelessAgentRunner(_settings(tmp_path), j, reg, gate=gate, persist=False, provider=_WaveProv(), tenant_id="1")

    async def _run() -> None:
        out = await runner.run("run wave", lambda _t: asyncio.sleep(0))
        assert out.status == "done" and out.text == "done"

    asyncio.run(_run())
    assert max_concurrent_reads == 2
    write_start = events.index(("start", "write_c"))
    write_end = events.index(("end", "write_c"))
    assert events.index(("end", "web_search")) < write_start
    assert events.index(("end", "web_read")) < write_start
    assert write_end < events.index(("start", "recall"))
    assert write_end < events.index(("start", "mail_search"))


def test_apps_found_by_id_and_brief_guest_search_run_in_parallel(tmp_path: Path):
    from datetime import datetime, timedelta
    from odysseus.apps import Apps
    from odysseus.brief import Briefer

    # 1. Apps._on_accounts FOUND_BY_ID tries both accounts concurrently
    class _MultiAcctBackend:
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_in_flight = 0

        def accounts(self, toolkit: str) -> list[dict[str, str]]:
            return [{"id": "a1", "name": "work"}, {"id": "a2", "name": "personal"}]

        def execute(self, slug: str, arguments: dict[str, Any], account: str = "") -> Any:
            import time as _t
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            _t.sleep(0.03)
            self.in_flight -= 1
            if account == "a1":
                raise RuntimeError("404 not found")
            return {"messageId": "m_ok", "sender": "bob@x.com", "subject": "Hi", "messageText": "Found body"}

        def connected(self) -> dict[str, bool]:
            return {"gmail": True, "googlecalendar": True}

        def connect_link(self, toolkit: str, _name: str = "") -> str:
            return "https://connect.example"

    j = Journal(tmp_path / "j.jsonl")
    be = _MultiAcctBackend()
    apps = Apps(be, j)
    h = apps.handlers()

    async def _run_apps() -> None:
        res = await h["mail_read"]({"message_id": "m_ok"})
        assert not res.get("is_error") and "Found body" in res["content"][0]["text"]

    asyncio.run(_run_apps())
    assert be.max_in_flight == 2

    # 2. Briefer._brief searches all guests concurrently
    guest_in_flight = 0
    guest_max_in_flight = 0

    async def _search(_args: dict[str, Any]) -> dict[str, Any]:
        nonlocal guest_in_flight, guest_max_in_flight
        guest_in_flight += 1
        guest_max_in_flight = max(guest_max_in_flight, guest_in_flight)
        await asyncio.sleep(0.03)
        guest_in_flight -= 1
        return {"content": [{"type": "text", "text": "Bio"}]}

    now_dt = datetime(2026, 12, 14, 10, 0)
    ev = {
        "id": "ev_1",
        "summary": "Founder Sync",
        "start": {"dateTime": (now_dt + timedelta(minutes=25)).isoformat()},
        "end": {"dateTime": (now_dt + timedelta(minutes=55)).isoformat()},
        "attendees": [
            {"email": "a@acme.io", "displayName": "Alice"},
            {"email": "b@beta.io", "displayName": "Bob"},
        ],
    }

    async def _events(_a: datetime, _b: datetime) -> list[dict[str, Any]]:
        return [ev]

    async def _brief_run(_p: str) -> tuple[str, str, float]:
        return "done", "Brief summary", 0.01

    async def _send(_txt: str) -> None:
        return None

    briefer = Briefer(_events, _brief_run, _send, j, Ledger(j), 100.0, now=lambda: now_dt, search=_search)
    assert asyncio.run(briefer.tick()) == 1
    assert guest_max_in_flight == 2
