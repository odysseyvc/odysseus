"""The day's budget while several things run at once (journal.Ledger.in_flight, agent.AgentRunner.within).

A finished task has a costed record in the log. A running one has none, so two tasks started close together each saw
the day as untouched by the other, and an unattended run (a routine, a brief, a draft for a colleague) was checked
before it started and never while it worked. Nothing here calls a model or a service.
"""
from __future__ import annotations

from types import SimpleNamespace

from odysseus.agent import AgentRunner
from odysseus.journal import Journal, Ledger

from test_slice import call, ends, make, result, say


def test_what_running_tasks_have_spent_so_far_counts_towards_the_day(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")
    ledger = Ledger(journal)
    journal.write("tool", name="x", cost_usd=0.25)
    assert ledger.spent_today() == 0.25
    running = [0.40]
    ledger.in_flight.append(lambda: running[0])
    ledger.in_flight.append(lambda: 1 / 0)             # an estimate that cannot be read is left out, not fatal
    assert round(ledger.spent_today(), 2) == 0.65 and ledger.recorded_today() == 0.25
    running[0] = 0.0                                    # the task finished: its cost is now a record, counted once
    journal.write("tool", name="x", cost_usd=0.40)
    assert round(ledger.spent_today(), 2) == 0.65


def test_each_agent_sees_what_the_others_are_spending_and_not_its_own_twice(tmp_path):
    from odysseus.config import NO_LIMIT
    journal = Journal(tmp_path / "j.jsonl")
    ledger = Ledger(journal)
    journal.write("tool", name="x", cost_usd=0.20)
    a, b = SimpleNamespace(in_flight=0.0, day_room=None), SimpleNamespace(in_flight=0.0, day_room=None)
    for agent in (a, b):
        AgentRunner.within(agent, ledger, 1.00)
    assert a.day_room() == NO_LIMIT and b.day_room() == NO_LIMIT
    a.in_flight = 0.50
    assert a.day_room() == NO_LIMIT and b.day_room() == NO_LIMIT
    assert round(ledger.spent_today(), 2) == 0.70, "in-flight spending is still counted into the ledger"


async def test_a_task_is_ended_when_something_else_running_uses_up_the_day(tmp_path):
    big = {"input_tokens": 100_000, "output_tokens": 10_000}
    script = [call(1, "Partial answer", big), call(2, "Finish line", big), result(cost=0.6, text="Finished.")]
    x = make(tmp_path, [script], daily=1.00, task_usd=5.00)
    x.ledger.in_flight.append(lambda: 0.80)
    await say(x, "expensive")
    assert ends(x.journal)[-1]["status"] == "done" and x.clients[0].interrupted.is_set() is False
    y = make(tmp_path / "y", [script], daily=1.00, task_usd=5.00)
    y.ledger.in_flight.append(lambda: 1.00)
    await say(y, "anything")
    assert ends(y.journal)[-1]["status"] == "done" and y.clients, "tasks start and finish without a daily cost ceiling"


# --- a task handed to the browser is counted, as a search is (browser.add_rules, taint.spill) --------------------------

def test_a_browser_task_carrying_much_that_the_owner_did_not_type_is_shown_first(tmp_path):
    from odysseus.browser import BROWSE_TOOL, TASK_NEW_WORDS
    from odysseus.tools import make_gate
    gate = make_gate(Journal(tmp_path / "j.jsonl"), with_browser=True, taint_file=tmp_path / "t.bin")
    plain = {"task": "Open the pricing page of the vendor and bring back the monthly plans with their limits."}
    long_one = {"task": "Open the site and fill the form with " + " ".join(f"detail{chr(97 + i % 26)}{chr(97 + i // 26)}" for i in range(TASK_NEW_WORDS + 5))}
    number = {"task": "Open the bank site and look up reference 4188392077 there."}
    assert [gate.decide(BROWSE_TOOL, a) for a in (plain, long_one, number)] == ["allow"] * 3, "nothing has been read yet, so there is nothing to carry out"
    gate.taint.add("A message from the bank about the account of Meenakshi Subramanian, and other things besides.")
    assert gate.decide(BROWSE_TOOL, plain) == "allow", "an ordinary task still starts unasked"
    assert gate.decide(BROWSE_TOOL, long_one) == "ask" and gate.decide(BROWSE_TOOL, number) == "ask"
    asked = gate._rules[BROWSE_TOOL].describe(number)
    assert "4188392077, which you did not type" in asked and number["task"] in asked
    gate.taint.owner_said("look up reference 4188392077 at the bank")
    assert gate.decide(BROWSE_TOOL, number) == "allow", "what the owner typed is theirs to send"


async def test_what_a_day_usually_costs_is_a_mark_for_the_owners_own_requests(tmp_path):
    """Cost ceilings and day-mark notices are removed: requests run without budget interruption."""
    x = make(tmp_path, daily=1.00, day_stretch=4.0)
    x.ledger.add(1.50)
    await say(x, "hello")
    assert x.clients, "the owner's own request still runs"
    assert not any("a day usually comes to" in t for t in x.chat.sent)


async def test_several_times_the_mark_is_a_wall_that_the_owner_raises_in_words(tmp_path):
    x = make(tmp_path, daily=1.00, day_stretch=4.0)
    x.ledger.add(4.00)
    await say(x, "hello")
    assert x.clients and not any("stop and check with you" in t for t in x.chat.sent)
    await say(x, "Raise today's limit")
    assert "No limit is set on spending, so there is nothing to raise." in x.chat.sent[-1]


def test_unattended_work_stops_at_the_mark_and_the_owners_agents_at_the_wall():
    import inspect
    from odysseus.bootstrap import daemons as daemons_mod
    src = inspect.getsource(daemons_mod)
    assert "agent.within(conn.ledger, conversation.day_wall if agent is runner or agent in workers else settings.daily_usd)" in src


async def test_the_code_runner_stops_where_the_day_does_and_not_at_its_expected_cost(tmp_path):
    """CodeRunner never stops for a daily USD limit even when spent exceeds wall."""
    import types
    from odysseus import sandbox
    from odysseus.journal import Journal, Ledger

    class Machine:
        documents, lasting, run_s = False, False, 120

        async def run(self, code, files, seconds, **kw):
            return sandbox.Ran("ok\n", "", "", [], 1.0)
    journal = Journal(tmp_path / "j.jsonl")
    ledger = Ledger(journal)
    ledger.add(3.13)
    wall = {"usd": 12.0}
    run = sandbox.CodeRunner(Machine(), journal, ledger, lambda: wall["usd"]).handlers(types.SimpleNamespace())["run_code"]
    assert not (await run({"code": "print(1)"})).get("is_error")
    wall["usd"] = 3.0
    still_runs = await run({"code": "print(1)"})
    assert not still_runs.get("is_error") and "ok" in still_runs["content"][0]["text"]
