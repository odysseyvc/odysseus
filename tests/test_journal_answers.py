"""Two questions the journal could not answer: did the owner see anything during a long tool call, and did an app
action come from the remembered list or from a fresh look-up.

The model and the chat are stand-ins. A long call is a pause in the stand-in's script, with the waits shortened.
"""
from __future__ import annotations

import asyncio

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

from odysseus import conversation as conversation_mod
from odysseus.conversation import progress_line, still_line

from test_slice import OWNER, FakeChat, FakeClient, delta, make, result, say
from test_used import FIND_FILE, READ, SHEET, UPDATE, conversation, first_task, rig

RESEARCH, SEARCH, BROWSE = "mcp__odysseus__research", "mcp__odysseus__web_search", "mcp__odysseus__browse"
LINE = "Researching this, which takes a few minutes..."
STILL = "Still researching this, which takes a few minutes..."


def asks(i, tool):
    return AssistantMessage(content=[ToolUseBlock(id=f"t{i}", name=tool, input={"question": f"q{i}"})], model="m", message_id=f"msg-{i}",
                            usage={"input_tokens": 10, "output_tokens": 10})


def back(i, failed=False):
    return UserMessage(content=[ToolResultBlock(tool_use_id=f"t{i}", content="what came back", is_error=failed)])


class Acting(FakeClient):
    """The stand-in client, with two more things a script may hold: a number of seconds to wait, as a tool call that is
    out would, and a function to call, as a tool that runs would."""

    async def receive_response(self):
        script = self.scripts[min(len(self.prompts) - 1, len(self.scripts) - 1)]
        for m in script:
            if isinstance(m, float):
                await asyncio.sleep(m)
            elif callable(m):
                await m()
            else:
                await asyncio.sleep(0)
                if isinstance(m, ResultMessage):
                    self.total = m.total_cost_usd
                yield m


class MessageChat(FakeChat):
    """A chat that cannot show a reply being written: a line is a message of its own."""

    def __init__(self):
        super().__init__()
        self.lines = []

    async def status(self, line):
        self.lines.append(line)

    async def draft(self, draft_id, text):
        pass


def world(tmp_path, monkeypatch, script, chat=None, most=3):
    monkeypatch.setattr(conversation_mod, "LONG_CALL_S", 0.06)
    monkeypatch.setattr(conversation_mod, "STILL_EVERY_S", 0.06)
    monkeypatch.setattr(conversation_mod, "LONG_LINES_MOST", most)
    x = make(tmp_path)
    x.runner._factory = lambda options=None: Acting([script], options=options)
    if chat is not None:
        x.chat = chat
    x.progress = lambda: [r for r in x.journal.read() if r["kind"] == "progress"]
    return x


def test_the_lines_are_fixed_words_from_the_tools_name():
    assert progress_line(RESEARCH) == LINE and still_line(LINE) == STILL
    assert still_line(progress_line(BROWSE)) == "Still opening the page..." and still_line("") == "Still working on it..."


async def test_during_a_long_call_the_owner_sees_what_is_being_done_and_then_that_it_is_still_going_up_to_a_cap(tmp_path, monkeypatch):
    x = world(tmp_path, monkeypatch, [asks(1, RESEARCH), 0.5, back(1), delta("Here it is."), result()])
    await say(x, "research the market for solar pumps")
    await x.conv.wait()
    lines = [text for _, text in x.chat.drafts if not text.startswith("Here")]
    assert lines == [LINE, STILL, STILL, STILL], "the line as the call begins, then one each interval, and no more than the cap"
    got = x.progress()
    assert [(r["line_kind"], r["tool"], r["sent"]) for r in got] == [("step", "research", "draft")] + [("still", "research", "draft")] * 3
    assert got[0]["seconds"] <= got[1]["seconds"] <= got[3]["seconds"] and got[1]["seconds"] >= 0.1, "seconds since the task began"
    assert not any(LINE in str(r) or "solar" in str(r) for r in got), "the journal keeps when and what kind, never the words"
    sent = len(x.chat.drafts)
    await asyncio.sleep(0.2)
    assert len(x.chat.drafts) == sent, "nothing more arrives once the task has ended"


async def test_a_call_that_comes_back_quickly_gets_no_further_line(tmp_path, monkeypatch):
    x = world(tmp_path, monkeypatch, [asks(1, SEARCH), back(1), asks(2, SEARCH), back(2), 0.3, delta("Done."), result()])
    await say(x, "look it up")
    await x.conv.wait()
    assert [text for _, text in x.chat.drafts if not text.startswith("Done")] == ["Searching the web..."]
    assert [r["line_kind"] for r in x.progress()] == ["step"], "the wait after the last call came back is the model's, and says nothing"


