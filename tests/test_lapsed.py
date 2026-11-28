"""An expired sign-in is told of once, before a task fails on it; and what the connector's session is switched off from.

Everything here is made up. No test reaches a service.
"""
from __future__ import annotations

import sys
import types
from datetime import datetime, timezone

from odysseus.journal import Journal
from odysseus.lapsed import Lapsed, said, title

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def made(tmp_path, expired, active=None, fail_send=False):
    sent = []

    async def send(text):
        if fail_send:
            raise RuntimeError("not delivered")
        sent.append(text)
    journal = Journal(tmp_path / "j.jsonl")
    lap = Lapsed(lambda: list(expired), lambda kit: (active or {}).get(kit, []), tmp_path / "lapsed.json", journal, send, now=lambda: NOW)
    return lap, sent, journal


def acct(i, kit, alias="", when="2026-03-09T08:00:00Z"):
    return {"id": i, "toolkit": kit, "alias": alias, "when": when}


async def test_an_expired_sign_in_is_told_of_once_and_not_again_after_a_restart(tmp_path):
    lap, sent, journal = made(tmp_path, [acct("a1", "notion")])
    assert [d["id"] for d in await lap.check()] == ["a1"]
    assert sent == ['My sign-in to your Notion has expired, so I can\'t use it until you sign in again. Say "connect Notion" and I\'ll send the link.']
    assert await lap.check() == [] and len(sent) == 1
    again, sent2, _ = made(tmp_path, [acct("a1", "notion")])        # a restart: a new object, the same file
    assert await again.check() == [] and not sent2
    assert [r["told"] for r in journal.read() if r["kind"] == "lapsed"] == [1, 0, 0]


async def test_one_signed_in_to_again_under_the_same_name_is_only_the_old_entry(tmp_path):
    lap, sent, _ = made(tmp_path, [acct("a1", "googlesheets"), acct("a2", "gmail", "personal")],
                        {"googlesheets": [{"id": "b1", "alias": ""}], "gmail": [{"id": "b2", "alias": "work"}]})
    told = await lap.check()
    assert [d["id"] for d in told] == ["a2"], "the sheet was signed in to again; the personal mailbox was not"
    assert "Gmail (personal)" in sent[0]


async def test_what_expired_long_ago_is_recorded_and_not_announced(tmp_path):
    lap, sent, _ = made(tmp_path, [acct("a1", "notion", when="2026-01-02T08:00:00Z"), acct("a2", "github", when="not a date")])
    assert [d["id"] for d in await lap.check()] == ["a2"], "an unreadable date counts as new: silence is the worse mistake"
    assert await lap.check() == [] and len(sent) == 1


async def test_several_are_one_message_and_an_undelivered_one_is_said_at_the_next_round(tmp_path):
    two = [acct("a1", "notion"), acct("a2", "googlecalendar", "work")]
    assert said(two).count("\n- ") == 2 and "Google Calendar (work)" in said(two)
    lap, sent, journal = made(tmp_path, two, fail_send=True)
    assert await lap.check() == [] and not (tmp_path / "lapsed.json").exists()
    lap2, sent2, _ = made(tmp_path, two)
    assert len(await lap2.check()) == 2 and len(sent2) == 1


async def test_a_check_that_fails_is_journalled_and_stops_nothing(tmp_path):
    def broken():
        raise RuntimeError("the connector is down")
    sent = []

    async def send(text):
        sent.append(text)
    journal = Journal(tmp_path / "j.jsonl")
    assert await Lapsed(broken, lambda kit: [], tmp_path / "l.json", journal, send).check() == [] and not sent
    assert [r["where"] for r in journal.read() if r["kind"] == "error"] == ["lapsed.check"]


def test_a_service_is_named_as_a_person_would_name_it():
    assert [title(s) for s in ("gmail", "googlecalendar", "googlesheets", "notion", "github")] == ["Gmail", "Google Calendar", "Google Sheets", "Notion", "GitHub"]


def test_the_connectors_session_has_its_remote_machine_and_its_paid_tools_switched_off_and_every_call_is_noted(monkeypatch):
    from odysseus.apps import ComposioBackend
    asked, seen = {}, []

    class Session:
        def execute(self, slug, arguments=None, **more):
            return types.SimpleNamespace(result_type="completed", data={"ok": True}, log_id="log_1", error=None)

    class Fake:
        def __init__(self, api_key=None):
            self.sessions = types.SimpleNamespace(create=lambda **kw: asked.update(kw) or Session())
            self.connected_accounts = types.SimpleNamespace(list=lambda **kw: types.SimpleNamespace(items=[
                {"id": "a1", "toolkit": {"slug": "Notion"}, "alias": None, "updated_at": "2026-03-09T08:00:00Z", "status": "EXPIRED"},
                {"id": "", "toolkit": {"slug": "gmail"}}]))
    monkeypatch.setitem(sys.modules, "composio", types.SimpleNamespace(Composio=Fake))
    b = ComposioBackend("k", "u")
    b.note = lambda slug, ended, log: seen.append((slug, ended, log))
    assert b.execute("GMAIL_GET_PROFILE", {}) == {"ok": True}
    assert asked["sandbox"] == {"enable": False} and asked["instant"] is False and asked["manage_connections"] is False
    assert seen == [("GMAIL_GET_PROFILE", "completed", "log_1")]
    assert b.expired() == [{"id": "a1", "toolkit": "notion", "alias": "", "when": "2026-03-09T08:00:00Z"}]
