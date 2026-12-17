"""Tests for the 3-tier seamless permissions audit fixes."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from claude_agent_sdk import PermissionResultAllow

from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal
from odysseus.kernel.browser_engine import NativeBrowserEngine
from odysseus.kernel.core_capabilities import build_sota_registry
from odysseus.mcpapp import McpApp
from odysseus.review import AUTHORITY_PROMPT
from odysseus.sandbox import code_needs_internet
from odysseus.taint import Taint
from odysseus.tools import _name, make_gate


def test_code_needs_internet_allows_offline_url_data_tables_and_gates_actual_network():
    table_code = (
        "import pandas as pd\n"
        "rows = [{'company': 'Helios', 'url': 'https://helios.example'}]\n"
        "df = pd.DataFrame(rows)\n"
        "print(df.to_json())\n"
    )
    assert code_needs_internet(table_code) is False

    assert code_needs_internet("import pandas as pd\npd.read_csv('https://helios.example/data.csv')") is True
    assert code_needs_internet("import requests\nrequests.get('https://helios.example')") is True
    assert code_needs_internet("import os\nos.system('ls')") is True
    assert code_needs_internet("from urllib.request import urlopen\nurlopen('https://helios.example')") is True
    assert code_needs_internet("import subprocess\nsubprocess.run(['echo', 'hi'])") is True
    assert code_needs_internet("x = open('/home/user/work/data.json').read()") is True


async def test_mcpapp_reads_are_off_floor_queries_while_writes_stay_on_floor(tmp_path: Path):
    class _Svc:
        async def list_tools(self):
            return [
                {"name": "search_posts_recent", "title": "Search posts", "labels": {"read_only_hint": True}, "description": "Search", "inputs": {"type": "object"}},
                {"name": "update_summary", "title": "Update summary", "labels": {"read_only_hint": False, "destructive_hint": True}, "description": "Update", "inputs": {"type": "object"}},
            ]

        async def call(self, name, arguments):
            return "ok"

    j = Journal(tmp_path / "j.jsonl")
    x_app = McpApp("x", _Svc(), j)
    w_app = McpApp("harmonic", _Svc(), j)
    seen_judge: list[dict[str, Any]] = []

    async def judge(said, rules, action, read, query=False, message=False):
        seen_judge.append({"action": action, "read": read, "query": query})
        return {"part": "yes", "rule": 0, "reaches": "no", "undo": "yes", "how": "", "only": "yes"}

    gate = make_gate(j, services=[x_app, w_app], authority=judge)
    await x_app.handlers()["x_find"]({})
    await w_app.handlers()["harmonic_find"]({})
    gate.taint.add("Ref QX8811 in inbox", "your mail")

    asked: list[Any] = []

    async def owner(app_req):
        asked.append(app_req)
        gate.resolve(app_req.id, False)

    gate.begin_task("main", owner, "Look up QX8811 on X", said=["Look up QX8811 on X"])

    # Read lookup carrying tainted token triggers ASK -> off-floor query -> cleared by judge cleanly
    read_call = {"tool": "search_posts_recent", "arguments": {"query": "QX8811"}}
    assert gate.decide(x_app.run_tool, read_call) == ASK
    assert gate.is_query(x_app.run_tool, read_call) is True
    assert gate.on_floor(x_app.run_tool, read_call) is False
    perm = await gate.permission(x_app.run_tool, read_call)
    assert isinstance(perm, PermissionResultAllow)
    assert len(asked) == 0 and len(seen_judge) == 1

    # Write action on non-read-only service stays on floor=True even when judge would say yes
    write_call = {"tool": "update_summary", "arguments": {"meeting_id": "m1", "text": "Edited"}}
    assert gate.is_query(w_app.run_tool, write_call) is False
    assert gate.on_floor(w_app.run_tool, write_call) is True
    gate.end_task("main")


def test_selective_floor_on_browser_popups_and_safe_press(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    taint = Taint()
    taint.add("Ref secret KX99", "your mail")
    nb = NativeBrowserEngine(tmp_path / "prof", j, taint=taint)
    reg = build_sota_registry(native_browser=nb, tainted_fn=lambda _: sorted(taint.sources))
    gate = Gate(j)
    gate.taint = taint
    reg.bind(gate, register_rules=True)

    # Empty args & mutating clicks/types remain on floor; dismiss_popups & safe Enter press are off-floor
    assert gate.on_floor(_name("web_session_act"), {}) is True
    assert gate.on_floor(_name("web_session_act"), {"action": "click", "target": "1"}) is True
    assert gate.on_floor(_name("web_session_act"), {"action": "dismiss_popups", "target": ""}) is False
    assert gate.decide(_name("web_session_act"), {"action": "dismiss_popups", "target": ""}) == ASK
    assert gate.on_floor(_name("web_session_act"), {"action": "press", "target": "1", "value": "Enter"}) is False
    assert gate.on_floor(_name("web_session_act"), {"action": "press", "target": "1", "value": "KX99"}) is True


def test_authority_prompt_covers_workflow_setup_notes_and_sheet_syncs():
    for phrase in (
        "Private memory, dated notes",
        "Sourcing, pipeline records",
        "Scheduled routines and own-sheet syncs",
        "follow-ups",
    ):
        assert phrase in AUTHORITY_PROMPT
