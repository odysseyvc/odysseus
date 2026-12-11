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