async def test_a_chat_that_shows_no_writing_is_sent_the_line_for_a_long_call_that_is_not_the_first_step(tmp_path, monkeypatch):
    chat = MessageChat()
    x = world(tmp_path, monkeypatch, [asks(1, SEARCH), back(1), asks(2, RESEARCH), 0.2, back(2), delta("Done."), result()], chat=chat, most=2)
    await say(x, "look it up and then research it")
    await x.conv.wait()
    assert chat.lines == ["Searching the web...", LINE, STILL], "the first step at once; the long one when it has run long; then that it goes on"
    assert [(r["line_kind"], r["tool"], r["sent"]) for r in x.progress()] == [("step", "web_search", "message"), ("long", "research", "message"),
                                                                              ("still", "research", "message")]


async def test_a_long_call_made_after_the_reply_has_begun_is_shown_under_the_words_already_written(tmp_path, monkeypatch):
    x = world(tmp_path, monkeypatch, [delta("I will look into it."), asks(1, RESEARCH), 0.1, back(1), result()], most=1)
    await say(x, "research it")
    await x.conv.wait()
    assert ("I will look into it.\n\n" + LINE) in [text for _, text in x.chat.drafts]
    assert [r["line_kind"] for r in x.progress()] == ["long"]


async def test_no_line_is_sent_while_a_question_is_waiting_for_the_owner(tmp_path, monkeypatch):
    x = world(tmp_path, monkeypatch, [delta("One moment."), asks(1, RESEARCH), 0.25, back(1), result()])
    x.conv._gate = type("G", (), {"pending": lambda self: ["a question"]})()        # stands in for a gate with a question out
    await say(x, "research it")
    await x.conv.wait()
    assert x.progress() == [] and not [t for _, t in x.chat.drafts if LINE in t]


# --- an app action: from the remembered list, or from a fresh look-up -------------------------------------------------

def runs(journal):
    return [(r["name"], r["tool"], r["remembered"]) for r in journal.read() if r["kind"] == "tool" and r.get("name") in ("app_run", "app_run_many") and r.get("ok")]


async def test_the_journal_says_whether_an_app_action_was_remembered_or_looked_up(tmp_path):
    x = rig(tmp_path)
    await first_task(x)
    assert runs(x.journal) == [("app_run", FIND_FILE, False), ("app_run", READ, False), ("app_run", UPDATE, False)], "looked up in this task: fresh"
    # A later task, after a restart: the same actions run with no look-up, from the list.
    y = rig(tmp_path)
    await y.run({"tool": READ, "arguments": {"spreadsheet_id": SHEET}})
    await y.many({"tool": READ, "each": [{"name": "one", "arguments": {"spreadsheet_id": SHEET}}, {"name": "two", "arguments": {"spreadsheet_id": SHEET}}]})
    assert runs(y.journal)[-2:] == [("app_run", READ, True), ("app_run_many", READ, True)]
    # Looked up again in this task: it is a fresh look-up once more, though it is also on the list.
    await y.find({"task": "read a Google Sheets spreadsheet"})
    await y.run({"tool": READ, "arguments": {"spreadsheet_id": SHEET}})
    assert runs(y.journal)[-1] == ("app_run", READ, False)
    y.anyapp.end_task()
    await y.run({"tool": READ, "arguments": {"spreadsheet_id": SHEET}})
    assert runs(y.journal)[-1] == ("app_run", READ, True), "the next task did not look it up"
    # With nothing kept between conversations, nothing is ever from a list.
    from odysseus.anyapp import AnyApp
    from test_used import Office
    bare = AnyApp(Office(), y.journal)
    assert bare.remembered(READ) is False


async def test_the_line_that_ends_a_task_counts_both(tmp_path):
    x = rig(tmp_path)
    await first_task(x)
    y = rig(tmp_path)

    async def from_the_list():
        await y.run({"tool": READ, "arguments": {"spreadsheet_id": SHEET}})
        await y.run({"tool": UPDATE, "arguments": {"spreadsheet_id": SHEET, "range": "Summary!A2", "values": [["food"]]}})

    async def looked_up():
        await y.find({"task": "find a file in Google Drive"})
        await y.run({"tool": FIND_FILE, "arguments": {"query": "Budget"}})
    conv, _ = conversation(tmp_path, y)
    conv._runner._factory = lambda options=None: Acting([[from_the_list, looked_up, result(text="Done.")], [result(text="Nothing to do.")]], options=options)
    await conv.handle(OWNER, "add food to the budget", FakeChat())
    await conv.wait()
    await conv.handle(OWNER, "thanks", FakeChat())
    await conv.wait()
    ends = [r for r in y.journal.read() if r["kind"] == "task_end"]
    assert [(r["app_remembered"], r["app_fresh"]) for r in ends] == [(2, 1), (0, 0)], "each task's own count"
