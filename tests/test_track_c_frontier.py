"""Unit tests for Track C: Teach-a-Task browser procedures, multi-account Founder Graph push, dossiers, crystallization, and /scorecard."""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

from odysseus.brief import Briefer
from odysseus.commands import dispatch_command
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.journal import Journal, Ledger
from odysseus.kernel.browser_engine import NativeBrowserEngine, PageSnapshot
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.scorecard import compute_journal_scorecard, format_scorecard_markdown


def _settings(tmp_path):
    return Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
    )


def test_browser_teach_a_task_record_replay_and_takeover(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")
    takeovers = []

    class _FakeDriver:
        def __init__(self):
            self.actions = []

        async def open_page(self, sid, prof_dir, url):
            self.actions.append(("open", url))
            return PageSnapshot(
                url=url,
                title="Portal",
                elements=[{"idx": 1, "role": "textbox", "name": "Query"}],
                text_excerpt="Ready",
                screenshot_png=b"png-open",
                live_view_url="https://live.example.test/s1",
            )

        async def snapshot(self, sid, with_screenshot=False):
            return PageSnapshot(url="https://portal.example.test", title="Portal", elements=[], text_excerpt="Ready")

        async def act(self, sid, action, target, value=""):
            self.actions.append((action, target, value))
            if "2fa" in value.lower():
                return PageSnapshot(
                    url="https://portal.example.test/verify",
                    title="2FA Verification",
                    elements=[],
                    text_excerpt="Two-factor authentication code required",
                    screenshot_png=b"png-2fa",
                    human_gate="2fa",
                    live_view_url="https://live.example.test/2fa",
                )
            return PageSnapshot(url="https://portal.example.test/search", title="Results", elements=[], text_excerpt="Done")

        async def close_page(self, sid):
            return None

        async def close_all(self):
            return None

    async def _on_takeover(sid, url, reason, png, *, live_view_url=""):
        takeovers.append((sid, url, reason, png, live_view_url))

    drv = _FakeDriver()
    eng = NativeBrowserEngine(tmp_path / "profiles", journal, driver=drv, on_takeover=_on_takeover)

    async def _case():
        opened = await eng.open("https://portal.example.test")
        assert not opened.get("is_error")
        sid = list(eng._active.keys())[0]

        rec_start = eng.record_procedure(sid, mode="start")
        assert not rec_start.get("is_error")
        await eng.act(sid, "type", "1", "{query}")
        saved = eng.record_procedure(sid, mode="save", name="check-portal", description="Search portal", params=["query"])
        assert not saved.get("is_error") and "check-portal" in saved["content"][0]["text"]

        listed = eng.list_procedures()
        assert "check-portal" in listed["content"][0]["text"]

        # Normal replay substitutes parameter
        rep_ok = await eng.replay_procedure("check-portal", params={"query": "Acme Robotics"})
        assert not rep_ok.get("is_error")
        assert ("type", "1", "Acme Robotics") in drv.actions

        # Replay hitting 2FA pauses and emits takeover with screenshot + live URL
        rep_2fa = await eng.replay_procedure("check-portal", params={"query": "trigger 2fa"})
        assert "paused" in rep_2fa["content"][0]["text"].lower()
        assert takeovers and takeovers[-1][2] == "2fa"
        assert takeovers[-1][3] == b"png-2fa"
        assert takeovers[-1][4] == "https://live.example.test/2fa"

    asyncio.run(_case())

    # Gate lock verification: web_procedure_replay must stay floor=True and decide=ASK
    reg = CapabilityRegistry()
    eng.register_into(reg)
    spec = reg.get("web_procedure_replay")
    assert spec is not None
    assert spec.floor is True
    assert spec.never_cover is True


def test_founder_graph_multi_account_ambient_ingest_and_push_debounce(tmp_path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "j.jsonl")
    calls = []

    class _MultiApps:
        def __init__(self):
            self._acct = "a1"

        async def for_each_account(self, kit, fn):
            out = []
            for aid in ("a1", "a2"):
                self._acct = aid
                out.append(await fn({"id": aid, "name": aid}))
            return out

        async def my_address(self):
            return f"partner@{self._acct}.example.test"

        async def messages_for_code(self, query, limit=5, *, verbose=True):
            calls.append((self._acct, verbose, limit))
            if self._acct == "a1":
                return [{"id": "m1", "sender": "Ava Rao <ava@northwind-ai.example.test>", "subject": "Seed deck intro", "snippet": "Raising pre-seed"}]
            return [{"id": "m2", "sender": "Ben Li <ben@kestrel-bio.example.test>", "subject": "Founder intro", "snippet": "Building bio tools"}]

        async def events_between(self, s, e):
            return []

    fg = FounderIntelligenceGraph(db, "1", journal, apps=_MultiApps(), now=lambda: datetime(2026, 12, 22, 10, 0, 0))
    fg.push_ingest_debounce_s = 600.0

    r1 = asyncio.run(fg.handle_push_event({"event_type": "mail_delta", "payload": {"historyId": "10"}}))
    assert r1 is not None and r1["created"] == 2
    assert len(calls) == 2 and all(v is False for _, v, _ in calls)

    # Debounced on immediate second push
    r2 = asyncio.run(fg.handle_push_event({"event_type": "calendar_delta", "payload": {}}))
    assert r2 is not None and r2["debounced"] is True
    assert len(calls) == 2


def test_briefer_graph_context_scores_and_company_stealth_match(tmp_path):
    class _StubFG:
        def history(self, key):
            if "acme" in key.lower():
                return {
                    "entity": {
                        "status": "watching",
                        "relationship_score": 0.72,
                        "current_company": "Acme Robotics",
                        "pedigree_score": 45,
                        "momentum_score": 60,
                        "warmest_path": "Intro via Dana",
                    },
                    "interactions": [{"happened_at": "2026-12-10", "verdict": "met", "summary": "Strong demo."}],
                }
            return None

    class _StubRadar:
        def feed(self, min_score=35, limit=50):
            return [{
                "person_name": "Different Alias",
                "company": "Acme Robotics",
                "domain": "acmerobotics.example.test",
                "stealth_score": 78,
                "stage": "forming",
                "signal_types": ["github_velocity", "departures"],
            }]

    j_b = Journal(tmp_path / "j.jsonl")
    br = Briefer(
        lambda s, e: asyncio.sleep(0, result=[]),
        lambda q: asyncio.sleep(0, result=("done", "", 0.0)),
        lambda m: asyncio.sleep(0, result=None),
        j_b,
        Ledger(j_b),
        10.0,
        state_file=tmp_path / "briefs.json",
        founder_graph=_StubFG(),
        stealth_radar=_StubRadar(),
    )
    ctx = br._graph_context([{"name": "Sam Patel", "email": "sam@acmerobotics.example.test"}])
    assert "scores=ped:45/mom:60" in ctx
    assert "Intro via Dana" in ctx
    assert "stealth_score=78/100" in ctx


def test_distill_candidate_pipeline_and_code_mode_hint(tmp_path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    j = Journal(tmp_path / "j.jsonl")
    kg = KnowledgeGraph(db, "1", j)
    cand = kg.distill_candidate("Build weekly memo PDF", ["mail_search", "run_code", "render_pdf"], "Delivered PDF memo")
    assert cand is not None
    assert "Pipeline: `mail_search -> run_code -> render_pdf`" in cand["body"]
    assert "Code Mode tip:" in cand["body"]
    assert "approval gates" in cand["body"]


def test_scorecard_command_and_formatter(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.write("task_end", status="done", seconds=4.2, cost_usd=0.02)
    j.write("tool", name="mail_search", ok=True)
    db = UnifiedDB(tmp_path / "odysseus.db")
    kg = KnowledgeGraph(db, "1", j)
    kg.record_trajectory("Review", ["mail_search", "calendar_list"], "Done")

    sc = compute_journal_scorecard(j.read_tail(100), days=7)
    md = format_scorecard_markdown(sc, days=7, extras={"trajectories": 1, "verified_candidates": 2})
    assert "Compounding loop:" in md and "**1** trajectories" in md and "**2** verified upgrades" in md

    class _StubRunner:
        _db = db
        _tenant_id = "1"
        estimate = 0.0
        session_id = None
        compacted = False
        lost_session = False

        async def run(self, *a, **kw):
            raise AssertionError("model should never be called by /scorecard")

    sent = []

    class _StubChat:
        async def send(self, text):
            sent.append(text)

    conv = Conversation(_settings(tmp_path), j, Ledger(j), _StubRunner())
    handled = asyncio.run(dispatch_command(conv, "/scorecard 7", "/scorecard", _StubChat()))
    assert handled is True
    assert sent and "Journal Scorecard (last 7d)" in sent[0]
    assert "**1** trajectories" in sent[0]
