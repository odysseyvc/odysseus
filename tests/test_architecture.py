"""Architectural, security-hygiene, and decomposition regression tests for Odysseus."""
from __future__ import annotations

import ast
import asyncio
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from odysseus.agent import conversation_prompt
from odysseus.config import ChannelConfig, GoogleConfig, RuntimeConfig, VCConfig, load
from odysseus.journal import Journal, Ledger
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.clarify import ClarifyRequest, ClarifyResolutionKind, ClarifyStateMachine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.packs import PackContext
from odysseus.kernel.people_graph import PeopleGraphIndexer
from odysseus.kernel.proactive import ProactiveDaemon
from odysseus.kernel.runtime import LLMResponse, OpenAICompatProvider, StatelessAgentRunner
from odysseus.ocr import NO_MESSAGE_GENERAL
from odysseus.packs import default_pack_manager
from odysseus.schedule import ScheduleStore

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_ROOT = REPO_ROOT / "odysseus"


def test_zero_import_cycles():
    mods: dict[str, Path] = {}
    for p in PKG_ROOT.rglob("*.py"):
        rel = p.relative_to(PKG_ROOT).with_suffix("")
        parts = list(rel.parts)
        mod = "odysseus" if parts == ["__init__"] else "odysseus." + ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        mods[mod] = p

    graph: dict[str, set[str]] = defaultdict(set)
    for mod, p in mods.items():
        pkg = mod if p.name == "__init__.py" else mod.rsplit(".", 1)[0]
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"), filename=str(p))
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name in mods:
                        graph[mod].add(a.name)
            elif isinstance(n, ast.ImportFrom):
                base = pkg
                if n.level > 1:
                    base = ".".join(pkg.split(".")[: -(n.level - 1)])
                elif n.level == 0:
                    base = ""
                target = f"{base}.{n.module}" if (base and n.module) else (base or (n.module or ""))
                if target in mods:
                    graph[mod].add(target)
                for a in n.names:
                    sub = f"{target}.{a.name}" if target else a.name
                    if sub in mods:
                        graph[mod].add(sub)

    index, stack, on_stack, indices, lowlink, sccs = 0, [], set(), {}, {}, []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph[v]:
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for m in sorted(mods):
        if m not in indices:
            strongconnect(m)
    assert sccs == [], f"Circular imports found: {sccs}"


def test_zero_duplicate_class_methods():
    dups: list[str] = []
    for p in sorted(PKG_ROOT.rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"), filename=str(p))
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                seen: set[str] = set()
                for item in n.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name in seen:
                            dups.append(f"{p.relative_to(REPO_ROOT)}:{item.lineno} {n.name}.{item.name}")
                        seen.add(item.name)
    assert dups == [], f"Duplicate class methods found: {dups}"


def test_no_non_atomic_persistent_state_writes():
    bad: list[str] = []
    for p in sorted(PKG_ROOT.rglob("*.py")):
        if p.name in ("storage.py", "local_sandbox.py"):
            continue
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        tree = ast.parse("\n".join(lines), filename=str(p))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("write_text", "write_bytes"):
                src = lines[n.lineno - 1].strip()
                if not src.startswith(("tmp.", "tmp_")):
                    bad.append(f"{p.relative_to(REPO_ROOT)}:{n.lineno}: {src}")
    assert bad == [], f"Direct non-atomic writes found: {bad}"


def test_horizontal_core_has_no_vc_leakage():
    proactive_src = (PKG_ROOT / "kernel" / "proactive.py").read_text(encoding="utf-8")
    assert "Venture Capital Managing Partner" not in proactive_src
    assert "busy executive and investor" in proactive_src
    assert "pitch deck" not in NO_MESSAGE_GENERAL.lower()
    prompt_general = conversation_prompt(False, with_files=True, with_vc=False)
    prompt_vc = conversation_prompt(False, with_files=True, with_vc=True)
    assert "a pitch deck." not in prompt_general.lower()
    assert "a pitch deck." in prompt_vc.lower()


def test_stateless_runner_meta_tools_and_condense_resets_blank(tmp_path: Path):
    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
    db = UnifiedDB(tmp_path / "db.sqlite")

    class FakeProv:
        async def complete(self, **kw):
            return LLMResponse(text="Summary of prior turns.", stop_reason="end_turn", usage={"input_tokens": 10, "output_tokens": 5})

    runner = StatelessAgentRunner(s, Journal(tmp_path / "j.jsonl"), [], db=db, provider=FakeProv(), persist=True)
    names = [t["name"] for t in runner.active_tool_schemas()]
    assert "tool_result_read" in names and "session_search" in names

    runner.session_id = "s1"
    runner._blank = False
    msgs = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": [{"type": "text", "text": "b"}]},
    ]
    out = asyncio.run(runner._condense(msgs))
    assert out is not None and runner._blank is True and runner.compacted is True
    db.close()


