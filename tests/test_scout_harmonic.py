"""Comprehensive tests for Odysseus Scout (the Harmonic AI alternative inside Odysseus)."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels.web_app import WebAppChannel
from odysseus.config import Settings, load
from odysseus.conversation import Conversation
from odysseus.door import Door
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.memory import MemoryStore
from odysseus.scout_enrich import build_market_map
from odysseus.scout_scoring import compute_conviction
from odysseus.scout_signals import (
    is_noise_repo,
    parse_arxiv_atom,
    parse_exa_launch_results,
    parse_github_repos,
    parse_hf_items,
    parse_hn_hits,
    parse_sec_hits,
)
from odysseus.sourcing import StartupSourcingEngine


class _Resp:
    def __init__(self, status: int, body: Any):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else ""

    def json(self):
        return self._body


class _MockHttp:
    async def get(self, url: str, **_kw):
        if "api.github.com/search/repositories" in url:
            return _Resp(200, {
                "items": [
                    {
                        "name": "VoltKernel",
                        "full_name": "arjun-labs/VoltKernel",
                        "html_url": "https://github.com/arjun-labs/VoltKernel",
                        "homepage": "https://voltkernel.dev",
                        "description": "Ultra-fast Rust inference kernel for edge voice agents",
                        "topics": ["ai", "inference", "rust", "agents"],
                        "language": "Rust",
                        "stargazers_count": 640,
                        "forks_count": 48,
                        "fork": False,
                        "created_at": "2026-11-29T00:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "owner": {"login": "arjun-labs", "type": "Organization", "html_url": "https://github.com/arjun-labs"},
                    },
                    {
                        "name": "awesome-llm-list",
                        "full_name": "someone/awesome-llm-list",
                        "html_url": "https://github.com/someone/awesome-llm-list",
                        "description": "Curated list of LLM links",
                        "stargazers_count": 1200,
                        "fork": False,
                        "created_at": "2026-12-01T00:00:00Z",
                        "owner": {"login": "someone"},
                    },
                ]
            })
        if url.endswith("/repos/arjun-labs/VoltKernel"):
            return _Resp(200, {
                "stargazers_count": 820,
                "forks_count": 62,
                "homepage": "https://voltkernel.dev",
                "description": "Sub-10ms Rust inference kernel for voice agents and edge LLMs",
            })
        if url.endswith("/repos/arjun-labs/VoltKernel/contributors?per_page=5"):
            return _Resp(200, [{"login": "arjunrao"}])
        if url.endswith("/repos/arjun-labs/VoltKernel/readme"):
            raw = base64.b64encode(b"# VoltKernel\nBuilt by ex-DeepMind kernel engineers for sub-10ms voice agents.").decode("ascii")
            return _Resp(200, {"content": raw})
        if url.endswith("/users/arjunrao"):
            return _Resp(200, {
                "name": "Arjun Rao",
                "login": "arjunrao",
                "html_url": "https://github.com/arjunrao",
                "bio": "Ex-DeepMind systems engineer building VoltKernel",
                "company": "DeepMind",
                "location": "Bengaluru",
                "twitter_username": "arjunrao_dev",
                "followers": 420,
            })
        if "hn.algolia.com" in url and "show_hn" in url:
            return _Resp(200, {
                "hits": [
                    {
                        "objectID": "42999111",
                        "title": "Show HN: VoltKernel – Sub-10ms voice agent runtime in Rust",
                        "url": "https://voltkernel.dev",
                        "author": "arjunrao",
                        "points": 185,
                        "num_comments": 44,
                        "created_at": "2026-12-08T12:00:00Z",
                    }
                ]
            })
        if "huggingface.co/api/models" in url:
            return _Resp(200, [
                {"id": "KinetixAI/pulse-voice-1b", "likes": 95, "downloads": 18000, "trendingScore": 42.0, "pipeline_tag": "audio-to-audio", "tags": ["voice", "agents"]},
                {"id": "meta-llama/Llama-4-8B", "likes": 5000, "downloads": 900000, "trendingScore": 99.0},
            ])
        if "huggingface.co/api/spaces" in url:
            return _Resp(200, [])
        if "export.arxiv.org" in url:
            return _Resp(200, """<?xml version="1.0" encoding="UTF-8"?>
            <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
              <entry>
                <id>https://arxiv.org/abs/2612.00123</id>
                <published>2026-12-07T00:00:00Z</published>
                <title>DexGrasp: Dexterous Robotic Manipulation via World Models</title>
                <summary>We release weights and simulation code at https://github.com/dexgrasp-ai/DexGrasp for warehouse robotics.</summary>
                <arxiv:comment>Code: https://github.com/dexgrasp-ai/DexGrasp</arxiv:comment>
                <author><name>Maya Lin</name></author>
                <category term="cs.RO"/>
              </entry>
              <entry>
                <id>https://arxiv.org/abs/2612.00999</id>
                <published>2026-12-07T00:00:00Z</published>
                <title>Pure Theory Without Artifacts</title>
                <summary>A theoretical bound on optimization with no code released.</summary>
                <author><name>Theory Author</name></author>
                <category term="cs.LG"/>
              </entry>
            </feed>""")
        if "efts.sec.gov" in url:
            return _Resp(200, {
                "hits": {"hits": [
                    {
                        "_id": "0001234567-26-000001:primary_doc.xml",
                        "_source": {
                            "display_names": ["VoltKernel Inc. (CIK 0001999111)"],
                            "ciks": ["0001999111"],
                            "biz_locations": ["San Francisco, CA"],
                            "file_date": "2026-12-05",
                            "adsh": "0001234567-26-000001",
                        },
                    },
                    {
                        "_source": {"display_names": ["Alpha Seed Fund IV LP"], "ciks": ["0001111111"], "file_date": "2026-12-05"},
                    },
                ]}
            })
        return _Resp(404, {})

    async def aclose(self):
        pass


class _MockExa:
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def search(self, query: str, **kw):
        self.calls.append((query, kw))
        if "VoltKernel" in query:
            return SimpleNamespace(results=[
                SimpleNamespace(
                    url="https://voltkernel.dev/blog/seed",
                    title="VoltKernel launches sub-10ms voice kernel",
                    highlights=["Ex-DeepMind engineers Arjun Rao launched VoltKernel for low-latency voice agents."],
                )
            ])
        return SimpleNamespace(results=[
            SimpleNamespace(
                url="https://x.com/sarahchen_ai/status/123",
                title="Sarah Chen launching TraceVault — AI agent eval firewall",
                author="Sarah Chen",
                highlights=["Left Anthropic to build TraceVault: deterministic runtime guardrails and evals for enterprise agents."],
            )
        ])


class _MockAttio:
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._b = SimpleNamespace(call=lambda name, args: (name, args))

    async def _call(self, req):
        name, args = req
        self.calls.append((name, args))
        if name == "search-records":
            if "knowninc" in str(args.get("query") or "").lower():
                return json.dumps({"results": [{"record_id": "rec_known", "attributes": {"name": "KnownInc"}}]})
            return json.dumps({"results": []})
        if name == "create-record":
            return json.dumps({"data": {"id": {"record_id": "rec_volt_1"}}})
        if name == "create-note":
            return json.dumps({"data": {"id": {"note_id": "note_1"}}})
        return "{}"


class _FakeChat:
    def __init__(self):
        self.sent: list[str] = []
        self.choices: list[tuple[str, str, list[str]]] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def choose(self, text: str, oid: str, options: list[str]) -> None:
        self.choices.append((text, oid, list(options)))


def test_signal_parsers_and_noise_filters():
    assert is_noise_repo("awesome-agents", "curated links")
    assert is_noise_repo("Llama-4", "weights", owner="meta-llama")
    assert is_noise_repo("my-fork", "forked", is_fork=True)
    assert not is_noise_repo("VoltKernel", "Rust inference kernel", owner="arjun-labs")

    ref_now = datetime(2026, 12, 9, tzinfo=timezone.utc)
    gh = parse_github_repos({
        "items": [
            {
                "name": "VoltKernel",
                "full_name": "arjun-labs/VoltKernel",
                "html_url": "https://github.com/arjun-labs/VoltKernel",
                "homepage": "https://voltkernel.dev",
                "description": "Rust inference kernel",
                "topics": ["rust", "ai"],
                "language": "Rust",
                "stargazers_count": 500,
                "forks_count": 20,
                "fork": False,
                "created_at": "2026-11-29T00:00:00Z",
                "owner": {"login": "arjun-labs"},
            },
            {
                "name": "awesome-rust",
                "full_name": "u/awesome-rust",
                "description": "Curated list",
                "stargazers_count": 9000,
                "fork": False,
                "owner": {"login": "u"},
            },
        ]
    }, now=ref_now)
    assert len(gh) == 1 and gh[0]["name"] == "VoltKernel"
    assert gh[0]["metrics"]["stars_per_day"] == 50.0

    hn = parse_hn_hits({"hits": [
        {"objectID": "1", "title": "Show HN: NanoEval – Fast LLM eval CLI", "url": "https://nanoeval.dev", "author": "dev1", "points": 92, "num_comments": 19},
        {"objectID": "2", "title": "Show HN: Low signal", "points": 2},
    ]})
    assert len(hn) == 1 and hn[0]["name"] == "NanoEval" and hn[0]["metrics"]["hn_points"] == 92

    hf = parse_hf_items([
        {"id": "KinetixAI/pulse-voice-1b", "likes": 90, "downloads": 12000, "trendingScore": 35.0, "pipeline_tag": "audio"},
        {"id": "openai/whisper-large", "likes": 9000, "trendingScore": 99.0},
    ], kind="model")
    assert len(hf) == 1 and hf[0]["name"] == "KinetixAI"

    arx = parse_arxiv_atom("""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>https://arxiv.org/abs/2612.00001</id>
        <title>FastSim: Differentiable Robotics Sim</title>
        <summary>Code at https://github.com/fastsim/FastSim</summary>
        <author><name>Ada Lovelace</name></author>
        <category term="cs.RO"/>
      </entry>
      <entry>
        <id>https://arxiv.org/abs/2612.00002</id>
        <title>NoCodePaper</title>
        <summary>Only proofs here.</summary>
        <author><name>Bob</name></author>
      </entry>
    </feed>""")
    assert len(arx) == 1 and arx[0]["name"] == "FastSim" and "github.com/fastsim/FastSim" in arx[0]["github_url"]

    sec = parse_sec_hits({"hits": {"hits": [
        {"_source": {"display_names": ["Acme Robotics Inc. (CIK 0001888222)"], "ciks": ["0001888222"], "biz_locations": ["Austin, TX"], "file_date": "2026-12-01", "adsh": "0001888222-26-000001"}},
        {"_source": {"display_names": ["Growth Ventures Fund II LP"], "ciks": ["0001111222"], "file_date": "2026-12-01"}},
    ]}})
    assert len(sec) == 1 and sec[0]["name"] == "Acme Robotics Inc."

    exa = parse_exa_launch_results("X Launches", [
        SimpleNamespace(url="https://x.com/builder1/status/99", title="Builder1 launching AgentSandbox", highlights=["Open-source microVM sandbox for AI agents"]),
    ])
    assert len(exa) == 1 and exa[0]["x_handle"] == "builder1"


def test_conviction_scoring_breakout_and_market_map():
    conv = compute_conviction(
        {
            "name": "VoltKernel",
            "website": "https://voltkernel.dev",
            "one_liner": "Sub-10ms Rust inference kernel for voice agents",
            "founders": "Arjun Rao",
            "sources": ["GitHub", "Show HN", "SEC Form D"],
            "sector": "rust, ai, inference, agents",
            "stage": "Pre-seed",
            "metrics": {"github_stars": 640, "stars_per_day": 64.0, "hn_points": 185, "sec_form_d": 1},
        },
        builders=[{"name": "Arjun Rao", "affiliations": "DeepMind", "followers": 420}],
        snapshots=[{"day": "2026-12-01", "github_stars": 120, "signal_count": 1}, {"day": "2026-12-08", "github_stars": 640, "signal_count": 3}],
    )
    assert conv["total"] >= 80
    assert conv["is_breakout"] is True
    assert conv["convergence_score"] == 20
    assert conv["builder_score"] >= 18
    assert conv["velocity_score"] >= 20

    mm = build_market_map([
        {"id": "1", "name": "VoltKernel<script>", "score": 90, "sources": ["GitHub"], "sector": "inference, devtools", "one_liner": "Fast <img src=x> kernel", "score_breakdown": {"is_breakout": True}},
        {"id": "2", "name": "DexGrasp", "score": 72, "sources": ["arXiv"], "sector": "robotics", "one_liner": "Warehouse robot grasping"},
    ], query="AI")
    assert mm["total"] == 2 and len(mm["segments"]) == 2
    assert "<script>" not in mm["html"] and "&lt;script&gt;" in mm["html"]


async def test_end_to_end_scout_graph_enrich_attio_gate_and_web(tmp_path: Path):
    db = UnifiedDB(tmp_path / "scout.db")
    try:
        j = Journal(tmp_path / "j.jsonl")
        kg = KnowledgeGraph(db, "1", j)
        kg.assert_fact("Priya Nair", "works_at", "DeepMind", subject_type="person", object_type="company", source="mail")
        kg.assert_fact("Priya Nair", "has_email", "priya@deepmind.example", subject_type="person", object_type="email", source="mail")

        attio = _MockAttio()
        exa = _MockExa()
        fixed_now = datetime(2026, 12, 9, 9, 5)
        eng = StartupSourcingEngine(
            db,
            "1",
            j,
            exa=exa,
            http_client=_MockHttp(),
            knowledge=kg,
            attio=attio,
            now=lambda: fixed_now,
            at="09:00",
        )

        # 1. Multi-source sync converges GitHub + Show HN + SEC Form D for VoltKernel
        sync_res = await eng.sync()
        assert sync_res["fetched"] >= 5
        assert sync_res["sources"]["github"] == 1
        assert sync_res["sources"]["hn"] == 1
        assert sync_res["sources"]["huggingface"] == 1
        assert sync_res["sources"]["arxiv"] == 1
        assert sync_res["sources"]["sec_form_d"] == 1

        # Verify Exa calls obeyed build-with-exa skill (bare highlights=True + objective)
        assert exa.calls and all(kw.get("contents") == {"highlights": True} and kw.get("objective") for _q, kw in exa.calls)

        # 2. Hybrid search + breakout detection
        search_res = await eng.scout_search("rust voice inference", live=False, limit=10)
        assert search_res["results"] and search_res["results"][0]["name"] == "VoltKernel"
        breakouts = eng.list_breakouts(days=7, limit=10)
        assert any(b["name"] == "VoltKernel" for b in breakouts)

        # 3. Deep enrichment pulls GitHub contributors + README + Exa + KnowledgeGraph warm intro paths
        det = await eng.enrich("VoltKernel", deep_web=True)
        assert det is not None
        assert det["metrics"]["github_stars"] >= 820
        assert any(b["handle"] == "arjunrao" for b in det["builders"])
        assert any("Priya Nair" in wp["contact"] for wp in det["warm_paths"])
        assert "VoltKernel" in det["conviction_summary"]

        # 4. Custom thesis creation + rescoring
        th = eng.upsert_thesis({
            "name": "Physical Robotics",
            "include_keywords": ["robotics", "warehouse", "grasp"],
            "stages": ["pre-seed", "research"],
        })
        assert th["id"] == "physical_robotics"
        assert eng.rescore_all(th["id"]) >= 4

        # 5. Two-Lock Security Kernel audit & Gate rules
        reg = CapabilityRegistry()
        tainted_flag = [False]
        eng.register_into(reg, tainted_fn=lambda _t: ["mail"] if tainted_flag[0] else [])
        reg.audit()
        gate = Gate(j)
        reg.bind(gate, register_rules=True)
        assert gate.decide("mcp__odysseus__scout_search", {"query": "voice"}) == ALLOW
        assert gate.decide("mcp__odysseus__scout_enrich", {"name_or_id": "VoltKernel"}) == ALLOW
        assert gate.decide("mcp__odysseus__scout_push_attio", {"name_or_id": "VoltKernel"}) == ASK
        assert gate.decide("mcp__odysseus__scout_thesis", {"action": "upsert", "name": "Test"}) == ALLOW
        tainted_flag[0] = True
        assert gate.decide("mcp__odysseus__scout_thesis", {"action": "upsert", "name": "Test"}) == ASK

        # 6. Attio push creates record + dossier note and marks startup as attio
        pushed = await eng.push_to_attio("VoltKernel")
        assert pushed["ok"] is True and pushed["created"] is True and pushed["record_id"] == "rec_volt_1"
        assert any(c[0] == "create-note" and "Odysseus Scout Dossier" in c[1]["title"] for c in attio.calls)
        assert eng.get_startup_detail("VoltKernel")["status"] == "attio"

        # 7. ScoutWeb behind Door + WebAppChannel (fail-closed 401 -> 200 with Bearer token)
        app = web.Application()
        door = Door()
        app.router.add_route("*", "/{tail:.*}", door._handle)

        class _Runner:
            session_id = "s"
            context_tokens = 0
            lost_session = False
            compacted = False
            stuck_why = ""
            day_room = None
            async def run(self, *_a, **_kw): ...
            async def forget_session(self): ...

        s = Settings(telegram_token="t", owner_id=1, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path, web_token="scout-secret-tok")
        conv = Conversation(s, j, Ledger(j), _Runner(), MemoryStore(tmp_path / "m"))
        conv.sourcing = eng
        chat = _FakeChat()
        conv.own_chat = chat

        web_ch = WebAppChannel(
            token="scout-secret-tok",
            owner_id=1,
            conversation=conv,
            journal=j,
            sourcing=eng,
            status_provider=lambda: {"runtime": "stateless", "open_goals": 0, "devices": 0, "sourcing_enabled": True},
        )
        web_ch.attach(door)

        async with TestClient(TestServer(app)) as client:
            r_html = await client.get("/app/scout")
            assert r_html.status == 200 and "Odysseus Scout" in await r_html.text()

            r_unauth = await client.get("/app/api/scout/stats")
            assert r_unauth.status == 401

            hdr = {"Authorization": "Bearer scout-secret-tok"}
            r_stats = await client.get("/app/api/scout/stats", headers=hdr)
            assert r_stats.status == 200
            st_json = await r_stats.json()
            assert st_json["counts"]["total"] >= 4 and st_json["builders"] >= 1

            r_search = await client.get("/app/api/scout/search?q=robotics&live=0", headers=hdr)
            assert r_search.status == 200 and (await r_search.json())["results"]

            r_brk = await client.get("/app/api/scout/breakouts", headers=hdr)
            assert r_brk.status == 200

            r_bld = await client.get("/app/api/scout/builders", headers=hdr)
            assert r_bld.status == 200 and (await r_bld.json())["builders"]

            r_ent = await client.get("/app/api/scout/entity?id=VoltKernel", headers=hdr)
            assert r_ent.status == 200 and (await r_ent.json())["name"] == "VoltKernel"

            r_mm = await client.get("/app/api/scout/market-map", headers=hdr)
            assert r_mm.status == 200 and (await r_mm.json())["segments"]

            r_csv = await client.get("/app/api/scout/export.csv?include_passed=1", headers=hdr)
            assert r_csv.status == 200 and "builder_score" in await r_csv.text()

            r_st = await client.post("/app/api/scout/status", headers=hdr, json={"id": "DexGrasp", "status": "shortlisted"})
            assert r_st.status == 200 and (await r_st.json())["status"] == "shortlisted"

        # 8. Conversation /scout commands + router + config
        await conv.handle(1, "/scout breakouts", chat)
        await conv.handle(1, "/scout theses", chat)
        await conv.handle(1, "/scout map", chat)
        await conv.handle(1, "/scout enrich DexGrasp", chat)
        assert any("Breakout Radar" in m for m in chat.sent)
        assert any("Saved Scout Theses" in m for m in chat.sent)
        assert any("Market Map" in m for m in chat.sent)
        assert any("DexGrasp" in m for m in chat.sent)

        router = IntentToolRouter(threshold=4, max_tools=12)
        assert "crm" in router.classify_domains("Find breakout GitHub and arXiv AI builders like Harmonic")

        loaded = load(
            {
                "TELEGRAM_BOT_TOKEN": "t",
                "OWNER_TELEGRAM_ID": "1",
                "ANTHROPIC_API_KEY": "k",
                "EXA_API_KEY": "e",
                "GITHUB_TOKEN": "ghp_test",
                "ODYSSEUS_SOURCING_SOURCES": "github,hn,arxiv",
            },
            env_file=tmp_path / "none.env",
        )
        assert loaded.github_token == "ghp_test"
        assert loaded.sourcing_sources == ("github", "hn", "arxiv")
    finally:
        db.close()
