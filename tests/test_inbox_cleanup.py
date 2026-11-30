"""Clearing out the inbox: archiving everything a search matches under one question, and finding out how to unsubscribe.

The mailbox is a stand-in that holds messages, answers searches a page at a time and records what it was asked to do.
Nothing here touches a real account. The shapes it returns are the ones the other mail tests use.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from odysseus import agent as agent_mod
from odysseus import apps as A
from odysseus import tidy
from odysseus import tools as tools_mod
from odysseus.apps import MAIL_ARCHIVE_ALL, MAIL_UNSUBSCRIBE, AppError, Apps
from odysseus.journal import Journal
from odysseus.memory import MemoryStore
from odysseus.tools import make_gate, make_tool_server, routine_tools

from test_slice import FakeSpec

NOW = datetime(2026, 11, 17, 10, 0)
PROMOS = "category:promotions older_than:14d"
LEAVE = "<mailto:leave@paper.example?subject=unsubscribe%20me>, <https://paper.example/u/abc123>, <http://old.paper.example/u/abc123>"


def message(n, sender, day, promo=True, headers=None):
    at = datetime(2026, 1, 5) + timedelta(days=day)
    return {"messageId": f"m{n:03d}", "threadId": f"t{n:03d}", "sender": sender, "subject": f"Offer {n}", "messageTimestamp": at.strftime("%Y-%m-%dT09:00:00Z"),
            "labelIds": ["INBOX", *(["CATEGORY_PROMOTIONS"] if promo else [])], "preview": {"body": "Buy now."},
            **({"payload": {"headers": headers}} if headers else {})}


def mailbox_messages():
    """47 promotions from six senders across 2026, and three letters from a person."""
    out, n = [], 0
    for sender, count in (("Shop Deals <deals@shop.example>", 30), ("The Paper <news@paper.example>", 10), ("air@fly.example", 3),
                          ("Bank <offers@bank.example>", 2), ("gym@fit.example", 1), ("Books <hello@books.example>", 1)):
        for _ in range(count):
            n += 1
            out.append(message(n, sender, n * 6))
    out[39]["payload"] = {"headers": [{"name": "List-Unsubscribe", "value": LEAVE}, {"name": "List-Unsubscribe-Post", "value": "List-Unsubscribe=One-Click"}]}
    for k in range(3):
        n += 1
        out.append(message(n, "Priya Nair <priya@example.com>", 300 + k, promo=False))
    return out


class FakeMailbox:
    def __init__(self, fail_on=None):
        self.mail, self.calls, self.fail_on = mailbox_messages(), [], fail_on

    def _matching(self, query):
        inbox_only = query.startswith("in:inbox (") and query.endswith(")")
        inner = query[len("in:inbox ("):-1] if inbox_only else query
        found = [m for m in self.mail if not inbox_only or "INBOX" in m["labelIds"]]
        if inner.startswith("from:"):
            found = [m for m in found if inner[5:] in m["sender"].lower()]
        elif inner.startswith("category:promotions"):
            found = [m for m in found if "CATEGORY_PROMOTIONS" in m["labelIds"]]
        return sorted(found, key=lambda m: m["messageTimestamp"], reverse=True)

    def execute(self, slug, arguments):
        self.calls.append((slug, dict(arguments)))
        if slug == "GMAIL_FETCH_EMAILS":
            found, start, size = self._matching(arguments["query"]), int(arguments.get("page_token") or 0), int(arguments["max_results"])
            page = {"messages": [{k: v for k, v in m.items() if k != "payload"} for m in found[start: start + size]]}
            if start + size < len(found):
                page["nextPageToken"] = str(start + size)
            return page
        if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
            return next(m for m in self.mail if m["messageId"] == arguments["message_id"])
        if slug == "GMAIL_ADD_LABEL_TO_EMAIL":
            if arguments["message_id"] == self.fail_on:
                raise AppError("the mail service said 503")
            m = next(m for m in self.mail if m["messageId"] == arguments["message_id"])
            m["labelIds"] = [x for x in m["labelIds"] if x not in arguments["remove_label_ids"]]
            return {"id": m["messageId"]}
        raise AssertionError(f"nothing here should call {slug}")

    def inbox(self):
        return [m["messageId"] for m in self.mail if "INBOX" in m["labelIds"]]

    def did(self, slug):
        return [a for s, a in self.calls if s == slug]

    def connected(self):
        return {"gmail": True, "googlecalendar": False}

    def connect_link(self, toolkit):
        return f"https://connect.example/{toolkit}"


def rig(tmp_path, approve=True, **kw):
    journal = Journal(tmp_path / "journal.jsonl")
    backend = FakeMailbox(**kw)
    apps = Apps(backend, journal, lambda: NOW, tz="Asia/Kolkata")
    apps.retry_wait_s = 0
    gate = make_gate(journal, lambda: NOW, apps=apps)
    h = apps.handlers()
    asked = []

    async def asker(approval):
        asked.append(approval.text)
        gate.resolve(approval.id, approve)
    gate.set_asker(asker)
    return SimpleNamespace(journal=journal, backend=backend, apps=apps, gate=gate, h=h, asked=asked,
                           archive=gate.guarded(MAIL_ARCHIVE_ALL, h["mail_archive_all"]))


def text(out):
    return out["content"][0]["text"]


def rows(x):
    return [r for r in x.journal.read() if r["kind"] == "tool" and r.get("name") == "mail_archive_all"]


async def test_the_question_shows_the_count_the_dates_the_main_senders_and_the_search(tmp_path):
    x = rig(tmp_path)
    assert isinstance(await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS}), PermissionResultAllow)
    q = x.asked[0]
    assert q.startswith("Archive these 47 messages?") and "47 messages in your inbox match this search:\n" + PROMOS in q
    assert "Oldest: 11 Jan 2026. Newest: 14 Oct 2026." in q
    senders = q.split("Most are from:\n")[1].split("\n\n")[0].splitlines()
    assert senders == ["  deals@shop.example (30)", "  news@paper.example (10)", "  air@fly.example (3)", "  offers@bank.example (2)",
                       "  gym@fit.example (1)", "  and 1 other sender"]
    assert q.endswith("Archiving takes them out of the inbox. Nothing is deleted: each one stays in All Mail and can still be searched for.")
    assert "Shop Deals" not in q and "Offer 1" not in q, "addresses and counts, not the senders' own words"
    assert not x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL"), "asking archives nothing"


async def test_on_the_owners_yes_the_messages_leave_the_inbox_and_the_count_is_reported_and_recorded(tmp_path):
    x = rig(tmp_path)
    assert (await x.archive({"query": PROMOS}))["is_error"], "not approved yet: the second lock holds"
    out = await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS})
    said = text(await x.archive(out.updated_input))
    assert "Archived 47 messages" in said and "Nothing was deleted" in said
    assert x.backend.inbox() == ["m048", "m049", "m050"], "what did not match stays"
    assert all(m["labelIds"] for m in x.backend.mail) and len(x.backend.mail) == 50, "nothing is deleted"
    assert all(a["remove_label_ids"] == ["INBOX"] for a in x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL"))
    assert rows(x)[-1]["ok"] and rows(x)[-1]["archived"] == 47 and rows(x)[-1]["matched"] == 47
    assert x.apps.pop_changes() == [f"archived 47 messages matching {PROMOS!r}"]
    assert (await x.archive({"query": PROMOS}))["is_error"], "one approval, one run"


async def test_a_declined_question_archives_nothing(tmp_path):
    x = rig(tmp_path, approve=False)
    assert isinstance(await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS}), PermissionResultDeny)
    assert (await x.archive({"query": PROMOS}))["is_error"]
    assert len(x.backend.inbox()) == 50 and not x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL") and not x.apps.pop_changes()


async def test_a_mailbox_that_grew_by_more_than_a_tenth_since_the_question_is_not_archived(tmp_path):
    x = rig(tmp_path)
    out = await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS})
    x.backend.mail += [message(100 + k, "new@sender.example", 200 + k) for k in range(5)]       # 5 new on 47 shown
    said = await x.archive(out.updated_input)
    assert said["is_error"] and "Nothing was archived" in text(said) and "shown 47 messages, and 5 that match now were not among them" in text(said)
    assert len(x.backend.inbox()) == 55 and not x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL")
    assert rows(x)[-1]["ok"] is False and rows(x)[-1]["fresh"] == 5
    assert (await x.archive(out.updated_input))["is_error"], "the old approval is spent: the owner is asked again"

    y = rig(tmp_path / "y")
    out = await y.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS})
    y.backend.mail += [message(100 + k, "new@sender.example", 200 + k) for k in range(4)]       # within a tenth
    assert "Archived 51 messages" in text(await y.archive(out.updated_input))


async def test_one_approval_covers_no_more_than_the_cap_and_says_there_are_more(tmp_path, monkeypatch):
    monkeypatch.setattr(tidy, "ARCHIVE_MOST", 20)
    monkeypatch.setattr(A, "ARCHIVE_PAGE", 8)
    x = rig(tmp_path)
    out = await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS})
    assert x.asked[0].startswith("Archive these 20 messages?") and "More than 20 messages in your inbox match" in x.asked[0]
    assert "the 20 newest of them and no more" in x.asked[0]
    assert all("page_token" in a for a in x.backend.did("GMAIL_FETCH_EMAILS")[1:]), "read a page at a time"
    said = text(await x.archive(out.updated_input))
    assert "Archived 20 messages" in said and "More match than one approval covers" in said
    assert len(x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL")) == 20 and len(x.backend.inbox()) == 30
    assert "m047" not in x.backend.inbox() and "m001" in x.backend.inbox(), "the newest went, the oldest wait for the next question"


async def test_a_failure_midway_stops_says_how_many_went_and_is_not_tried_again(tmp_path):
    x = rig(tmp_path, fail_on="m037")        # the eleventh newest of the 47
    out = await x.gate.permission(MAIL_ARCHIVE_ALL, {"query": PROMOS})
    said = await x.archive(out.updated_input)
    assert said["is_error"] and "Archived 15 of 47 and then stopped: the mail service said 503" in text(said)
    assert "the 31 after them were not attempted" in text(said) and "Nothing was tried again" in text(said)
    labelled = [a["message_id"] for a in x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL")]
    assert len(labelled) == 16 and labelled.count("m037") == 1, "two groups of eight, and the one that failed was sent once"
    assert len(x.backend.inbox()) == 50 - 15 and "m037" in x.backend.inbox()
    assert rows(x)[-1]["ok"] is False and rows(x)[-1]["archived"] == 15
    assert x.apps.pop_changes() == [f"archived 15 of 47 messages matching {PROMOS!r}, then it failed"]


async def test_a_search_that_matches_nothing_or_is_empty_is_not_put_to_the_owner(tmp_path):
    x = rig(tmp_path)
    for args in ({"query": "from:nobody@nowhere.example"}, {"query": "  "}, {}):
        assert isinstance(await x.gate.permission(MAIL_ARCHIVE_ALL, args), PermissionResultDeny)
    assert not x.asked and not x.backend.did("GMAIL_ADD_LABEL_TO_EMAIL")


async def test_unsubscribe_hands_back_what_the_message_offers_and_does_nothing(tmp_path):
    x = rig(tmp_path)
    assert isinstance(await x.gate.permission(MAIL_UNSUBSCRIBE, {"sender": "news@paper.example"}), PermissionResultAllow) and not x.asked
    said = text(await x.h["mail_unsubscribe"]({"sender": "news@paper.example"}))
    assert "By email: a message to leave@paper.example, with the subject 'unsubscribe me'" in said
    assert "By a web page: https://paper.example/u/abc123" in said and "http://old.paper.example" not in said, "only a secure address is passed on"
    assert "Nothing has been done: nothing was sent and no page was opened." in said and "Do not tell the owner they are unsubscribed" in said
    assert {s for s, _ in x.backend.calls} == {"GMAIL_FETCH_EMAILS", "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"}, "it only reads"
    assert x.backend.did("GMAIL_FETCH_EMAILS")[0] == {"query": "from:news@paper.example", "max_results": 1, "verbose": False}
    assert len(x.backend.inbox()) == 50 and not x.apps.pop_changes()


async def test_unsubscribe_says_so_when_the_message_offers_nothing_and_refuses_what_is_not_a_sender(tmp_path):
    x = rig(tmp_path)
    said = text(await x.h["mail_unsubscribe"]({"sender": "deals@shop.example"}))
    assert "offers no way to unsubscribe in its headers, or the mail service did not pass its headers on" in said and "Nothing was done" in said
    assert "No message from ghost@nowhere.example was found" in text(await x.h["mail_unsubscribe"]({"sender": "ghost@nowhere.example"}))
    for bad in ("", "everyone", "a@b.co OR in:anywhere", "news@paper.example is:unread"):
        assert (await x.h["mail_unsubscribe"]({"sender": bad}))["is_error"]


def test_the_header_is_read_wherever_the_mail_service_puts_it_and_only_two_kinds_of_address_are_taken():
    got = tidy.unsubscribe_targets({"headers": {"list-unsubscribe": "<mailto:a@b.example>, <javascript:alert(1)>, <https://b.example/u?x=1>"}})
    assert got == {"mail": [("a@b.example", "", "")], "web": ["https://b.example/u?x=1"], "one_click": False}
    assert tidy.unsubscribe_targets({"listUnsubscribe": "<mailto:not an address>, <ftp://b.example/u>"}) == {"mail": [], "web": [], "one_click": False}
    assert tidy.unsubscribe_targets({"subject": "hello"}) == {"mail": [], "web": [], "one_click": False}


def test_unattended_runs_get_neither_tool_and_a_conversation_gets_both(tmp_path, monkeypatch):
    x = rig(tmp_path)
    assert MAIL_ARCHIVE_ALL not in x.gate.always_allowed() and MAIL_ARCHIVE_ALL in A.GUARDED
    for name in (MAIL_ARCHIVE_ALL, MAIL_UNSUBSCRIBE):
        assert name not in routine_tools(with_apps=True)
    monkeypatch.setattr(tools_mod, "create_sdk_mcp_server", lambda name, tools: [t.name for t in tools])
    memory = MemoryStore(tmp_path / "memory")
    full = make_tool_server(FakeSpec(), x.journal, memory, gate=x.gate, apps=x.apps)
    assert "mail_archive_all" in full and "mail_unsubscribe" in full
    for server in (make_tool_server(FakeSpec(), x.journal, memory, read_only=True, apps=x.apps),
                   make_tool_server(FakeSpec(), x.journal, memory, read_only=True, apps=x.apps, mail_only=True)):
        assert "mail_search" in server and "mail_archive_all" not in server and "mail_unsubscribe" not in server


def test_the_instructions_say_archive_not_delete_and_look_not_unsubscribed():
    said = agent_mod.APPS_PROMPT + A.SCHEMAS["mail_archive_all"][0] + A.SCHEMAS["mail_unsubscribe"][0]
    assert "mail_archive_all" in agent_mod.APPS_PROMPT and "mail_unsubscribe" in agent_mod.APPS_PROMPT
    assert "it never deletes" in said and "nothing here moves mail to the bin" in said and "never open it yourself" in said
    assert "composio" not in said.lower() and "—" not in said and "–" not in said
