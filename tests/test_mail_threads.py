"""Unit tests for Multi-Account Thread Resolution, Persistent Index, Full-Thread Read & Search Fallback."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from odysseus.apps import Apps
from odysseus.journal import Journal


class _MultiMailboxBackend:
    """Two connected Gmail accounts (`work` and `personal`) with distinct threads & archived mail."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, dict[str, Any]]] = []
        self.accts = [
            {"id": "acc_work", "alias": "work"},
            {"id": "acc_personal", "alias": "personal"},
        ]
        # Threads per account
        self.threads: dict[str, dict[str, list[dict[str, Any]]]] = {
            "acc_work": {
                "thr_fri_1": [
                    {
                        "messageId": "m_f1_a",
                        "threadId": "thr_fri_1",
                        "sender": "Partner Maya <maya@fund.vc>",
                        "to": "owner@fund.vc",
                        "subject": "Friday Review — Dec 4",
                        "messageTimestamp": "2026-12-04T16:00:00Z",
                        "messageText": "Met Acme Robotics in the morning. First note.",
                    },
                    {
                        "messageId": "m_f1_b",
                        "threadId": "thr_fri_1",
                        "sender": "Associate Dev <dev@fund.vc>",
                        "to": "owner@fund.vc",
                        "subject": "Re: Friday Review — Dec 4",
                        "messageTimestamp": "2026-12-04T18:30:00Z",
                        "messageText": "Follow-up deep dive: Met Orbital Compute (intro by Arjun) and passed on Zeta.",
                    },
                ],
                "thr_fri_arch": [
                    {
                        "messageId": "m_f2_a",
                        "threadId": "thr_fri_arch",
                        "sender": "Partner Maya <maya@fund.vc>",
                        "to": "owner@fund.vc",
                        "subject": "Friday Review — Nov 27",
                        "messageTimestamp": "2026-11-27T17:00:00Z",
                        "archived": True,
                        "messageText": "Archived review: Met HyperScale AI (seed).",
                    }
                ],
            },
            "acc_personal": {
                "thr_p_1": [
                    {
                        "messageId": "m_p1",
                        "threadId": "thr_p_1",
                        "sender": "Gym <hello@gym.example>",
                        "to": "me@gmail.example",
                        "subject": "Membership renewal",
                        "messageTimestamp": "2026-12-10T10:00:00Z",
                        "messageText": "Annual renewal ready.",
                    }
                ],
            },
        }
        self.replied: list[tuple[str | None, dict[str, Any]]] = []
        self.drafted: list[tuple[str | None, dict[str, Any]]] = []

    def accounts(self, kit: str):
        return list(self.accts) if kit == "gmail" else []

    def connected(self) -> dict[str, bool]:
        return {"gmail": True, "googlecalendar": True}

    def execute(self, slug: str, arguments: dict[str, Any], account: str | None = None):
        self.calls.append((slug, account, dict(arguments)))
        acct = account or "acc_work"
        tmap = self.threads.get(acct, {})

        if slug == "GMAIL_FETCH_EMAILS":
            q = str(arguments.get("query") or "").lower()
            anywhere = "in:anywhere" in q
            clean_q = q.replace("in:anywhere", "").replace("in:inbox", "").strip().strip('"')
            hits = []
            for tid, msgs in tmap.items():
                for m in msgs:
                    # Simulate non-anywhere primary query missing archived mail when quoted or un-scoped unless relaxed to `in:anywhere`
                    if m.get("archived") and not anywhere and "friday" not in clean_q:
                        continue
                    blob = f"{m['subject']} {m['sender']} {m['messageText']}".lower()
                    if all(tok in blob for tok in clean_q.split() if ":" not in tok):
                        hits.append({k: v for k, v in m.items() if k != "messageText"} | {"snippet": m["messageText"][:40]})
            return {"messages": hits[: int(arguments.get("max_results") or 10)]}

        if slug == "GMAIL_FETCH_MESSAGE_BY_THREAD_ID":
            tid = str(arguments.get("thread_id") or "")
            if tid in tmap:
                # Deliberately return newest first so chronological sorting is tested too!
                return {"messages": list(reversed(tmap[tid]))}
            return {"messages": []}

        if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
            mid = str(arguments.get("message_id") or "")
            for msgs in tmap.values():
                for m in msgs:
                    if m["messageId"] == mid:
                        return m
            raise RuntimeError("404 Requested entity was not found")

        if slug == "GMAIL_REPLY_TO_THREAD":
            self.replied.append((account, dict(arguments)))
            return {"ok": True}

        if slug == "GMAIL_CREATE_EMAIL_DRAFT":
            self.drafted.append((account, dict(arguments)))
            return {"ok": True}

        return {}


