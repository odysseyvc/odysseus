"""With no figure set, money stops nothing, refuses nothing and asks nothing (the owner's word, 4 December 2026).

Every test here builds its settings with nothing said about money, which is how the program starts. What a limit does
when the owner sets one is proved where it always was (test_usable, test_budget, test_safety_faults, test_schedule,
test_brief, test_leads, test_web, test_batch), with the figure given there explicitly. What still ends a task here is
what guards against a fault: the same call asked for over and over, and a count of steps only a runaway reaches.
Nothing here calls a model or a service.
"""
from __future__ import annotations

from types import SimpleNamespace

from odysseus.agent import AgentRunner
from odysseus.config import NO_LIMIT, Settings, limited, load
from odysseus.conversation import Conversation
from odysseus.journal import Journal, Ledger

from test_slice import OWNER, FakeChat, FakeClient, call, ends, result, say
from test_usable import ask, back

BIG = {"input_tokens": 1_000_000, "output_tokens": 100_000}        # about three dollars a call
MONEY_WORDS = ("limit", "stop and check", "most one task", "usually comes to", "budget", "carry on")


def unset(tmp_path, scripts):
    """A conversation as the program assembles it, from settings that say nothing about money."""
    settings = Settings(telegram_token="t", owner_id=OWNER, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path, stop_grace_s=0.2)
    journal = Journal(tmp_path / "journal.jsonl")
    ledger, clients = Ledger(journal), []

    def factory(options=None):
        clients.append(FakeClient(scripts, options=options))
        return clients[-1]
    runner = AgentRunner(settings, journal, tool_server=object(), client_factory=factory)
    conv = Conversation(settings, journal, ledger, runner)
    runner.within(ledger, conv.day_wall)
    return SimpleNamespace(conv=conv, journal=journal, ledger=ledger, runner=runner, clients=clients, chat=FakeChat(), settings=settings)


def test_with_nothing_set_there_is_no_limit_and_a_figure_in_the_settings_no_longer_puts_one_back(tmp_path):
    s = Settings(telegram_token="t", owner_id=OWNER, anthropic_api_key="k", exa_api_key="e")
    assert s.task_usd == s.daily_usd == NO_LIMIT and not limited(s.daily_usd) and limited(3.0)
    need = {"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e"}
    read = load({**need, "ODYSSEUS_TASK_USD": "0.50", "ODYSSEUS_DAILY_USD": "3"}, env_file=tmp_path / "none.env")
    assert read.task_usd == read.daily_usd == NO_LIMIT and read.member_daily_usd == 0.0, "a figure in the settings is no longer a limit"
    assert load({**need, "ODYSSEUS_DAILY_USD": "off"}, env_file=tmp_path / "none.env").daily_usd == NO_LIMIT
    assert s.max_turns * s.task_stretch >= 400, "the count of steps is a guard against a runaway, far past what a task that is getting somewhere takes"


async def test_a_task_runs_past_what_a_task_and_a_day_once_stopped_at_and_nothing_is_said_about_limits(tmp_path):
    long = [call(i, f"part {i}", BIG) for i in range(1, 31)] + [result(cost=90.0, text="All thirty parts.")]
    x = unset(tmp_path, [long, [call(40, "more", BIG), result(cost=93.0, text="And the next thing.")]])
    await say(x, "a very long piece of work")
    assert ends(x.journal)[-1]["status"] == "done" and ends(x.journal)[-1]["turns"] == 30, "thirty steps and ninety dollars: once ended at 2 dollars"
    assert x.chat.sent[-1].startswith("All thirty parts.") and x.ledger.spent_today() == 90.0, "the day stood at twelve dollars at most"
    await say(x, "and one more")
    assert ends(x.journal)[-1]["status"] == "done" and x.chat.sent[-1].startswith("And the next thing.")
    assert not any(r["kind"] in ("limit", "refused", "day_mark") for r in x.journal.read()), "no mark was passed, nothing was refused, nothing was announced"
    assert not any(w in s for s in x.chat.sent for w in MONEY_WORDS), "and the owner was told nothing about money"
    assert [round(r["cost_usd"], 2) for r in ends(x.journal)] == [90.0, 3.0], "every cost is still on record"


