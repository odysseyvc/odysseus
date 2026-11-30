"""How what the program writes to the owner reads: the record under a reply, and an approval question.

The owner's words: "Keep replies polished, concise, and user-facing." Both are still written by code from what the
tools really did or would do. These tests hold the two things together: nothing a person cannot use is shown (an id, an
action's internal name, a setting in a service's code words), and nothing the owner is approving is left out.
"""
from __future__ import annotations

import re
from types import SimpleNamespace

from odysseus import plain
from odysseus.agent import VOICE_PROMPT
from odysseus.anyapp import APP_MANY, APP_RUN, AnyApp
from odysseus.apps import describe_send
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.agent import AgentRunner
from odysseus.journal import Journal, Ledger
from odysseus.memory import MemoryStore
from odysseus.tools import make_gate

from test_gate import ToolCallingClient
from test_slice import OWNER, FakeChat

SHEET_ID = "1kfxQ0pZr8sT4uVwXyZaBcDeFgHiJkLmNoPqRsTuVw"
FOLDER_ID = "1Yzn8sKq0LmNoPqRsTuVwXyZaBcDeFgHi"
TITLE = "House help attendance - November 2026"
ROWS = [["Date", "Day", "Brooming Room 1"]] + [[f"{d} Nov", "Mon", ""] for d in range(1, 31)]
CREATE = {"tool": "GOOGLESHEETS_CREATE_GOOGLE_SHEET1", "arguments": {"title": TITLE, "folder_id": FOLDER_ID}}
FILL = {"tool": "GOOGLESHEETS_VALUES_UPDATE", "arguments": {"spreadsheet_id": SHEET_ID, "range": "Sheet1!A1:K31", "value_input_option": "USER_ENTERED", "values": ROWS}}
DELETE = {"tool": "GOOGLESHEETS_DELETE_SHEET", "each": [{"name": "Healthcare", "arguments": {"sheet_id": 0, "spreadsheet_id": SHEET_ID}},
                                                        {"name": "AI", "arguments": {"sheet_id": 1794, "spreadsheet_id": SHEET_ID}}]}
ID_LIKE = re.compile(r"[A-Za-z0-9_\-]{20,}")
CODE_WORD = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")


def reads_plainly(text: str) -> bool:
    return not ID_LIKE.search(text) and not CODE_WORD.search(text) and not set("{}[]") & set(text)


def rig(tmp_path, judge=None):
    journal = Journal(tmp_path / "journal.jsonl")
    calls = []
    app = AnyApp(SimpleNamespace(execute=lambda slug, inputs, *which: calls.append((slug, inputs)) or {"ok": True}), journal)
    gate = make_gate(journal, anyapp=app, auto_small=True, authority=judge, taint_file=tmp_path / "taint.bin")
    h = app.handlers()
    return SimpleNamespace(journal=journal, app=app, gate=gate, calls=calls, run=gate.guarded(APP_RUN, h["app_run"]), many=gate.guarded(APP_MANY, h["app_run_many"]))


# --- the record under a reply -------------------------------------------------------------------------------------

async def test_a_sheet_made_and_filled_is_recorded_in_one_plain_line_and_the_journal_keeps_the_inputs(tmp_path):
    x = rig(tmp_path)
    await x.run(dict(CREATE))
    await x.run(dict(FILL))
    told = plain.record(x.app.pop_changes())
    assert told == f"Created sheet in Google Sheets: {TITLE}. Updated values in Google Sheets (31 rows). All of it ran without asking."
    assert reads_plainly(told) and "Brooming" not in told and "Sheet1" not in told and told.count("without asking") == 1
    kept = [r for r in x.journal.read() if r["kind"] == "tool" and r.get("name") == "app_run"]
    assert [r["inputs"] for r in kept] == [CREATE["arguments"], FILL["arguments"]], "every input is still on record, whole"


async def test_tabs_the_owner_named_are_recorded_by_name_with_the_reason_and_how_to_undo(tmp_path):
    async def judge(said, rules, action, read):
        return {"asked": "yes", "rule": 0, "reaches": "no", "undo": "yes", "how": "Restore from version history."}
    x = rig(tmp_path, judge)
    settings = Settings(telegram_token="t", owner_id=OWNER, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path, stop_grace_s=0.3)
    ToolCallingClient.requests, ToolCallingClient.handlers, ToolCallingClient.log = [(APP_MANY, DELETE)], {APP_MANY: x.many}, []
    runner = AgentRunner(settings, x.journal, object(), client_factory=lambda options=None: ToolCallingClient([[]], options=options), gate=x.gate)
    conv = Conversation(settings, x.journal, Ledger(x.journal), runner, MemoryStore(tmp_path / "memory"), gate=x.gate, anyapp=x.app)
    chat = FakeChat()
    await conv.handle(OWNER, "Delete the Healthcare and AI tabs in my Companies sheet.", chat)
    await conv.wait()
    assert chat.asks == [] and len(x.calls) == 2
    record = chat.sent[-1].split("\n\n")[-1]
    assert record == ("Done on your accounts: Deleted sheet in Google Sheets: Healthcare and AI. It ran without asking, as you asked. "
                      "To undo: restore from version history (the assistant's own suggestion).")
    assert reads_plainly(record)
    await conv.handle(OWNER, "/status", chat)
    assert chat.sent[-1].endswith("Today I did 1 thing without asking first, because you had named it or have a rule for it.")


