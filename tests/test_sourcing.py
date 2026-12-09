"""Tests for Daily Startup Sourcing Engine (`odysseus/sourcing.py`)."""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from odysseus.config import Settings, load
from odysseus.conversation import Conversation
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.memory import MemoryStore
from odysseus.sourcing import (
    StartupSourcingEngine,
    parse_emergent_html,
    parse_exa_cohort_results,
    parse_surge_html,
    parse_yc_payload,
    score_startup,
)


class _Chat:
    def __init__(self):
        self.sent: list[str] = []
        self.choices: list[tuple[str, str, list[str]]] = []
        self.files: list[tuple[str, bytes, str]] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def draft(self, _draft_id: int, _text: str) -> None:
        pass

    async def ask(self, _text: str, _approval_id: str, thread: bool = False) -> None:
        pass

    async def choose(self, text: str, offer_id: str, options: list[str]) -> None:
        self.choices.append((text, offer_id, list(options)))

    async def send_file(self, name: str, data: bytes | None = None, handle: str = "", kind: str = "document", caption: str = "") -> None:
        self.files.append((name, data or b"", caption))


class _Resp:
    def __init__(self, status: int, body: Any):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else ""

    def json(self):
        return self._body


class _FakeHttp:
    async def get(self, url: str):
        if "yc-oss.github.io" in url and "india" in url:
            return _Resp(200, [
                {
                    "name": "VayuRobotics",
                    "website": "https://vayurobotics.example.com",
                    "one_liner": "Autonomous warehouse robotics and AI vision agents for factories",
                    "batch": "W26",
                    "all_locations": ["Bengaluru, India"],
                    "industries": ["Robotics", "AI"],
                    "stage": "Early",
                    "url": "https://ycombinator.example.com/companies/vayurobotics",
                },
                {
                    "name": "KnownMegaCorp",
                    "website": "https://knownmegacorp.example.com",
                    "one_liner": "Enterprise logistics ERP built across Asia",
                    "batch": "W26",
                    "all_locations": ["Mumbai, India"],
                    "industries": ["SaaS"],
                    "stage": "Early",
                },
                {
                    "name": "LateStageInc",
                    "website": "https://latestage.example.com",
                    "one_liner": "Legacy enterprise workflow portal",
                    "batch": "S18",
                    "all_locations": ["San Francisco, USA"],
                    "industries": ["SaaS"],
                    "stage": "Series C",
                },
            ])
        if "surgeahead.com" in url:
            return _Resp(200, """
                <a href="https://www.surgeahead.com/companies/vayurobotics/">VayuRobotics - Autonomous AI factory vision</a>
                <a href="https://www.surgeahead.com/companies/novapay/">NovaPay - Instant cross-border treasury for exporters</a>
            """)
        if "marginalrevolution.com" in url:
            return _Resp(200, """
                <ul>
                    <li><a href="https://bioloop.example.in">Kiran Verma</a>, building low-cost fermentation bioreactors in Pune, India.</li>
                </ul>
            """)
        return _Resp(404, {})

    async def aclose(self):
        pass


def test_parsers_and_thesis_scoring():
    yc = parse_yc_payload("YC India", [
        {"name": "LumenGrid", "website": "https://lumengrid.example.in", "one_liner": "Grid AI dispatch", "batch": "W26", "all_locations": ["Bengaluru"], "industries": ["Climate", "AI"]},
        {"name": "ExitedCo", "website": "https://exited.example.com", "status": "Acquired"},
    ])
    assert len(yc) == 1 and yc[0]["name"] == "LumenGrid"

    surge = parse_surge_html('<a href="https://www.surgeahead.com/companies/novapay/">NovaPay - Cross-border B2B rails</a>')
    assert len(surge) == 1 and surge[0]["name"] == "NovaPay"

    ev = parse_emergent_html('<li>Kiran Verma, developing affordable solid-state sensors in Hyderabad, India.</li>')
    assert len(ev) == 1 and ev[0]["cohort"] == "Emergent Ventures India"

    exa_items = parse_exa_cohort_results("Antler India", [
        SimpleNamespace(url="https://pineflow.example.com", title="PineFlow | Voice AI Agents", highlights=["Building voice agents in India"]),
    ])
    assert len(exa_items) == 1 and exa_items[0]["name"] == "PineFlow"

    early_sc, tag = score_startup(yc[0], source_count=2)
    late_sc, _ = score_startup({"name": "OldCo", "stage": "Series C", "geography": "London"}, source_count=1)
    assert early_sc >= 80 and "India" in tag and late_sc == 0