async def _run_multi_account_flow(tmp_path: Path) -> None:
    backend = _MultiMailboxBackend()
    j = Journal(tmp_path / "j.jsonl")
    idx_file = tmp_path / "mail_index.json"
    apps = Apps(backend, j, state_file=idx_file)

    async def _small(_sys: str, txt: str):
        lines = [line.strip() for line in txt.splitlines() if "Met " in line]
        return ("\n".join(lines) or "NOTHING"), 0.0001

    apps.small = _small
    h = apps.handlers()

    # 1. Search "friday review" across both accounts without specifying account:
    #    finds it ONLY in `work` and annotates owning account cleanly.
    res_search = (await h["mail_search"]({"query": "friday review"}))["content"][0]["text"]
    assert "In the account work:" in res_search
    assert "In the account personal:" in res_search
    assert "Friday Review — Dec 4" in res_search
    assert "Matched only in account 'work'" in res_search

    # 2. Narrow quoted query without explicit `in:inbox` relaxes to `in:anywhere` when 0 hits come back!
    res_arch = (await h["mail_search"]({"query": '"Nov 27"'}))["content"][0]["text"]
    assert "Expanded search to archived/all mail" in res_arch
    assert "Friday Review — Nov 27" in res_arch

    # 3. mail_read(thread_id=...) reads BOTH messages in chronological order (`First note` before `Follow-up deep dive`)
    full_t = (await h["mail_read"]({"thread_id": "thr_fri_1"}))["content"][0]["text"]
    assert "[Message 1 of 2]" in full_t and "[Message 2 of 2]" in full_t
    assert full_t.index("First note.") < full_t.index("Follow-up deep dive")

    # 4. mail_read(message_id=..., full_thread=True) also returns the whole thread chronologically!
    full_via_mid = (await h["mail_read"]({"message_id": "m_f1_a", "full_thread": True}))["content"][0]["text"]
    assert "[Message 2 of 2]" in full_via_mid and "Orbital Compute" in full_via_mid

    # 5. mail_each expands ALL matching threads in full (and deduplicates messages within thr_fri_1!)
    each_res = (await h["mail_each"]({"query": "friday review", "question": "Every startup met and who introduced them."}))["content"][0]["text"]
    assert "Acme Robotics" in each_res
    assert "Orbital Compute" in each_res
    assert "HyperScale AI" in each_res
    assert "thread thr_fri_1, 2 msgs" in each_res

    # 6. Restart Apps with persisted state_file -> drafting/replying to `thr_fri_1` without `account=`
    #    routes straight to `acc_work` from disk without asking "which account?"!
    backend2 = _MultiMailboxBackend()
    apps2 = Apps(backend2, j, state_file=idx_file)
    h2 = apps2.handlers()
    draft_res = (await h2["mail_draft"]({"thread_id": "thr_fri_1", "to": ["maya@fund.vc"], "subject": "Re: Friday Review", "body": "Agreed."}))["content"][0]["text"]
    assert "Saved as a draft" in draft_res
    assert backend2.drafted[0][0] == "acc_work"

    # 7. Even with an empty cold cache (brand-new thread_id never seen before), `mail_reply` probes
    #    read-only across accounts and finds `acc_work` cleanly instead of failing!
    apps3 = Apps(backend2, j, state_file=tmp_path / "cold.json")
    h3 = apps3.handlers()
    reply_res = (await h3["mail_reply"]({"thread_id": "thr_fri_arch", "to": ["maya@fund.vc"], "body": "Checking in on HyperScale."}))["content"][0]["text"]
    assert reply_res == "Sent."
    assert backend2.replied[0][0] == "acc_work"


def test_multi_account_full_thread_resolution_and_persistence(tmp_path: Path):
    asyncio.run(_run_multi_account_flow(tmp_path))
