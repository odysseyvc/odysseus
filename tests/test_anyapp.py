"""Tests for reaching any app in the connector's catalogue from the chat.

The connector is replaced by a stand-in. These tests cover the sorting of
actions into reading, changing and reaching; when the owner is asked; how an
app gets connected from the chat; and what the owner is shown.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from odysseus.agent import AgentRunner, conversation_prompt
from odysseus.anyapp import APP_CONNECT, APP_FIND, APP_NOTE, APP_RUN, ONE_JOB, AnyApp, classify, toolkit_of
from odysseus.anyapp import SCHEMAS as SCHEMAS_OF_ANYAPP
from odysseus.apps import AppError
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.journal import Journal, Ledger
from odysseus.memory import MemoryStore
from odysseus.tools import make_gate, make_tool_server, routine_tools

from test_slice import OWNER, FakeChat, FakeClient, FakeSpec, result

APPEND = "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND"
SCHEMA = {"type": "object", "required": ["spreadsheetId", "values"], "properties": {"spreadsheetId": {"type": "string"}}}


class FakeConnector:
    def __init__(self, connected=False):
        self.connected, self.calls, self.links = connected, [], 0

    def find(self, task):
        return {"results": [{"primary_tool_slugs": [APPEND], "related_tool_slugs": ["GOOGLESHEETS_BATCH_GET", "GMAIL_FETCH_EMAILS", "GOOGLESHEETS_VALUES_UPDATE"]}],
                "tool_schemas": {APPEND: {"description": "Append values to a spreadsheet.", "input_schema": SCHEMA},
                                 "GOOGLESHEETS_BATCH_GET": {"description": "Read ranges.", "input_schema": SCHEMA},
                                 "GOOGLESHEETS_VALUES_UPDATE": {"description": "Overwrite a range.", "input_schema": None}},
                "toolkit_connection_statuses": [{"toolkit": "googlesheets", "has_active_connection": self.connected}]}

    def schemas(self, slugs):
        return {s: {"description": "Overwrite a range.", "input_schema": {"type": "object", "required": ["range"]}} for s in slugs}

    def lookup(self, name):
        table = {"sheets": [("googlesheets", "Google Sheets", self.connected), ("smartsheet", "Smartsheet", False)],
                 "googlesheets": [("googlesheets", "Google Sheets", self.connected)],
                 "notion": [("notion", "Notion", False), ("notion_mcp", "Notion MCP", False)], "gmail": [("gmail", "Gmail", True)]}
        return table.get(name.lower().replace(" ", "").replace("google", "google"), table.get(name.lower().split()[-1], []))

    def connect_link(self, toolkit):
        self.links += 1
        return f"https://connect.example/link/{toolkit}"

    def execute(self, slug, arguments):
        self.calls.append((slug, arguments))
        if not self.connected:
            raise AppError("No active connection found for toolkit(s) 'googlesheets' in this session.")
        return {"updatedRange": "Sheet1!A7:C7", "note": "Your verification code is 482913"}


def rig(tmp_path, **kw):
    journal = Journal(tmp_path / "journal.jsonl")
    backend = FakeConnector(**kw)
    anyapp = AnyApp(backend, journal)
    gate = make_gate(journal, anyapp=anyapp)
    h = anyapp.handlers()
    return SimpleNamespace(journal=journal, backend=backend, anyapp=anyapp, gate=gate, h=h, run=gate.guarded(APP_RUN, h["app_run"]))


def approving(x, approve=True):
    asked = []
    async def asker(approval):
        asked.append(approval.text)
        x.gate.resolve(approval.id, approve)
    x.gate.set_asker(asker)
    return asked


def call(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


# --- Sorting actions by their names ---------------------------------------------------

@pytest.mark.parametrize("slug, kind", [
    ("GOOGLESHEETS_BATCH_GET", "read"), ("GOOGLESHEETS_GET_SHEET_NAMES", "read"), ("GOOGLEDRIVE_FIND_FILE", "read"),
    ("NOTION_SEARCH_NOTION_PAGE", "read"), ("GITHUB_LIST_REPOSITORY_ISSUES", "read"),
    (APPEND, "change"), ("GOOGLESHEETS_VALUES_UPDATE", "change"), ("GOOGLESHEETS_SEARCH_AND_REPLACE", "reach"), ("GOOGLESHEETS_CLEAR_VALUES", "reach"),
    ("GMAILISH_MARK_AS_READ", "change"), ("TRACKER_SET_STATUS", "change"), ("SHEETS_READ_RANGE", "read"), ("ACME_RUN_WORKFLOW", "reach"),
    ("NOTION_CREATE_NOTION_PAGE", "change"), ("GOOGLESHEETS_BATCH_UPDATE", "change"), ("ACME_FROBNICATE_WIDGET", "change"),
    ("SLACK_SEND_MESSAGE", "reach"), ("GOOGLEDRIVE_ADD_FILE_SHARING_PREFERENCE", "reach"), ("GOOGLEDRIVE_DELETE_FILE", "reach"),
    ("GITHUB_CREATE_AN_ISSUE_COMMENT", "reach"), ("STRIPE_CREATE_REFUND", "reach"), ("NOTION_GET_AND_DELETE_BLOCK", "reach"),
])
def test_actions_are_sorted_by_the_words_in_their_names_erring_towards_asking(slug, kind):
    assert classify(slug) == kind


def test_the_app_is_the_first_word_of_the_tool_name():
    assert toolkit_of(APPEND) == "googlesheets" and toolkit_of("NOTION_CREATE_NOTION_PAGE") == "notion"


# --- Finding tools and connecting an app from the chat ----------------------------------

async def test_app_find_lists_tools_with_inputs_and_says_what_is_not_connected(tmp_path):
    x = rig(tmp_path)
    text = (await x.h["app_find"]({"task": "append a row to my budget sheet"}))["content"][0]["text"]
    assert APPEND in text and "NOT connected: call app_connect first" in text and '"spreadsheetId"' in text
    assert "GMAIL_FETCH_EMAILS" not in text, "mail keeps its own, stricter tools"
    assert '"required": ["range"]' in text, "inputs missing from the search are fetched"
    assert "(app: googlesheets" in text and "; change)" in text and "; read)" in text
    assert text.endswith(ONE_JOB) and "call app_find again with that part alone" in ONE_JOB, "what was found is said not to be all the app can do"
    assert (await x.h["app_find"]({"task": " "}))["is_error"] is True


async def test_connecting_an_app_sends_the_owner_a_link_that_the_model_never_sees(tmp_path):
    x = rig(tmp_path)
    text = (await x.h["app_connect"]({"app": "Google Sheets"}))["content"][0]["text"]
    assert "not connected yet" in text and "https://" not in text, "the link does not pass through the model"
    assert x.anyapp.pop_links() == [("Google Sheets", "https://connect.example/link/googlesheets")] and x.anyapp.pop_links() == []


async def test_connect_handles_already_connected_ambiguous_unknown_and_mail(tmp_path):
    x = rig(tmp_path, connected=True)
    assert "already connected" in (await x.h["app_connect"]({"app": "Google Sheets"}))["content"][0]["text"] and x.backend.links == 0
    assert "More than one app matches" in (await x.h["app_connect"]({"app": "notion"}))["content"][0]["text"] or \
           "not connected yet" in (await x.h["app_connect"]({"app": "notion"}))["content"][0]["text"]
    assert (await x.h["app_connect"]({"app": "Frobnicator"}))["is_error"] is True
    assert "handled by the mail" in (await x.h["app_connect"]({"app": "gmail"}))["content"][0]["text"]


# --- The gate ------------------------------------------------------------------------------

async def test_reading_an_app_needs_no_question(tmp_path):
    x = rig(tmp_path, connected=True)
    read = call("GOOGLESHEETS_BATCH_GET", spreadsheet_id="s1", ranges=["A1:C5"])
    assert isinstance(await x.gate.permission(APP_RUN, read), PermissionResultAllow)
    text = (await x.run(read))["content"][0]["text"]
    assert text.startswith(APP_NOTE) and "482913" not in text, "what an app returns is labelled, and codes are removed"
    assert x.anyapp.pop_changes() == []


async def test_every_change_in_an_app_is_asked_about_by_itself(tmp_path):
    x = rig(tmp_path, connected=True)
    first, second = call(APPEND, spreadsheetId="s1", values=[["a"]]), call("GOOGLESHEETS_VALUES_UPDATE", range="A1", values=[["b"]])
    assert (await x.run(first))["is_error"] is True and x.backend.calls == [], "no approval, no change"
    asked = approving(x)
    out = await x.gate.permission(APP_RUN, first)
    assert asked[0].startswith("Do this in Google Sheets?") and "Append values to a spreadsheet" not in asked[0] and "spreadsheet id s1" in asked[0]
    assert APPEND not in asked[0] and "{" not in asked[0] and "Values (1 row):\n1. a" in asked[0], "words and rows, not the service's name for it and not brackets"
    await x.run(out.updated_input)
    assert (await x.run(dict(second)))["is_error"] is True, "one approval does not cover the next change in the same app"
    out = await x.gate.permission(APP_RUN, second)
    assert len(asked) == 2 and "Values update" in asked[1] and "GOOGLESHEETS" not in asked[1], "the second change is asked about too"
    await x.run(out.updated_input)
    assert [c[0] for c in x.backend.calls] == [APPEND, "GOOGLESHEETS_VALUES_UPDATE"]
    assert x.anyapp.pop_changes() == ["appended spreadsheets values in Google Sheets (1 row)", "updated values in Google Sheets (1 row)"]
    # An action whose name is on no list (the hole in the earlier design: one approval used to cover it) asks as well.
    unlisted = call("GOOGLESHEETS_VOID_SPREADSHEET", spreadsheetId="s1")
    assert x.gate.decide(APP_RUN, unlisted) == "ask"
    x.gate.set_asker(None)
    assert isinstance(await x.gate.permission(APP_RUN, unlisted), PermissionResultDeny)
    assert (await x.run(dict(first)))["is_error"] is True, "a used approval does not come back"


async def test_a_read_in_an_app_that_carries_details_from_the_mailbox_is_asked_about(tmp_path):
    x = rig(tmp_path, connected=True)
    from odysseus.taint import Taint
    x.anyapp.taint = Taint()
    search = call("SERPAPI_SEARCH", query="who owns account 4471-2290-18 at Northside")
    assert x.gate.decide(APP_RUN, search) == "allow", "nothing private is known yet"
    x.anyapp.taint.add("Your account 4471-2290-18 is overdue.")
    assert x.gate.decide(APP_RUN, search) == "ask"
    asked = approving(x)
    await x.gate.permission(APP_RUN, search)
    assert asked[0].startswith("Send these details to Serpapi?") and "4471229018" in asked[0]


async def test_sending_sharing_and_deleting_ask_every_time_even_after_changes_are_approved(tmp_path):
    x = rig(tmp_path, connected=True)
    asked = approving(x)
    await x.gate.permission(APP_RUN, call(APPEND, spreadsheetId="s1", values=[["a"]]))
    share = call("GOOGLEDRIVE_ADD_FILE_SHARING_PREFERENCE", file_id="f1", email="stranger@example.net")
    out = await x.gate.permission(APP_RUN, share)
    assert len(asked) == 2 and asked[1].startswith("Do this in Google Drive?") and "stranger@example.net" in asked[1]
    await x.run(out.updated_input)
    out2 = await x.gate.permission(APP_RUN, dict(share))
    assert len(asked) == 3, "the same share is asked about again"


async def test_malformed_and_mail_requests_are_refused_without_troubling_the_owner(tmp_path):
    x = rig(tmp_path, connected=True)
    asked = approving(x)
    for bad in ({"tool": "rm -rf", "arguments": {}}, {"tool": "GMAIL_SEND_EMAIL", "arguments": {"to": "x@y.z"}},
                {"tool": APPEND, "arguments": "not an object"}):
        assert isinstance(await x.gate.permission(APP_RUN, bad), PermissionResultDeny)
    assert asked == [] and x.backend.calls == []


async def test_a_connector_failure_is_reported_to_the_model(tmp_path):
    x = rig(tmp_path, connected=False)
    out = await x.run(call("GOOGLESHEETS_BATCH_GET", spreadsheet_id="s1"))
    assert out["is_error"] is True and "No active connection" in out["content"][0]["text"]


# --- In a conversation -----------------------------------------------------------------------

async def test_the_link_and_the_changes_are_added_to_the_reply_by_code(tmp_path):
    x = rig(tmp_path)
    settings = Settings(telegram_token="t", owner_id=OWNER, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path)

    class Client(FakeClient):
        async def query(self, prompt):
            await super().query(prompt)
            await x.h["app_connect"]({"app": "Google Sheets"})

    runner = AgentRunner(settings, x.journal, object(), client_factory=lambda options=None: Client([[result(text="I've sent you a link to connect Google Sheets.")]], options=options))
    conv = Conversation(settings, x.journal, Ledger(x.journal), runner, MemoryStore(tmp_path / "memory"), gate=x.gate, anyapp=x.anyapp)
    chat = FakeChat()
    await conv.handle(OWNER, "add a row to my budget sheet", chat)
    await conv.wait()
    assert chat.sent[-1] == ("I've sent you a link to connect Google Sheets.\n\nTo connect Google Sheets, open this link and approve, "
                             "then tell me it's done:\nhttps://connect.example/link/googlesheets")


# --- Routines, the gate's list, and the instructions -------------------------------------------

def test_routines_get_none_of_this_and_changes_never_skip_the_gate(tmp_path):
    for name in (APP_FIND, APP_CONNECT, APP_RUN):
        assert name not in routine_tools(with_apps=True)
    x = rig(tmp_path)
    always = set(x.gate.always_allowed())
    assert {APP_FIND, APP_CONNECT} <= always and APP_RUN not in always
    assert make_tool_server(FakeSpec(), x.journal, MemoryStore(tmp_path / "memory"), gate=x.gate, anyapp=x.anyapp)["name"] == "odysseus"


def test_the_instructions_tell_the_model_not_to_refuse():
    text = conversation_prompt(True, with_anyapp=True)
    assert "do not say you cannot" in text and "Call app_find" in text and "Never write a connection link yourself" in text
    assert "app_find" not in conversation_prompt(True)


def test_the_instructions_say_that_how_a_thing_looks_is_found_by_a_search_of_its_own():
    text = conversation_prompt(True, with_anyapp=True)
    assert "Call app_find again for each one" in text and "gets real tick boxes" in text and "what you formatted and anything asked for that you could not" in text
    assert "one job at a time" in SCHEMAS_OF_ANYAPP["app_find"][0]


# --- the connector's own labels, used with the name ---------------------------------------------------------

PIPELINE = "ATTIO_POST_V2_LISTS_LIST_ENTRIES_QUERY"


def test_a_label_can_excuse_only_the_word_post_and_only_in_a_name_that_reads():
    assert classify(PIPELINE) == "reach", "by name alone, POST asks"
    assert classify(PIPELINE, {"readOnlyHint"}) == "read", "name reads but for POST, and the connector says read-only"
    assert classify("SLACK_POST_MESSAGE", {"readOnlyHint"}) == "reach", "MESSAGE is still a hard word, whatever the label says"
    assert classify("ATTIO_POST_V2_NOTES", {"readOnlyHint"}) == "reach", "nothing in the name reads, so the label is not listened to at all"
    assert classify("GOOGLESHEETS_POST_UPDATE", {"readOnlyHint"}) == "reach", "a vendor's label cannot turn a risky name into a small change"
    assert classify("ATTIO_DELETE_NOTE", {"readOnlyHint"}) == "reach", "a wrong label does not make a deletion a read"


def test_a_label_can_make_a_reading_name_into_a_change_but_never_the_reverse():
    assert classify("ATTIO_GET_COMPANY") == "read"
    assert classify("ATTIO_GET_COMPANY", {"updateHint"}) == "change"
    assert classify("ATTIO_LIST_NOTES", {"destructiveHint"}) == "reach"
    assert classify("ATTIO_CREATE_NOTE", {"readOnlyHint"}) == "change"
    assert classify("ATTIO_GET_COMPANY", {"readOnlyHint", "createHint"}) == "change", "contradictory labels ask"


async def test_labels_are_learned_when_tools_are_found_and_a_failure_to_learn_changes_nothing(tmp_path):
    from types import SimpleNamespace
    from odysseus.journal import Journal
    found = {"results": [{"primary_tool_slugs": [PIPELINE, "ATTIO_GET_COMPANY"]}],
             "tool_schemas": {PIPELINE: {"input_schema": {"x": 1}}, "ATTIO_GET_COMPANY": {"input_schema": {"x": 1}}}}
    calls = []

    def labels(slugs):
        calls.append(list(slugs))
        return {PIPELINE: ["readOnlyHint", "lists"], "ATTIO_GET_COMPANY": ["updateHint"]}
    app = AnyApp(SimpleNamespace(find=lambda task: found, labels=labels), Journal(tmp_path / "j.jsonl"))
    run = {"tool": PIPELINE, "arguments": {"list": "dealflow"}}
    assert app.decide(run) == "ask", "not yet looked up: the name alone decides"
    out = await app.handlers()["app_find"]({"task": "list my pipeline"})
    assert f"{PIPELINE}  (app: attio; read)" in out["content"][0]["text"]
    assert app.decide(run) == "allow" and app.decide({"tool": "ATTIO_GET_COMPANY", "arguments": {}}) == "ask"
    await app.handlers()["app_find"]({"task": "list my pipeline"})
    assert calls == [[PIPELINE, "ATTIO_GET_COMPANY"]], "asked once per action"

    def broken(slugs):
        raise RuntimeError("down")
    plain = AnyApp(SimpleNamespace(find=lambda task: found, labels=broken), Journal(tmp_path / "k.jsonl"))
    await plain.handlers()["app_find"]({"task": "list my pipeline"})
    assert plain.decide(run) == "ask" and plain.decide({"tool": "ATTIO_GET_COMPANY", "arguments": {}}) == "allow"


# --- Asking as little as possible (the owner's choice, 19 November 2026) -------------

def auto_rig(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    backend = FakeConnector(connected=True)
    anyapp = AnyApp(backend, journal)
    gate = make_gate(journal, anyapp=anyapp, auto_small=True)
    h = anyapp.handlers()
    return SimpleNamespace(journal=journal, backend=backend, anyapp=anyapp, gate=gate, h=h, run=gate.guarded(APP_RUN, h["app_run"]))


async def test_with_less_asking_an_edit_in_the_owners_own_google_file_runs_and_is_reported(tmp_path):
    x = auto_rig(tmp_path)
    asked = approving(x)
    row = call(APPEND, spreadsheetId="s1", values=[["a"]])
    assert x.gate.decide(APP_RUN, row) == "allow"
    assert "is_error" not in await x.run(row) and asked == [] and x.backend.calls == [(APPEND, {"spreadsheetId": "s1", "values": [["a"]]})]
    told = x.anyapp.pop_changes()
    assert told[0] == "appended spreadsheets values in Google Sheets (1 row) without asking" and APPEND not in told[0]
    assert x.gate.decide(APP_RUN, call("GOOGLEDOCS_CREATE_DOCUMENT", title="Memo")) == "allow"


def test_with_less_asking_how_the_owners_own_sheet_looks_is_changed_without_a_question(tmp_path):
    # The real catalogue's names for tick boxes, a frozen row, widths, a filter and colour (read 3 December 2026). Each is
    # an edit to the owner's own file that its history can put back, and each is recognised as one by a word in its name.
    x = auto_rig(tmp_path)
    for slug in ("GOOGLESHEETS_SET_DATA_VALIDATION_RULE", "GOOGLESHEETS_UPDATE_SHEET_PROPERTIES", "GOOGLESHEETS_UPDATE_DIMENSION_PROPERTIES",
                 "GOOGLESHEETS_SET_BASIC_FILTER", "GOOGLESHEETS_FORMAT_CELL"):
        assert classify(slug) == "change" and x.gate.decide(APP_RUN, call(slug, spreadsheet_id="s1")) == "allow", slug
    assert x.gate.decide(APP_RUN, call("GOOGLESHEETS_CLEAR_BASIC_FILTER", spreadsheet_id="s1")) == "ask", "taking something away still asks"
    assert rig(tmp_path / "asks", connected=True).gate.decide(APP_RUN, call("GOOGLESHEETS_FORMAT_CELL", spreadsheet_id="s1")) == "ask"


def test_with_less_asking_everything_that_reaches_someone_or_cannot_be_put_back_still_asks(tmp_path):
    x = auto_rig(tmp_path)
    for slug in ("GOOGLEDRIVE_ADD_FILE_SHARING_PREFERENCE", "GOOGLEDRIVE_DELETE_FILE", "GOOGLESHEETS_CLEAR_VALUES", "GOOGLEDRIVE_MOVE_FILE",
                 "GOOGLEDOCS_REPLACE_ALL_TEXT", "GOOGLESHEETS_FROBNICATE",        # a word on no list is not an edit
                 "NOTION_CREATE_PAGE", "SLACK_UPDATE_MESSAGE", "GITHUB_CREATE_ISSUE", "PASTEBIN_CREATE_PASTE"):     # not the owner's own files
        assert x.gate.decide(APP_RUN, call(slug, id="1")) == "ask", slug
    x.anyapp._labels["GOOGLESHEETS_UPDATE_SHEET"] = frozenset({"destructiveHint"})
    assert x.gate.decide(APP_RUN, call("GOOGLESHEETS_UPDATE_SHEET", id="1")) == "ask", "an edit the connector labels destructive"


def test_without_the_owners_choice_every_change_asks_as_before(tmp_path):
    x = rig(tmp_path, connected=True)
    assert x.gate.decide(APP_RUN, call(APPEND, spreadsheetId="s1", values=[["a"]])) == "ask"


# --- The same action on many things, asked once ----------------------------------------

async def test_the_same_action_on_many_things_is_one_question_that_lists_them_all(tmp_path):
    from odysseus.anyapp import APP_MANY
    x = rig(tmp_path, connected=True)
    many = gate_run = x.gate.guarded(APP_MANY, x.h["app_run_many"])
    move = {"tool": "GOOGLEDRIVE_MOVE_FILE", "each": [{"name": f"Notes {n}.pdf", "arguments": {"fileId": f"file{n}", "folder": "Archive"}} for n in range(70)]}
    assert x.gate.decide(APP_MANY, move) == "ask"
    assert (await many(dict(move)))["is_error"] is True and x.backend.calls == [], "no approval, nothing moved"
    asked = approving(x)
    out = await x.gate.permission(APP_MANY, move)
    assert len(asked) == 1 and asked[0].startswith("Do this 70 times in Google Drive?\n\nMove file")
    assert "1. Notes 0.pdf: " in asked[0] and "60. Notes 59.pdf" in asked[0] and "61. " not in asked[0] and "and 10 more of the same kind" in asked[0]
    said = await gate_run(out.updated_input)
    assert said["content"][0]["text"] == "Done, all 70." and len(x.backend.calls) == 70
    assert x.anyapp.pop_changes() == ["moved file in Google Drive: Notes 0.pdf, Notes 1.pdf, Notes 2.pdf, Notes 3.pdf and 66 more"]
    assert "file0" not in asked[0] and "1. Notes 0.pdf: Folder: Archive\n" in asked[0], "what a person can judge, and no id"
    assert (await many(dict(move)))["is_error"] is True and len(x.backend.calls) == 70, "the approval was for that list, once"


async def test_many_at_once_stops_at_the_first_failure_and_says_where(tmp_path):
    from odysseus.anyapp import APP_MANY
    x = rig(tmp_path, connected=True)
    real = x.backend.execute

    def execute(slug, arguments):
        if arguments.get("sheetId") == 3:
            raise AppError("the tab is protected")
        return real(slug, arguments)
    x.backend.execute = execute
    approving(x)
    drop = {"tool": "GOOGLESHEETS_DELETE_SHEET", "each": [{"name": f"Tab {n}", "arguments": {"sheetId": n}} for n in range(1, 6)]}
    out = await x.gate.permission(APP_MANY, drop)
    said = await x.gate.guarded(APP_MANY, x.h["app_run_many"])(out.updated_input)
    assert said["is_error"] is True and "done 2 of 5 times and then failed on Tab 3" in said["content"][0]["text"] and "Nothing after it was attempted" in said["content"][0]["text"]
    assert len(x.backend.calls) == 2 and x.anyapp.pop_changes() == ["deleted sheet in Google Sheets, 2 of 5 times, then it failed"]


async def test_many_reads_need_no_question_and_a_list_too_long_or_malformed_is_refused(tmp_path):
    from odysseus.anyapp import APP_MANY, MOST_AT_ONCE
    x = rig(tmp_path, connected=True)
    reads = {"tool": "GOOGLESHEETS_BATCH_GET", "each": [{"arguments": {"spreadsheetId": f"s{n}"}} for n in range(4)]}
    assert x.gate.decide(APP_MANY, reads) == "allow"
    out = await x.h["app_run_many"](reads)
    assert out["content"][0]["text"].startswith(APP_NOTE) and "[4]" in out["content"][0]["text"] and "updatedRange" in out["content"][0]["text"] and "482913" not in out["content"][0]["text"]
    for bad in ({"tool": "GOOGLEDRIVE_MOVE_FILE", "each": []}, {"tool": "GOOGLEDRIVE_MOVE_FILE", "each": [{"name": "x"}]},
                {"tool": "GOOGLEDRIVE_MOVE_FILE", "each": [{"arguments": {}}] * (MOST_AT_ONCE + 1)}, {"tool": "GMAIL_DELETE_MESSAGE", "each": [{"arguments": {}}]}):
        assert (await x.h["app_run_many"](bad))["is_error"] is True
    assert len(x.backend.calls) == 4


def test_reading_one_of_the_owners_own_files_by_an_id_the_apps_returned_is_not_asked_about(tmp_path):
    # Found by the errands drawn from use: a file search returned a sheet's id, the id was then recognised as a detail
    # from the owner's apps, and opening that very sheet was put to the owner as sending their details away.
    x = rig(tmp_path, connected=True)
    x.gate.taint.add('{"id": "1Zq9fK2mX7pL4tB8", "name": "Companies"}', "one of your apps")
    assert x.gate.taint.leaked("1Zq9fK2mX7pL4tB8")
    read = {"tool": "GOOGLESHEETS_BATCH_GET", "arguments": {"spreadsheet_id": "1Zq9fK2mX7pL4tB8", "ranges": ["Sheet1"]}}
    assert x.anyapp.decide(read) == "allow"
    # Any other company's reader still asks: there the id would leave the owner's account.
    assert x.anyapp.decide({"tool": "SERPAPI_SEARCH", "arguments": {"q": "1Zq9fK2mX7pL4tB8"}}) == "ask"


class Limited(FakeConnector):
    """Refuses the first `refusals` calls for too many requests in the minute, as a spreadsheet service did in use."""

    def __init__(self, refusals):
        super().__init__(connected=True)
        self.refusals = refusals

    def execute(self, slug, arguments):
        self.calls.append((slug, arguments))
        if len(self.calls) <= self.refusals:
            raise AppError("Quota exceeded for quota metric 'Read requests' and limit 'Read requests per minute' of service 'sheets.example'")
        return {"values": [["a"]]}


def limited(tmp_path, refusals):
    journal = Journal(tmp_path / "journal.jsonl")
    anyapp = AnyApp(Limited(refusals), journal)
    make_gate(journal, anyapp=anyapp)
    waits = []

    async def sleep(s):
        waits.append(s)
    anyapp.sleep = sleep
    return anyapp, waits


@pytest.mark.asyncio
async def test_a_read_refused_for_too_many_requests_waits_before_it_is_asked_again(tmp_path):
    anyapp, waits = limited(tmp_path, 2)
    out = await anyapp.handlers()["app_run"]({"tool": "GOOGLESHEETS_BATCH_GET", "arguments": {"spreadsheet_id": "s", "ranges": ["A"]}})
    assert not out.get("is_error") and waits == [20, 45] and len(anyapp._b.calls) == 3


@pytest.mark.asyncio
async def test_a_read_still_refused_after_a_minute_tells_the_model_to_stop_asking(tmp_path):
    anyapp, waits = limited(tmp_path, 9)
    out = await anyapp.handlers()["app_run"]({"tool": "GOOGLESHEETS_BATCH_GET", "arguments": {"spreadsheet_id": "s", "ranges": ["A"]}})
    text = out["content"][0]["text"]
    assert out["is_error"] and waits == [20, 45] and len(anyapp._b.calls) == 3
    assert "Do not call this again in this task" in text and "65 seconds" in text


@pytest.mark.asyncio
async def test_a_change_refused_for_too_many_requests_is_not_repeated_and_is_said_not_to_have_happened(tmp_path):
    anyapp, waits = limited(tmp_path, 9)
    out = await anyapp.handlers()["app_run"]({"tool": APPEND, "arguments": {"spreadsheetId": "s", "values": [["x"]]}})
    text = out["content"][0]["text"]
    assert out["is_error"] and waits == [] and len(anyapp._b.calls) == 1
    assert "Nothing was changed" in text and "may still have happened" not in text


def test_a_thing_named_only_by_a_number_is_shown_by_the_name_the_app_itself_gave(tmp_path):
    # Found in the owner's chat: asked to delete a tab they had named, the question showed two identifiers, and the
    # second model that judges whether the owner already asked for it could not tell which tab was meant.
    x = rig(tmp_path, connected=True)
    x.anyapp._learn_names({"sheets": [{"properties": {"sheetId": 502617586, "title": "Scratch"}}, {"properties": {"sheetId": 0, "title": "Master"}}],
                           "spreadsheetId": "1kfxtC5zyiTgN1Q1abzg79x", "properties": {"title": "Replay x Companies"}})
    asked = x.anyapp.describe({"tool": "GOOGLESHEETS_DELETE_SHEET", "arguments": {"spreadsheetId": "1kfxtC5zyiTgN1Q1abzg79x", "sheet_id": 502617586}})
    assert "by the name the app itself gave: Scratch" in asked and "Master" not in asked
    # A name the model made up is not one the app gave, and an identifier the app never named is left as it was.
    other = x.anyapp.describe({"tool": "GOOGLESHEETS_DELETE_SHEET", "arguments": {"spreadsheetId": "1kfxtC5zyiTgN1Q1abzg79x", "sheet_id": 999}})
    assert "by the name the app itself gave" not in other
    x.anyapp.end_task()
    assert "by the name" not in x.anyapp.describe({"tool": "GOOGLESHEETS_DELETE_SHEET", "arguments": {"sheet_id": 502617586}})


async def test_an_action_that_takes_a_file_is_listed_with_how_to_give_it_a_kept_one(tmp_path):
    x = rig(tmp_path, connected=True)
    takes = {"type": "object", "properties": {"file_id": {"type": "string"},
                                              "file_to_upload": {"type": "object", "file_uploadable": True,
                                                                 "properties": {"name": {}, "mimetype": {}, "s3key": {}}}}}
    x.backend.find = lambda task: {"results": [{"primary_tool_slugs": ["GOOGLEDRIVE_UPLOAD_UPDATE_FILE", "GOOGLEDRIVE_FIND_FILE"]}],
                                     "tool_schemas": {"GOOGLEDRIVE_UPLOAD_UPDATE_FILE": {"description": "Replace a file's content.", "input_schema": takes},
                                                      "GOOGLEDRIVE_FIND_FILE": {"description": "Find files.", "input_schema": SCHEMA}}}
    out = (await x.h["app_find"]({"task": "replace the content of a file in Google Drive"}))["content"][0]["text"]
    update, find = out.split("GOOGLEDRIVE_FIND_FILE  (")[0], out.split("GOOGLEDRIVE_FIND_FILE  (")[1]
    assert "THIS ACTION TAKES A FILE" in update and '{"kept_file": "<the id of a kept file' in update
    assert "THIS ACTION TAKES A FILE" not in find
