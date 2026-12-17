"""Tests for multi-account founder_backfill, Stage A NightlyEvolutionDaemon, and Stage B nightly_evolve."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any

import httpx

from odysseus.apps import Apps
from odysseus.attio import Attio
from odysseus.attio_rest import DirectRestAttioBackend, to_attio_text
from odysseus.founder_graph import (
    FounderIntelligenceGraph,
    extract_ambient_calendar_candidates,
)
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.evolve import EvolutionEngine
from odysseus.kernel.nightly_evolution import (
    NightlyEvolutionDaemon,
    detect_implicit_correction,
)
from odysseus.kernel.reflexion import ReflexionStore
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.stealth_radar import SIGNAL_WEIGHTS, StealthRadarEngine


def _init_proactive_tables(db: UnifiedDB) -> None:
    from odysseus.kernel.anticipate import ANTICIPATE_SCHEMA_SQL
    from odysseus.kernel.proactive import PROACTIVE_SCHEMA_SQL

    with db._lock:
        db._conn.executescript(ANTICIPATE_SCHEMA_SQL)
        db._conn.executescript(PROACTIVE_SCHEMA_SQL)
        db._conn.commit()


async def test_apps_for_each_account_and_scoped_my_address(tmp_path: Path):
    class _Backend:
        def accounts(self, kit: str) -> list[dict[str, str]]:
            return [{"id": "acc_1", "alias": "personal"}, {"id": "acc_2", "alias": "work"}]

        def execute(self, slug: str, args: dict[str, Any], acct_id: str | None = None) -> dict[str, Any]:
            if slug == "GMAIL_GET_PROFILE":
                return {"emailAddress": "alpha@personal.example" if acct_id == "acc_1" else "alpha@work.example"}
            return {}

    j = Journal(tmp_path / "apps.jsonl")
    apps = Apps(_Backend(), j, tz="UTC")

    seen: list[tuple[str, str]] = []

    async def probe(acct: dict[str, str]) -> str:
        if acct["id"] == "acc_1":
            addr = await apps.my_address()
            seen.append((acct["name"], addr))
            return addr
        raise RuntimeError("boom")

    outcomes = await apps.for_each_account("gmail", probe)
    assert len(outcomes) == 2
    assert outcomes[0][1] == "alpha@personal.example" and outcomes[0][2] is None
    assert outcomes[1][1] is None and isinstance(outcomes[1][2], RuntimeError)
    assert seen == [("personal", "alpha@personal.example")]


async def test_attio_rest_list_records_and_empty_search():
    seen_reqs: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_reqs.append((request.method, request.url.path, body))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": {"record_id": "rec_1"},
                        "values": {
                            "name": [{"full_name": "Kiran Rao"}],
                            "email_addresses": [{"email_address": "kiran@novagrid.example"}],
                        },
                    },
                    {
                        "id": {"record_id": "rec_2"},
                        "values": {
                            "name": [{"full_name": "Mira Sen"}],
                            "email_addresses": [{"email_address": "mira@aerocraft.example"}],
                        },
                    },
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    backend = DirectRestAttioBackend(api_key="attio_test_token", http_client=client)
    listed = await backend.call("list-records", {"object": "people", "limit": 40, "offset": 0})
    assert "records[2]:" in listed and "Kiran Rao" in listed
    searched = await backend.call("search-records", {"object": "people", "query": "", "limit": 15})
    assert "results[2]:" in searched
    assert seen_reqs[0][:2] == ("POST", "/v2/objects/people/records/query")
    assert seen_reqs[0][2] == {"limit": 40, "offset": 0}
    assert seen_reqs[1][:2] == ("POST", "/v2/objects/people/records/query")
    await client.aclose()


def test_calendar_extraction_allows_up_to_12_and_small_gmail():
    events = [
        {
            "id": "ev_small_gmail",
            "summary": "Quick Coffee",
            "start": {"dateTime": "2026-12-10T10:00:00"},
            "attendees": [
                {"email": "me@horizon.example", "self": True},
                {"email": "founder.dev@gmail.com", "displayName": "Dev Joshi"},
            ],
        },
        {
            "id": "ev_panel_10",
            "summary": "Demo Panel",
            "start": {"dateTime": "2026-12-11T14:00:00"},
            "attendees": [{"email": f"team{i}@horizon.example"} for i in range(9)]
            + [{"email": "nina@fluxbio.example", "displayName": "Nina Kapur"}],
        },
    ]
    cands = extract_ambient_calendar_candidates(events, my_emails={"me@horizon.example", "me@personal.example"})
    emails = {c["email"] for c in cands}
    assert "founder.dev@gmail.com" in emails
    assert "nina@fluxbio.example" in emails
    assert "team0@horizon.example" not in emails


async def test_backfill_history_multi_account_threads_attio_and_errors(tmp_path: Path):
    mail_calls: list[tuple[str, str, int, bool]] = []
    expanded_threads: list[str] = []

    class _MultiApps:
        def __init__(self) -> None:
            self._cur = "acct_personal"

        async def for_each_account(self, kit: str, fn):
            if kit == "gmail":
                accts = [{"id": "acct_personal", "name": "personal"}, {"id": "acct_work", "name": "work"}, {"id": "acct_broken", "name": "broken"}]
            else:
                accts = [{"id": "acct_work", "name": "work"}]
            out = []
            for a in accts:
                self._cur = a["id"]
                try:
                    out.append((a, await fn(a), None))
                except Exception as exc:
                    out.append((a, None, exc))
            return out

        async def my_address(self) -> str:
            return {"acct_personal": "owner@personal.example", "acct_work": "partner@fund.example"}.get(self._cur, "broken@err.example")

        async def messages_for_code(self, q: str, limit: int = 25, *, verbose: bool = False):
            mail_calls.append((self._cur, q, limit, verbose))
            if verbose:
                raise AssertionError("backfill_history must never pass verbose=True in header scan")
            assert limit <= 25
            if self._cur == "acct_broken":
                raise RuntimeError("APIStatusError: 413 simulated")
            if self._cur == "acct_work" and "Friday Review" in q:
                return [{
                    "messageId": "m_fr_root",
                    "threadId": "th_fr_1",
                    "sender": "Partner <colleague@fund.example>",
                    "subject": "Odyssey Friday Review — Dec 11",
                    "snippet": "Weekly notes attached below.",
                    "messageTimestamp": "2026-12-11T18:00:00Z",
                }]
            return []

        async def _fetch_thread(self, tid: str):
            expanded_threads.append(tid)
            if tid == "th_fr_1":
                return [
                    {
                        "messageId": "m_fr_root",
                        "threadId": tid,
                        "sender": "Partner <colleague@fund.example>",
                        "subject": "Odyssey Friday Review — Dec 11",
                        "messageText": "- Ritu Verma (Helios Compute) - Met; GPU fabric",
                        "messageTimestamp": "2026-12-11T18:00:00Z",
                    },
                    {
                        "messageId": "m_fr_reply",
                        "threadId": tid,
                        "sender": "Associate <assoc@fund.example>",
                        "subject": "Re: Odyssey Friday Review — Dec 11",
                        "messageText": "Nikhil | Karan Bansal | Orbit Bio | Diligence; enzyme design | intro by Asha Patel",
                        "messageTimestamp": "2026-12-11T19:00:00Z",
                    },
                ]
            return []

        async def events_between(self, s, e):
            return []

    class _FakeAttioBackend:
        async def list_tools(self):
            return []

        async def call(self, name: str, args: dict[str, Any]) -> str:
            assert name == "list-records"
            return to_attio_text({
                "records": [{
                    "id": {"record_id": "att_p1"},
                    "values": {
                        "name": [{"full_name": "Tara Menon"}],
                        "email_addresses": [{"email_address": "tara@kinetix.example"}],
                    },
                }]
            })

    now_dt = datetime(2026, 12, 17, 15, 0)
    db = UnifiedDB(tmp_path / "bf_multi.db", now=lambda: now_dt)
    j = Journal(tmp_path / "bf_multi.jsonl")
    attio = Attio(_FakeAttioBackend(), j)
    fg = FounderIntelligenceGraph(db, "1", j, apps=_MultiApps(), attio=attio, now=lambda: now_dt)

    reg = CapabilityRegistry()
    fg.register_into(reg)
    backfill_spec = next(s for s in reg.all() if s.name == "founder_backfill")
    tool_res = await backfill_spec.handler({"days": 180})
    txt = tool_res["content"][0]["text"]

    assert expanded_threads == ["th_fr_1"]
    assert all(not v for _a, _q, _lim, v in mail_calls)
    assert any(r["canonical_name"] == "Karan Bansal" for r in fg.recall("Orbit Bio"))
    assert any(r["canonical_name"] == "Ritu Verma" for r in fg.recall("Helios"))
    assert any(r["canonical_name"] == "Tara Menon" for r in fg.recall("Tara"))
    assert "review thread(s) expanded" in txt
    assert "Warnings/errors:" in txt and "413 simulated" in txt
    db.close()


async def test_nightly_evolution_full_loop(tmp_path: Path):
    now_box = [datetime(2026, 12, 17, 14, 0)]
    db = UnifiedDB(tmp_path / "evo.db", now=lambda: now_box[0])
    _init_proactive_tables(db)
    j = Journal(tmp_path / "evo.jsonl")

    evo = EvolutionEngine(
        db, "1", j,
        regression_runner=lambda: (True, "12/12"),
        now=lambda: now_box[0],
    )
    refl = ReflexionStore(db, "1", j, evolution=evo, now=lambda: now_box[0])
    fg = FounderIntelligenceGraph(db, "1", j, now=lambda: now_box[0])
    sr = StealthRadarEngine(db, "1", j, founder_graph=fg, now=lambda: now_box[0])

    from odysseus.kernel.anticipate import AnticipationEngine
    ant = AnticipationEngine(db, "1", j, now=lambda: now_box[0])

    class _DraftApps:
        async def messages_for_code(self, q: str, limit: int = 5, *, verbose: bool = True):
            return [{
                "messageId": "sent_1",
                "threadId": "th_99",
                "messageText": "- Let's meet Tuesday at 3pm.\n- Share your deck ahead.",
            }]

    daemon = NightlyEvolutionDaemon(
        db, "1", j,
        evolution=evo,
        reflexion=refl,
        anticipation=ant,
        apps=_DraftApps(),
        stealth_radar=sr,
        founder_graph=fg,
        tz="Asia/Kolkata",
        now=lambda: now_box[0],
    )

    # 1. Draft-vs-Sent voice diffing
    daemon.record_draft(
        to=["founder@orbital.example"],
        subject="Catching up next week",
        body=(
            "Dear Vikram,\n\nHope this finds you well! Thank you so much for reaching out to our team. "
            "We would love to catch up sometime next week when you have a free moment on your calendar "
            "to discuss everything in detail.\n\nBest regards,\nInvestor"
        ),
        thread_id="th_99",
    )

    # 2. Implicit correction detector
    assert detect_implicit_correction("ok", seconds_since_last_reply=20) is None
    assert detect_implicit_correction("too long, keep it brief", seconds_since_last_reply=500) is None
    hit = daemon.observe_owner_message("Way too long, please keep it brief", seconds_since_last_reply=45.0)
    assert hit is not None and hit["category"] == "reply-style"

    # 3. Repeated reflexion lessons -> promoted cleanly to verified (not auto-applied!)
    refl.record("Narrow web_fetch queries when timed out.", domain="web", tool="web_fetch", signature="web_fetch:example:timeout")
    refl.record("Narrow web_fetch queries when timed out.", domain="web", tool="web_fetch", signature="web_fetch:example:timeout")

    # 4. Stale open proactive offer -> expired/ignored
    prop = ant.evaluate_signal("mail_urgent", "Update", "Summary", urgency=0.8, fingerprint="fp_old")
    with db._lock:
        db._conn.execute(
            "UPDATE anticipation_proposals SET created_at = ? WHERE id = ?",
            ("2026-12-16T10:00:00", prop["id"]),
        )
        db._conn.execute(
            "INSERT INTO proactive_offers(offer_id, tenant_id, proposal_id, bundle_id, category, title, action_prompt, fingerprint, status, created_at) "
            "VALUES ('ant_old', '1', ?, '', 'mail_urgent', 'Update', 'act', 'fp_old', 'open', '2026-12-16T10:00:00')",
            (prop["id"],),
        )
        db._conn.commit()

    # 5. Deal-conversion backtesting -> weights adjust within [0.75x, 1.35x]
    fg.capture({"name": "Elena Vance", "company": "CryoGrid", "verdict": "diligence", "status": "diligence"})
    fg.capture({"name": "Mark Hollis", "company": "SlowNet", "verdict": "passed", "status": "passed"})
    sr.record_signal({"person_name": "Elena Vance", "signal_type": "cofounder_cluster", "title": "Co-founders formed"})
    sr.record_signal({"person_name": "Mark Hollis", "signal_type": "domain_crt_sh", "title": "New domain"})

    # Advance clock > 1h and write a journal sample, then run full sleep cycle
    now_box[0] = now_box[0] + timedelta(hours=2)
    j.write("task_end", status="done", seconds=4.2, first_word_s=1.1, cost_usd=0.02)

    summary = await daemon.run_nightly_cycle(min_draft_age_minutes=30)
    assert summary["skipped"] is False
    assert summary["drafts"]["matched"] == 1 and summary["drafts"]["lessons"] >= 2
    assert summary["reflexion"]["promoted"] == 1
    assert summary["proactive"]["expired_ignored"] == 1
    assert summary["stealth"]["updated"] == 2

    # Ensure StealthRadar weights adjusted directionally & stay bounded
    w_after = sr.get_signal_weights()
    assert w_after["cofounder_cluster"] > SIGNAL_WEIGHTS["cofounder_cluster"]
    assert w_after["domain_crt_sh"] < SIGNAL_WEIGHTS["domain_crt_sh"]

    # Verified upgrade waits for owner approval (never auto-applied!)
    cands = evo.list_candidates()
    assert len(cands) == 1 and cands[0]["status"] == "verified"

    # Weekly scorecard rendering via evolution_report tool
    evo.nightly = daemon
    reg = CapabilityRegistry()
    evo.register_into(reg)
    rep_spec = next(s for s in reg.all() if s.name == "evolution_report")
    sc_out = await rep_spec.handler({"scorecard": True})
    assert "Compounding Scorecard" in sc_out["content"][0]["text"]
    db.close()


def test_nightly_evolve_script_offline(tmp_path: Path):
    from scripts.nightly_evolve import main as nightly_main
    import sys

    jpath = tmp_path / "journal.jsonl"
    now_ts = datetime.now().timestamp()
    rows = [
        {"ts": now_ts - 60, "kind": "task_end", "status": "done", "seconds": 35.4, "first_word_s": 1.8, "via": "whatsapp"},
        {"ts": now_ts - 30, "kind": "tool", "name": "founder_backfill", "ok": False, "error": "413 Payload Too Large"},
    ]
    jpath.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    rdir = tmp_path / "reports"
    stubs_out = tmp_path / "stubs.py"

    old_argv = sys.argv
    try:
        sys.argv = [
            "nightly_evolve.py",
            "--journal", str(jpath),
            "--days", "1",
            "--report-dir", str(rdir),
            "--emit-stubs", str(stubs_out),
        ]
        assert nightly_main() == 0
    finally:
        sys.argv = old_argv

    mds = list(rdir.glob("*.md"))
    jsons = list(rdir.glob("*.json"))
    assert len(mds) == 1 and len(jsons) == 1 and stubs_out.exists()
    data = json.loads(jsons[0].read_text(encoding="utf-8"))
    assert len(data["regressions"]) == 2
    assert "founder_backfill" in stubs_out.read_text(encoding="utf-8")