def test_repeats_merge_and_a_long_record_is_capped_and_counted():
    assert plain.record(["archived a message"] * 3 + ["sent to priya@example.com: Lunch"]) == "Archived a message, 3 times. Sent to priya@example.com: Lunch."
    tabs = [plain.did("GOOGLESHEETS_VALUES_UPDATE", "Google Sheets", {"sheet_name": n, "values": [["a"]]}) for n in ("Health", "AI")]
    assert plain.record(tabs) == "Updated values in Google Sheets: Health and AI."
    one = plain.record(['did "Create note" in Attio without asking', "filed in Attio"])
    assert one == 'Did "Create note" in Attio. Filed in Attio. 1 of these ran without asking.'
    many = plain.record([f"put report {n} for the quarter in your Google Drive folder Reports" for n in range(12)])
    assert len(many) <= plain.RECORD_MOST + 20 and many.endswith("And 8 more.") and many.count("Put report") == 4
    assert plain.record(["x" * 900]).endswith("…") and len(plain.record(["x" * 900])) <= plain.RECORD_MOST + 2
    seventy = plain.did("GOOGLEDRIVE_MOVE_FILE", "Google Drive", names=[f"Notes {n}.pdf" for n in range(70)], times=70)
    assert seventy == "moved file in Google Drive: Notes 0.pdf, Notes 1.pdf, Notes 2.pdf, Notes 3.pdf and 66 more"


def test_an_id_is_never_in_the_record_and_with_no_name_the_kind_of_thing_is_all_that_is_said():
    assert plain.did("GOOGLEDRIVE_TRASH_FILE", "Google Drive", {"file_id": FOLDER_ID}) == "trashed file in Google Drive"
    assert plain.did("NOTION_UPDATE_PAGE", "Notion", {"page_id": "ab12", "properties": {"title": "Q4 plan"}}) == "updated page in Notion: Q4 plan"
    assert plain.named({"name": FOLDER_ID}) == "" and plain.named({"mode": "USER_ENTERED", "subject": " Lunch\non Friday "}) == "Lunch on Friday"
    assert plain.counted({"attendees": ["a@x.org", "b@x.org"]}) == "2 attendees" and plain.counted({"values": [["a"]]}) == "1 row"


# --- an approval question -------------------------------------------------------------------------------------------

async def test_a_question_about_deleting_shows_the_names_and_no_ids(tmp_path):
    x = rig(tmp_path)
    asked = x.app.describe_many(DELETE)
    assert asked == ("Do this 2 times in Google Sheets?\n\nDelete sheet\n\n1. Healthcare\n2. AI\n\n"
                     "The names are the assistant's own words for each one. Internal ids are not shown.")
    assert reads_plainly(asked)
    # One thing, and nothing in its inputs names it: the id is then all that says which, so it is shown, labelled.
    alone = x.app.describe({"tool": "GOOGLESHEETS_DELETE_SHEET", "arguments": {"sheet_id": 0, "spreadsheet_id": SHEET_ID}})
    assert alone.endswith(f"Delete sheet\n(Shown because nothing else here names the thing: its internal ids, sheet id 0; spreadsheet id {SHEET_ID})")
    named = x.app.describe({"tool": "GOOGLESHEETS_DELETE_SHEET", "arguments": {"title": "Healthcare", "spreadsheet_id": SHEET_ID}})
    assert named == "Do this in Google Sheets?\n\nDelete sheet\nTitle: Healthcare\n(1 internal id not shown.)"


def test_a_question_about_sending_still_shows_who_it_goes_to_and_every_word(tmp_path):
    body = "Hi Priya,\n\nThe wire reference is KX-88213-QT and the amount is Rs 4,50,000.\nUSER_ENTERED is a word in this message.\n\nAlex"
    mail = describe_send({"to": ["priya@example.com"], "cc": ["sam@example.org"], "subject": "Wire details", "body": body})
    assert "To: priya@example.com" in mail and "Cc: sam@example.org" in mail and "Subject: Wire details" in mail and body in mail
    x = rig(tmp_path)
    chat_message = x.app.describe({"tool": "SLACK_SEND_MESSAGE", "arguments": {"channel_name": "deal-team", "channel_id": "C024BE91L", "text": body, "parse_mode": "FULL_TEXT"}})
    assert "Channel name: deal-team" in chat_message and "KX-88213-QT" in chat_message and "Rs 4,50,000" in chat_message and "Alex" in chat_message
    assert "USER_ENTERED is a word in this message." in chat_message, "a code word inside the text of a message is content, and stays"
    assert "C024BE91L" not in chat_message and "FULL_TEXT" not in chat_message and "(1 internal id and 1 technical setting not shown.)" in chat_message
    unnamed = x.app.describe({"tool": "SLACK_SEND_MESSAGE", "arguments": {"channel_id": "C024BE91L", "text": body}})
    assert "its internal id, channel id C024BE91L" in unnamed, "where it goes is known only by an id: unsure, so kept, and labelled"
    rows = plain.inputs({"spreadsheet_title": "Expenses 2026", "values": [["16 Nov", "Lumen Cloud", "48.00", "USD"]]})
    assert "1. 16 Nov | Lumen Cloud | 48.00 | USD" in rows, "what is written, and an amount with its currency, is shown"
    people = plain.inputs({"event_title": "Lunch", "attendees": [{"email": "priya@example.com", "id": "u_9"}]})
    assert "priya@example.com" in people


# --- the model's own replies ------------------------------------------------------------------------------------------

def test_the_instructions_for_a_reply_carry_the_owners_rule_and_keep_what_must_always_be_said():
    for phrase in ("Lead with the answer, or with what changed", "Never restate the request", "A simple task gets a few lines",
                   "No raw results", "At most two", "never as a list of warnings", "Bullets or headings only when there are several parallel items"):
        assert phrase in VOICE_PROMPT, phrase
    for kept in ("Say what you could not do, or do not know, in one plain line each", "None of this removes what the owner must be told",
                 "what was sent, filed or changed, and where; what was not done", "words addressed to an assistant"):
        assert kept in VOICE_PROMPT, kept
