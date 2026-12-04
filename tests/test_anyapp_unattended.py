"""The owner's own sheets, documents and files, read by a run nobody is watching.

The connector is replaced by a stand-in. Nobody is there to ask, so every test here is about what code refuses.
"""
from __future__ import annotations

from odysseus.anyapp import APP_CONNECT, APP_FIND, APP_MANY, APP_RUN, AnyApp
from odysseus.journal import Journal
from odysseus.memory import MemoryStore
from odysseus.taint import Taint
from odysseus.tools import ROUTINE_TOOLS, make_tool_server, routine_tools

from test_slice import FakeSpec

READ, APPEND, FIND_FILE = "GOOGLESHEETS_BATCH_GET", "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND", "GOOGLEDRIVE_FIND_FILE"
SCHEMA = {"type": "object", "properties": {"spreadsheet_id": {"type": "string"}}}
ROWS = "Tracker\nAcme Robotics, seed, met 4 March, contact priya.nair@acmerobotics.example, phone 98200 114477"
OTHERS = ("NOTION_SEARCH_NOTION_PAGE", "GOOGLESHEETS_CLEAR_VALUES")


class FakeConnector:
    def __init__(self, labels=None):
        self.calls, self.label_table = [], labels or {}

    def find(self, task):
        return {"results": [{"primary_tool_slugs": [APPEND, READ], "related_tool_slugs": [FIND_FILE, *OTHERS]}],
                "tool_schemas": {s: {"description": f"About {s}.", "input_schema": SCHEMA} for s in (APPEND, READ, FIND_FILE, *OTHERS)}}

    def schemas(self, slugs):
        return {s: {"description": "x", "input_schema": SCHEMA} for s in slugs}

    def labels(self, slugs):
        return {s: self.label_table.get(s, ["readOnlyHint"] if s in (READ, FIND_FILE) else []) for s in slugs}

    def lookup(self, name):
        return []

    def connect_link(self, toolkit):
        raise AssertionError("an unattended run never connects anything")

    def execute(self, slug, arguments):
        self.calls.append((slug, arguments))
        return ROWS


def rig(tmp_path, **kw):
    journal = Journal(tmp_path / "j.jsonl")
    backend = FakeConnector(**kw)
    app = AnyApp(backend, journal)
    app.taint = Taint()
    files = app.unattended(most=12)        # the count of reads in one run is a guard against a runaway; set low here to prove it holds
    return backend, app, files, files.handlers(), journal