async def test_status_says_nothing_of_money_and_raising_a_limit_says_there_is_none_and_the_cost_is_still_on_record(tmp_path):
    x = unset(tmp_path, [[call(1, "a", BIG), result(cost=20.0, text="Done.")]])
    await say(x, "something dear")
    await say(x, "/status")
    assert x.chat.sent[-1] == "Idle."
    await say(x, "raise today's limit")
    assert x.chat.sent[-1] == "No limit is set on spending, so there is nothing to raise."
    assert not any("$" in s for s in x.chat.sent) and ends(x.journal)[0]["cost_usd"] == 20.0 and x.ledger.spent_today() == 20.0, "measured, not shown"
    assert len(ends(x.journal)) == 1, "neither of those was a task"


async def test_status_says_nothing_of_money_even_where_a_test_builds_a_limit_in(tmp_path):
    from test_slice import make
    x = make(tmp_path, daily=3.0, day_stretch=4.0)
    await say(x, "/status")
    assert x.chat.sent[-1] == "Idle."


async def test_the_same_call_asked_for_three_times_still_ends_the_task(tmp_path):
    x = unset(tmp_path, [[ask(1), back(1), ask(2), back(2), ask(3), back(3), ask(4), result()]])
    await say(x, "find it")
    assert ends(x.journal)[-1]["status"] == "stuck" and ends(x.journal)[-1]["turns"] == 3
    assert "asking for the same thing over and over" in x.chat.sent[-1], "a loop is a fault, not a cost, and is stopped as before"
    assert [r.get("why") for r in x.journal.read() if r["kind"] == "limit"] == ["repeating"] and x.clients[0].interrupted.is_set()


async def test_a_task_that_goes_round_in_circles_without_repeating_itself_is_ended_by_the_count_of_steps(tmp_path):
    x = unset(tmp_path, [[call(i, f"round {i}") for i in range(1, 420)] + [result()]])
    await say(x, "wander")
    assert ends(x.journal)[-1]["status"] == "turn_limit" and ends(x.journal)[-1]["turns"] == 401, "four times a hundred steps, and no further"
    assert "the most one task may take" in x.chat.sent[-1] and "$" not in x.chat.sent[-1]


async def test_unattended_work_is_not_stopped_for_what_the_day_has_cost(tmp_path):
    from datetime import datetime
    from odysseus.brief import Briefer
    from odysseus.leads import Leads
    from odysseus.schedule import Scheduler, ScheduleStore
    from odysseus.watch import Watcher, WatchStore
    from test_schedule import Clock
    from test_watch import Backend, Chat, MAIL, NOW, mail_event
    daily = Settings(telegram_token="t", owner_id=OWNER, anthropic_api_key="k", exa_api_key="e").daily_usd
    journal = Journal(tmp_path / "journal.jsonl")
    ledger = Ledger(journal)
    ledger.add(500.0)               # far past the three dollars at which unattended work once stopped
    ran = []

    async def run(text, *more):
        ran.append(text)
        return "done", "Here is your summary.", 0.004
    # A routine.
    clock, chat = Clock(), FakeChat()
    store = ScheduleStore(tmp_path / "schedule.db", now=clock)
    store.add("routine", "Summarise the news.", "2026-11-17T10:00")
    await Scheduler(store, chat, journal, ledger, daily, run, now=clock).tick()
    assert ran == ["Summarise the news."] and not any("budget" in s for s in chat.sent), "the routine ran"
    # A watch on arriving mail.
    watches, heard = WatchStore(tmp_path / "watches.db", now=lambda: NOW), Chat()

    async def triage(text):
        ran.append("triage")
        return "done", "NO_REPLY", 0.002
    watches.add("Priya replies about lunch", "mail")
    watcher = Watcher(watches, Backend(), triage, heard, journal, ledger, daily, now=lambda: NOW)
    assert await watcher.on_event(mail_event()) == "quiet" and ran[-1] == "triage" and heard.sent == [], "the mail was checked against the watch"
    # People to ask about, before a meeting.
    async def find(text):
        ran.append("leads")
        return "done", "NO_REPLY", 0.01
    await Leads(find, journal, ledger, daily).find("Priya Nair", "Lumen Grid")
    assert ran[-1] == "leads"
    assert not any(r.get("reason") == "budget" for r in journal.read()), "nothing was skipped for money"


async def test_with_a_day_limit_set_a_watch_is_not_checked_past_it_and_the_owner_is_told(tmp_path):
    from test_watch import mail_event, rig
    x = rig(tmp_path)               # its day's figure is three dollars, given there
    x.store.add("Priya replies about lunch", "mail")
    x.ledger.add(3.0)
    assert await x.watcher.on_event(mail_event()) == "limited" and x.asked == []
    assert "Today's budget of $3.00 is used up" in x.chat.sent[-1]
