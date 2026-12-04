"""What each model call was sent and wrote, recorded as the call ENDS.

The agent library hands over a message object whose counts are those of the call's start, when a handful of words have
been written. Measured on 4 December 2026: the journal held 5,243 output tokens for a run that wrote 26,529, and the
estimate of a task's cost missed a quarter of it. The stream itself says the true figure at the end of each call. The
stand-in below sends what the real stream sends: a start with the opening counts, the message object, then the final
count and a stop.
"""
from __future__ import annotations

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock
from claude_agent_sdk.types import StreamEvent

from odysseus.agent import AgentRunner, estimate_usd
from odysseus.config import Settings
from odysseus.journal import Journal, Ledger
from tests.test_slice import FakeClient, result

MODEL = "claude-sonnet-5-5"


def event(body, parent=None):
    return StreamEvent(uuid="u", session_id="s", event=body, parent_tool_use_id=parent)


def one_call(key, read=0, written=0, fresh=3, out=500, model=MODEL, parent=None, stop=True):
    """One model call as the stream gives it. The message object in the middle says 2 output tokens, as the real one does."""
    start = {"input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": written, "output_tokens": 2}
    return [event({"type": "message_start", "message": {"id": key, "model": model, "usage": dict(start)}}, parent),
            AssistantMessage(content=[TextBlock(text=f"step {key}")], model=model, message_id=key, usage=dict(start), parent_tool_use_id=parent),
            event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": out}}, parent),
            *([event({"type": "message_stop"}, parent)] if stop else [])]


def runner(tmp_path, script, **kw):
    settings = Settings(telegram_token="t", owner_id=1, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path, model=MODEL)
    journal = Journal(tmp_path / "journal.jsonl")
    return AgentRunner(settings, journal, object(), client_factory=lambda options=None: FakeClient([script], options=options, **kw)), journal


async def quiet(_):
    pass


def lines(journal):
    return [r for r in journal.read() if r["kind"] == "model_call"]


async def test_each_call_is_recorded_as_it_ends_with_what_it_really_wrote(tmp_path):
    r, journal = runner(tmp_path, [*one_call("a", written=14000, out=400), *one_call("b", read=14000, written=900, out=1200), result(cost=0.06)])
    out = await r.run("hi", quiet)
    assert out.tokens == {"tokens_in": 6, "tokens_cache_read": 14000, "tokens_cache_write": 14900, "tokens_out": 1600}, "the task's totals are the final counts"
    first, second = lines(journal)
    assert (first["n"], first["first"], first["tokens_out"], first["tokens_cache_write"], first["tokens_cache_read"]) == (1, True, 400, 14000, 0)
    assert (second["n"], second["first"], second["tokens_out"], second["tokens_cache_write"], second["tokens_cache_read"]) == (2, False, 1200, 900, 14000)
    assert first["model"] == MODEL and "finished" not in first
    assert out.turns == 2, "a call seen in the stream and as a message is still one call"


async def test_the_estimate_of_a_task_prices_the_output_it_used_to_miss(tmp_path):
    r, journal = runner(tmp_path, [*one_call("a", read=10000, out=5000), result(cost=0.05)])
    await r.run("hi", quiet)
    true = estimate_usd(MODEL, {"input_tokens": 3, "cache_read_input_tokens": 10000, "output_tokens": 5000})
    at_start = estimate_usd(MODEL, {"input_tokens": 3, "cache_read_input_tokens": 10000, "output_tokens": 2})
    assert r.estimate == pytest.approx(true) and r.estimate > 40 * at_start
    assert lines(journal)[0]["estimated_usd"] == pytest.approx(true, abs=1e-6)


async def test_a_message_that_arrives_after_its_call_ended_does_not_put_the_early_count_back(tmp_path):
    a = one_call("a", out=700)
    r, journal = runner(tmp_path, [a[0], a[2], a[3], a[1], result()])        # start, final count, stop, and only then the message object
    out = await r.run("hi", quiet)
    assert out.tokens["tokens_out"] == 700 and len(lines(journal)) == 1


async def test_a_call_cut_short_is_written_down_with_what_it_had_reached(tmp_path):
    r, journal = runner(tmp_path, [*one_call("a", out=300), *one_call("b", out=90, stop=False), result()])
    await r.run("hi", quiet)
    assert [(c["n"], c["tokens_out"], c.get("finished", True)) for c in lines(journal)] == [(1, 300, True), (2, 90, False)]


async def test_a_helpers_calls_are_counted_at_their_own_price_and_marked(tmp_path):
    small = "claude-haiku-5-5"
    r, journal = runner(tmp_path, [*one_call("a", out=100), *one_call("h", out=4000, model=small, parent="tool-1"), result()])
    await r.run("hi", quiet)
    mine, helper = lines(journal)
    assert helper["helper"] is True and helper["model"] == small and "helper" not in mine
    assert helper["estimated_usd"] == pytest.approx(estimate_usd(small, {"input_tokens": 3, "output_tokens": 4000}), abs=1e-6)


async def test_a_client_that_sends_no_stream_counts_is_recorded_as_before(tmp_path):
    said = AssistantMessage(content=[TextBlock(text="Hello.")], model="m", message_id="m1", usage={"input_tokens": 4, "output_tokens": 7})
    r, journal = runner(tmp_path, [said, result()])
    out = await r.run("hi", quiet)
    assert out.tokens["tokens_out"] == 7 and lines(journal) == []


async def test_a_call_line_is_never_counted_as_money_by_the_ledger(tmp_path):
    r, journal = runner(tmp_path, [*one_call("a", out=5000), result(cost=0.05)])
    await r.run("hi", quiet)
    assert lines(journal) and Ledger(journal).recorded_today() == 0.0, "the ledger counts the task's own line, which this runner does not write"