def call(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


def text(out):
    return out["content"][0]["text"]


async def test_a_routine_reads_a_sheet_and_the_same_tool_refuses_an_append(tmp_path):
    backend, app, files, h, journal = rig(tmp_path)
    assert set(h) == {"app_find", "app_run"}, "connecting an app and running a tool many times are not offered"
    out = await h["app_run"](call(READ, spreadsheet_id="s1", ranges=["A1:C9"]))
    assert not out.get("is_error") and "Acme Robotics" in text(out) and backend.calls == [(READ, {"spreadsheet_id": "s1", "ranges": ["A1:C9"]})]
    no = await h["app_run"](call(APPEND, spreadsheetId="s1", values=[["x"]]))
    assert no["is_error"] and "may only read" in text(no) and len(backend.calls) == 1, "the append never reached the connector"
    # In a conversation, with small changes allowed, the same append would run unasked. That choice never applies here.
    app.own_apps = frozenset({"googlesheets"})
    assert (await h["app_run"](call(APPEND, spreadsheetId="s1", values=[["x"]])))["is_error"] and len(backend.calls) == 1
    assert (await h["app_run"](call("GOOGLESHEETS_CLEAR_VALUES", spreadsheet_id="s1")))["is_error"]
    assert (await h["app_run"](call("not a tool")))["is_error"] and len(backend.calls) == 1
    refused = [r for r in journal.read() if r.get("name") == "app_run" and r.get("ok") is False]
    assert len(refused) == 4 and all(r["unattended"] for r in refused)
    assert routine_tools(False, own_files=True) == ROUTINE_TOOLS | {APP_FIND, APP_RUN}
    assert not {APP_CONNECT, APP_MANY} & routine_tools(True, own_files=True) and APP_RUN not in routine_tools(True)


async def test_a_read_in_an_app_that_is_not_the_owner_s_own_is_refused(tmp_path):
    backend, app, files, h, _ = rig(tmp_path)
    for slug in ("NOTION_SEARCH_NOTION_PAGE", "GITHUB_LIST_REPOSITORY_ISSUES", "EXA_SEARCH", "GMAIL_FETCH_EMAILS"):
        out = await h["app_run"](call(slug, query="acme"))
        assert out["is_error"] and "may only read the owner's own" in text(out)
    assert backend.calls == []
    assert not (await h["app_run"](call(FIND_FILE, query="tracker"))).get("is_error")


async def test_a_name_that_reads_but_is_labelled_as_changing_is_refused(tmp_path):
    backend, app, files, h, _ = rig(tmp_path, labels={READ: ["updateHint"], FIND_FILE: ["destructiveHint"]})
    assert (await h["app_run"](call(READ, spreadsheet_id="s1")))["is_error"], "the labels are learned before the tool is sorted, not after"
    assert (await h["app_run"](call(FIND_FILE, query="x")))["is_error"] and backend.calls == []


async def test_find_shows_a_routine_only_what_it_may_run(tmp_path):
    backend, app, files, h, _ = rig(tmp_path)
    said = text(await h["app_find"]({"task": "read a range of my tracker sheet"}))
    assert READ in said and FIND_FILE in said and "; read)" in said
    assert APPEND not in said and "NOTION" not in said and "CLEAR" not in said
    assert "an app catalogue's descriptions of its tools" in app.taint.sources, "the descriptions are other people's writing"
    assert (await h["app_find"]({"task": "  "}))["is_error"]
    backend.label_table = {READ: ["updateHint"], FIND_FILE: ["updateHint"]}
    app._labels.clear()
    assert "Nothing that only reads" in text(await h["app_find"]({"task": "read my sheet"}))


async def test_after_reading_a_sheet_a_search_carrying_its_contents_is_refused(tmp_path, monkeypatch):
    backend, app, files, h, journal = rig(tmp_path)
    spec = FakeSpec()
    monkeypatch.setattr("odysseus.tools.create_sdk_mcp_server", lambda name, tools: {t.name: t.handler for t in tools})     # the tools as built, to call
    server = make_tool_server(spec, journal, MemoryStore(tmp_path / "memory"), read_only=True, own_files=files)
    assert set(server) == {"app_find", "app_run", "web_search", "recall"}, "nothing that connects, changes or remembers"
    ok = await server["web_search"]({"query": "robotics seed rounds 2031", "objective": "recent rounds"})
    assert not ok.get("is_error") and len(spec.calls) == 1
    await server["app_run"](call(READ, spreadsheet_id="s1"))
    out = await server["web_search"]({"query": "priya.nair@acmerobotics.example", "objective": "who is this"})
    assert out["is_error"] and "nobody is here" in text(out) and len(spec.calls) == 1, "what the sheet said did not leave in a query"
    out = await server["web_search"]({"query": "acme 98200 114477", "objective": "whose number"})
    assert out["is_error"] and len(spec.calls) == 1


async def test_the_thirteenth_read_in_one_run_is_refused_and_the_next_run_starts_fresh(tmp_path):
    backend, app, files, h, _ = rig(tmp_path)
    other = app.unattended(most=12).handlers()
    for n in range(12):
        assert not (await h["app_run"](call(READ, spreadsheet_id=f"s{n}"))).get("is_error")
    out = await h["app_run"](call(READ, spreadsheet_id="s13"))
    assert out["is_error"] and "limit for an unattended run" in text(out) and len(backend.calls) == 12
    await h["app_run"](call(APPEND, spreadsheetId="s1"))        # a refusal is not a read, before or after the limit
    assert not (await other["app_run"](call(READ, spreadsheet_id="b"))).get("is_error"), "the brief's count is its own"
    files.start_run()
    assert not (await h["app_run"](call(READ, spreadsheet_id="s1"))).get("is_error") and len(backend.calls) == 14