async def test_sourcing_sync_crm_dedup_csv_and_conversation_flow(tmp_path: Path):
    db = UnifiedDB(tmp_path / "src.db")
    try:
        j = Journal(tmp_path / "j.jsonl")

        async def _known_check(name: str, _domain: str) -> bool:
            return name == "KnownMegaCorp"

        class _FakeExa:
            def search(self, query: str, **_kw):
                if "Antler India" in query:
                    return SimpleNamespace(results=[
                        SimpleNamespace(url="https://antlerpick.example.com", title="AntlerPick - AI DevTools", highlights=["Pre-seed dev tools in Bengaluru"]),
                    ])
                return SimpleNamespace(results=[])

        fixed_now = datetime(2026, 12, 9, 9, 5)
        eng = StartupSourcingEngine(
            db, "owner", j, exa=_FakeExa(), known_check=_known_check,
            http_client=_FakeHttp(), now=lambda: fixed_now, at="09:00",
        )

        res = await eng.sync()
        assert res["fetched"] >= 5 and res["added"] >= 4
        # VayuRobotics appeared in BOTH YC and Surge so it merges sources & gains multi-source score boost!
        picks = await eng.shortlist(limit=10, mark_surfaced=False)
        names = [p["name"] for p in picks]
        assert "KnownMegaCorp" not in names  # Deduped against Attio CRM!
        assert names[0] == "VayuRobotics"
        assert set(picks[0]["sources"]) == {"YC", "Peak XV Surge"}

        # Test formula-safe CSV export
        eng.upsert_many([{"name": "=HYPERLINK(\"http://bad\")", "one_liner": "+formula", "sources": ["YC"], "geography": "India"}])
        csv_text = eng.export_csv().decode("utf-8-sig")
        assert "'=HYPERLINK" in csv_text and "'+formula" in csv_text
        assert "VayuRobotics" in csv_text

        # Test Conversation /sourcing commands + src_ button taps
        prompts_run: list[str] = []

        class _Runner:
            session_id = "s"
            context_tokens = 10
            lost_session = False
            compacted = False
            stuck_why = ""
            day_room = None

            async def run(self, prompt, on_text, preamble=None, images=None):
                prompts_run.append(prompt)
                await on_text("Handled sourcing follow-up.")
                return SimpleNamespace(status="done", text="Handled sourcing follow-up.", cost_usd=0.0, turns=1, detail="", first_word_s=0.1, tokens={})

            async def forget_session(self):
                pass

        s = Settings(telegram_token="t", owner_id=1, anthropic_api_key="k", exa_api_key="e", data_dir=tmp_path, sourcing_at="09:00", sourcing_count=6)
        conv = Conversation(s, j, Ledger(j), _Runner(), MemoryStore(tmp_path / "m"))
        conv.sourcing = eng
        chat = _Chat()
        conv.own_chat = chat

        await conv.handle(1, "/sourcing", chat)
        assert len(chat.choices) == 1
        digest_txt, oid, btns = chat.choices[0]
        assert "VayuRobotics" in digest_txt and btns == ["Draft outreach", "Add top to Attio", "Export CSV"]

        # Re-running /sourcing does not resurface already-surfaced VayuRobotics
        picks_after = await eng.shortlist(limit=10, mark_surfaced=False)
        assert "VayuRobotics" not in [p["name"] for p in picks_after]

        # Tap button 0 -> Draft outreach
        ack = await conv.handle_choice(1, oid, 0)
        assert "Drafting outreach" in ack
        await asyncio.sleep(0.05)
        assert prompts_run and "VayuRobotics" in prompts_run[0]

        # /sourcing export delivers CSV attachment
        await conv.handle(1, "/sourcing export", chat)
        assert len(chat.files) == 1 and chat.files[0][0].endswith(".csv") and b"VayuRobotics" in chat.files[0][1]

        # /sourcing pass marks company passed cleanly
        await conv.handle(1, "/sourcing pass NovaPay", chat)
        assert any("NovaPay" in m and "passed" in m for m in chat.sent)

        # Two-Lock Gate registration + taint safety check
        reg = CapabilityRegistry()
        tainted_box = [False]
        eng.register_into(reg, tainted_fn=lambda _t: ["mail"] if tainted_box[0] else [])
        gate = Gate(j)
        reg.bind(gate, register_rules=True)
        assert gate.decide("mcp__odysseus__sourcing_shortlist", {}) == ALLOW
        assert gate.decide("mcp__odysseus__sourcing_mark", {"name": "NovaPay", "status": "passed"}) == ALLOW
        tainted_box[0] = True
        assert gate.decide("mcp__odysseus__sourcing_mark", {"name": "NovaPay", "status": "passed"}) == ASK

        # Router routes sourcing / YC / Surge / Emergent Ventures prompts to crm domain
        router = IntentToolRouter(threshold=4, max_tools=12)
        assert "crm" in router.classify_domains("Pull today's YC and Emergent Ventures sourcing list")

        # Settings load defaults
        loaded = load({"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e"}, env_file=tmp_path / "none.env")
        assert loaded.sourcing_at == "09:00" and loaded.sourcing_count == 8
    finally:
        db.close()
