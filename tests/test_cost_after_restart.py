"""What a message is recorded as costing when a new client picks up a conversation that already exists.

The agent library reports cost as a running total. On the server, the first message after a restart in the middle of a
conversation was four times recorded with the whole earlier conversation's cost added to its own. The stand-in copies
that: a client that resumes reports a total that already holds what went before.
"""
from __future__ import annotations

from dataclasses import replace

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from odysseus.agent import AgentRunner, estimate_usd
from odysseus.config import Settings
from odysseus.journal import Journal

SETTINGS = Settings(telegram_token="t", owner_id=7, anthropic_api_key="k", exa_api_key="e")
USAGE = {"input_tokens": 1000, "output_tokens": 100}


def said(i):
    return AssistantMessage(content=[TextBlock(text=f"reply {i}")], model="m", message_id=f"msg-{i}", usage=USAGE)


def result(total):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="sess-1",
                         total_cost_usd=total, result="ok")


class Client:
    """Each query is answered by the next script. Nothing else is needed of the library here."""

    def __init__(self, scripts, options=None):
        self.scripts, self.options, self.n = scripts, options, 0

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def query(self, prompt):
        self.n += 1

    async def receive_response(self):
        for m in self.scripts[self.n - 1]:
            yield m


def runner_at(folder, scripts):
    made = []

    def factory(options=None):
        made.append(Client(scripts.pop(0), options))
        return made[-1]

    s = replace(SETTINGS, data_dir=folder)
    return AgentRunner(s, Journal(folder / "journal.jsonl"), None, client_factory=factory, persist=True), s


async def say(runner):
    async def nothing(*a, **k):
        pass
    return await runner.run("hello", nothing)


async def test_the_first_message_after_a_restart_is_not_charged_the_conversation_that_went_before(tmp_path):
    first, s = runner_at(tmp_path, [[[said(1), result(0.30)], [said(2), result(0.50)]]])
    assert (await say(first)).cost_usd == pytest.approx(0.30), "a new conversation: the total is its own"
    assert (await say(first)).cost_usd == pytest.approx(0.20), "then differences"

    # The program is started again. The new client's total already holds the 0.50 from before.
    second, _ = runner_at(tmp_path, [[[said(3), result(0.53)], [said(4), result(0.60)]]])
    assert second.resumed
    one_call = estimate_usd(s.model, USAGE)
    assert (await say(second)).cost_usd == pytest.approx(one_call), "priced from its own call, not 0.53"
    assert (await say(second)).cost_usd == pytest.approx(0.07), "differences again, from the total that message ended on"


async def test_a_client_that_starts_its_total_from_nothing_after_being_let_go_does_not_make_the_next_messages_free(tmp_path):
    runner, s = runner_at(tmp_path, [[[said(1), result(0.30)]], [[said(2), result(0.02)], [said(3), result(0.05)]]])
    assert (await say(runner)).cost_usd == pytest.approx(0.30)
    assert await runner.park()
    # The library was also seen to begin again from nothing. The old total must not swallow what follows.
    assert (await say(runner)).cost_usd == pytest.approx(estimate_usd(s.model, USAGE))
    assert (await say(runner)).cost_usd == pytest.approx(0.03)