def test_openai_compat_image_stream_options_and_completion_tokens():
    msgs = OpenAICompatProvider._to_oai_messages(
        "sys",
        [{
            "role": "user",
            "content": [
                {"type": "text", "text": "check img"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
            ],
        }],
    )
    assert msgs[1]["role"] == "user"
    assert any(p.get("type") == "image_url" and p["image_url"]["url"] == "data:image/png;base64,QUJD" for p in msgs[1]["content"])

    captured: list[dict[str, Any]] = []

    class FakeResp:
        status_code = 200
        headers: dict[str, str] = {}

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    class FakeStreamCtx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        status_code = 200
        headers: dict[str, str] = {}

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"hi"}}]}'
            yield 'data: [DONE]'

    class FakeHTTP:
        async def post(self, url, headers=None, json=None):
            captured.append(json)
            return FakeResp()

        def stream(self, method, url, headers=None, json=None):
            captured.append(json)
            return FakeStreamCtx()

    prov = OpenAICompatProvider("sk", http_client=FakeHTTP())

    async def _delta(_t: str) -> None:
        return None

    asyncio.run(prov.complete(model="o3-mini", system="s", messages=[{"role": "user", "content": "hi"}], tools=[], max_tokens=2048))
    assert "max_completion_tokens" in captured[-1] and "max_tokens" not in captured[-1]

    asyncio.run(prov.complete(model="gpt-5", system="s", messages=[{"role": "user", "content": "hi"}], tools=[], max_tokens=1024, on_delta=_delta))
    assert captured[-1]["max_completion_tokens"] == 1024
    assert captured[-1]["stream_options"] == {"include_usage": True}


def test_bundle_describe_clarify_multi_people_query_and_wal(tmp_path: Path):
    db = UnifiedDB(tmp_path / "db.sqlite")
    j = Journal(tmp_path / "j.jsonl")

    eng = ActionBundleEngine(db, "1", j)
    b = eng.propose("Send money", [{"tool": "wire_send", "arguments": {"to": "alice", "api_token": "sk-ant-api03-testkey1234567890abcdef", "amount": 500}}])
    desc = eng.describe_bundle({"bundle_id": b["id"]})
    assert '"amount": 500' in desc and "testkey1234567890abcdef" not in desc

    sm = ClarifyStateMachine()
    req = ClarifyRequest.build([
        {"question": "Pick A or B?", "options": ["A", "B"]},
        {"question": "Pick C or D?", "options": ["C", "D"]},
    ])
    sm.start(req)
    k1, r1 = sm.handle_reply("1")
    assert k1 == ClarifyResolutionKind.REJECTED_SELECTION and "Question 2:" in str(r1)
    k2, r2 = sm.handle_reply("2")
    assert k2 == ClarifyResolutionKind.RESOLVED and r2["answers"] == {0: "A", 1: "D"}

    kg = KnowledgeGraph(db, "1", j)
    kg.assert_fact("Maya Rao", "works_at", "Helios", subject_type="person", object_type="company")
    idx = PeopleGraphIndexer(kg)
    assert idx.query("Maya")
    pd = ProactiveDaemon(db, "1", None, j, people_graph=idx)
    hint = pd._people_hint({"attendees": [{"displayName": "Maya Rao", "email": "maya@helios.ai"}]})
    assert "Maya Rao" in hint and "Helios" in hint

    sched = ScheduleStore(tmp_path / "sched.db")
    assert sched._db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    sched._db.close()
    db.close()


def test_kv_state_pack_manager_config_views_and_web_static(tmp_path: Path):
    db = UnifiedDB(tmp_path / "db.sqlite")
    assert db.kv_get("t1", "ns", "missing", "fallback") == "fallback"
    db.kv_set("t1", "ns", "k1", {"a": 1, "b": ["x"]})
    db.kv_set("t2", "ns", "k1", {"a": 2})
    assert db.kv_get("t1", "ns", "k1") == {"a": 1, "b": ["x"]}
    assert db.kv_list("t1", "ns") == {"k1": {"a": 1, "b": ["x"]}}
    assert db.kv_delete("t1", "ns", "k1") is True
    assert db.kv_delete("t1", "ns", "k1") is False
    assert db.kv_get("t2", "ns", "k1") == {"a": 2}
    db.close()

    s = load(env={
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "k",
        "EXA_API_KEY": "e",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_CONDENSE_ABOVE_TOKENS": "120000",
        "ODYSSEUS_MAX_OUTPUT_TOKENS": "16384",
        "ODYSSEUS_CONTEXT_WINDOW_TOKENS": "250000",
        "ODYSSEUS_PACKS": "vc",
    })
    assert s.condense_above_tokens == 120_000
    assert s.max_output_tokens == 16_384
    assert s.context_window_tokens == 250_000
    assert isinstance(s.runtime_config, RuntimeConfig)
    assert isinstance(s.channel_config, ChannelConfig)
    assert isinstance(s.google_config, GoogleConfig)
    assert isinstance(s.vc_config, VCConfig)

    j = Journal(tmp_path / "pj.jsonl")
    ctx = PackContext(
        settings=s, journal=j, ledger=Ledger(j), gate=None, shelf=None,
        now=lambda: datetime.now(timezone.utc), host=True, firm=False,
    )
    bundles = default_pack_manager().load_all(s.packs, ctx)
    assert [b.name for b in bundles] == ["vc"]

    from odysseus.channels.web_app import WEB_HTML
    html_file = PKG_ROOT / "channels" / "static" / "index.html"
    assert html_file.exists() and html_file.read_text(encoding="utf-8") == WEB_HTML
