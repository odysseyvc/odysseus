"""When the firm's database cannot be reached, the journal says why, safely; and a sign-in that has lapsed is told of once.

The servers are the stand-ins the other tests use. Every token, key and address here is made up.
"""
from __future__ import annotations

import asyncio
import json

from odysseus.apps import HIDDEN, safe_error
from odysseus.attio import LAPSED, Attio, McpBackend, NotSignedIn, cause, sign_in_refused
from odysseus.journal import Journal
from odysseus.lapsed import Direct, said_direct
from odysseus.mcpapp import McpApp

from test_attio import FakeAttio, opener
from test_mcpapp import FakeService

TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
KEY = "madeupkey_9f3b7c1e5a2d8046b1c7e3f9a5d2"      # made up, and in no vendor's format


class Refused(Exception):
    """An HTTP error as the library raises it: the status is on the response it came with."""

    def __init__(self, status, text):
        super().__init__(text)
        self.response = type("Response", (), {"status_code": status})()


class MCPError(Exception):
    """Named as the protocol library names its own error, with the number it carries."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def unreached(journal):
    return [r for r in journal.read() if r["kind"] == "unreached"]


def test_an_errors_words_are_kept_without_anything_that_could_sign_anyone_in():
    said = safe_error(f"Client error '401 Unauthorized' for url 'https://mcp.attio.com/mcp?code=8842917&state=xyz' Authorization: Bearer {TOKEN}")
    assert "401 Unauthorized" in said and "https://mcp.attio.com/mcp?[hidden]" in said and said.endswith("Authorization: [hidden] [hidden]")
    assert safe_error(f"the server refused Bearer {TOKEN}") == "the server refused Bearer [hidden]"
    assert TOKEN not in said and "8842917" not in said and "state=xyz" not in said
    for secret, text in ((KEY, f"api_key={KEY} was rejected"), (TOKEN, f'{{"access_token": "{TOKEN}", "error": "invalid_token"}}'),
                         ("hunter2secret", "password: hunter2secret is wrong"), (KEY, f"the key {KEY} is not known"),
                         ("refreshme99", "refresh_token=refreshme99&grant_type=refresh_token")):
        assert secret not in safe_error(text), text
    assert "invalid_token" in safe_error(f'{{"access_token": "{TOKEN}", "error": "invalid_token"}}')
    assert safe_error("Your verification code is 482915") == HIDDEN, "the helper that hides sign-in codes from the model is used here too"
    assert safe_error("All connection attempts failed") == "All connection attempts failed", "an ordinary reason is kept as it is"
    assert len(safe_error("x " * 400)) == 200 and "\n" not in safe_error("one\ntwo") and safe_error(None) == ""


def test_the_cause_is_the_status_the_safe_opening_of_the_message_and_each_member_of_a_group():
    one = cause(Refused(401, f"Client error '401 Unauthorized' for url 'https://mcp.attio.com/mcp?token={TOKEN}'"))
    assert one == {"error": "Refused", "status": 401, "message": "Client error '401 Unauthorized' for url 'https://mcp.attio.com/mcp?[hidden]'"}
    group = ExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("inner", [Refused(403, "Forbidden")]), ConnectionError("All connection attempts failed"),
                                                               MCPError(-32001, f"Session terminated, key={KEY}")])
    got = cause(group)
    assert got["group"] == "ExceptionGroup" and got["error"] == "Refused" and got["status"] == 403 and got["message"] == "Forbidden"
    assert got["members"] == ["Refused: Forbidden", "ConnectionError: All connection attempts failed", "MCPError: Session terminated, key=[hidden]"]
    assert KEY not in json.dumps(got)
    assert cause(MCPError(-32001, "Request timed out")) == {"error": "MCPError", "code": -32001, "message": "Request timed out"}
    assert cause(ConnectionError()) == {"error": "ConnectionError"}
    assert len(cause(ConnectionError("x" * 900))["message"]) == 200


def test_a_refused_sign_in_is_told_from_a_network_fault():
    for e in (NotSignedIn("x"), Refused(401, "no"), Refused(403, "no"), MCPError(-32000, "invalid_token: the access token expired"),
              RuntimeError("Token has expired"), RuntimeError("401 Unauthorized"), ExceptionGroup("g", [ExceptionGroup("h", [Refused(401, "x")])]),
              type("OAuthTokenError", (Exception,), {})("refresh failed")):
        assert sign_in_refused(e), repr(e)
    for e in (ConnectionError("All connection attempts failed"), TimeoutError(), Refused(502, "Bad gateway"), Refused(429, "Too many requests"),
              MCPError(-32001, "Request timed out"), RuntimeError("connection lost"), ExceptionGroup("g", [OSError("getaddrinfo failed")])):
        assert not sign_in_refused(e), repr(e)


async def world(tmp_path, fail):
    journal, sent = Journal(tmp_path / "j.jsonl"), []

    async def send(text):
        sent.append(text)
    attio = Attio(FakeAttio(fail=fail), journal)
    attio.sign_ins = Direct(tmp_path / "lapsed_direct.json", journal, send)
    return attio, attio.handlers(), journal, sent


async def test_a_network_fault_is_written_down_with_its_cause_and_the_owner_is_not_told_to_sign_in(tmp_path):
    fault = ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError(f"All connection attempts failed for https://mcp.attio.com/mcp?token={TOKEN}")])
    attio, h, journal, sent = await world(tmp_path, fault)
    out = await h["attio_find"]({})
    assert out["is_error"] and out["content"][0]["text"] == "Attio could not be reached: ConnectionError", "the model is told what it was told before"
    await attio.sign_ins.wait()
    line, = unreached(journal)
    assert (line["service"], line["where"], line["error"], line["group"]) == ("attio", "attio.call", "ConnectionError", "ExceptionGroup")
    assert line["message"] == "All connection attempts failed for https://mcp.attio.com/mcp?[hidden]" and "sign_in" not in line and "status" not in line
    assert line["members"] == ["ConnectionError: All connection attempts failed for https://mcp.attio.com/mcp?[hidden]"]
    assert TOKEN not in (tmp_path / "j.jsonl").read_text(encoding="utf-8") and sent == []


async def test_a_refused_sign_in_is_said_as_that_and_the_owner_is_told_once_and_not_every_morning(tmp_path):
    refused = ExceptionGroup("unhandled errors in a TaskGroup", [Refused(401, f"Client error '401 Unauthorized' for url 'https://mcp.attio.com/mcp' Bearer {TOKEN}")])
    attio, h, journal, sent = await world(tmp_path, refused)
    out = await h["attio_find"]({})
    assert out["is_error"] and out["content"][0]["text"] == LAPSED, "not 'could not be reached': it was reached, and refused"
    await attio.sign_ins.wait()
    line, = unreached(journal)
    assert line["status"] == 401 and line["sign_in"] is True and line["error"] == "Refused" and TOKEN not in json.dumps(line)
    assert sent == [said_direct("attio", "Attio")]
    assert "the firm's database" in sent[0] and "/disconnect attio" in sent[0] and "/connect attio" in sent[0] and "—" not in sent[0] and "401" not in sent[0]
    # The next morning, and the one after: the same failure, written down each time, said to the owner no more.
    for _ in range(2):
        await h["attio_find"]({})
        await attio.sign_ins.wait()
    assert len(unreached(journal)) == 3 and len(sent) == 1
    # After a restart: a new object over the same file.
    again, h2, _, sent2 = await world(tmp_path, refused)
    await h2["attio_find"]({})
    await again.sign_ins.wait()
    assert sent2 == []
    assert [r for r in journal.read() if r["kind"] == "lapsed"] and [r["told"] for r in journal.read() if r["kind"] == "lapsed"] == [1]
    # Signed in again: a call gets through, and a sign-in that lapses after that is news once more.
    again._b.fail = None
    assert not (await h2["attio_find"]({})).get("is_error")
    again._b.fail = refused
    again._tools = {}
    await h2["attio_find"]({})
    await again.sign_ins.wait()
    assert sent2 == [said_direct("attio", "Attio")]


async def test_a_notice_that_could_not_be_sent_is_said_at_the_next_failure(tmp_path):
    journal, sent, down = Journal(tmp_path / "j.jsonl"), [], [True]

    async def send(text):
        if down[0]:
            raise ConnectionError("the chat is unreachable too")
        sent.append(text)
    direct = Direct(tmp_path / "lapsed_direct.json", journal, send)
    direct.lapsed("attio", "Attio")
    await direct.wait()
    assert sent == [] and not (tmp_path / "lapsed_direct.json").exists()
    down[0] = False
    direct.lapsed("attio", "Attio")
    direct.lapsed("attio", "Attio")
    await direct.wait()
    assert sent == [said_direct("attio", "Attio")]


async def test_the_layout_read_that_fails_says_what_was_inside_the_group(tmp_path):
    class Down(FakeAttio):
        async def call(self, name, arguments):
            raise ExceptionGroup("unhandled errors in a TaskGroup", [Refused(401, "Unauthorized")])
    journal, sent = Journal(tmp_path / "j.jsonl"), []

    async def send(text):
        sent.append(text)
    attio = Attio(Down(), journal)
    attio.sign_ins = Direct(tmp_path / "lapsed_direct.json", journal, send)
    assert await attio.layout() == ""
    await attio.sign_ins.wait()
    old, = [r for r in journal.read() if r["kind"] == "tool"]
    assert old["name"] == "attio_layout" and old["error"] == "ExceptionGroup", "the line that was there is still there"
    line, = unreached(journal)
    assert (line["where"], line["group"], line["error"], line["status"], line["sign_in"]) == ("attio.layout", "ExceptionGroup", "Refused", 401, True)
    assert line["members"] == ["Refused: Unauthorized"] and len(sent) == 1
    # A refresh of a layout already held is awaited by nobody: its failure is written down all the same.
    good = Attio(FakeAttio(), journal)
    good._layout, good._b = (0.0, "the layout as last read"), Down()
    good.warm()
    await asyncio.gather(good._reading, return_exceptions=True)
    await asyncio.sleep(0)
    assert unreached(journal)[-1]["where"] == "attio.layout.refresh" and unreached(journal)[-1]["status"] == 401


async def test_a_session_that_cannot_open_is_written_down_through_the_real_backend(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")
    for fail, said in ((NotSignedIn("Attio is not connected, or its sign-in has lapsed."), LAPSED),
                       (OSError("getaddrinfo failed"), "Attio could not be reached: OSError")):
        attio = Attio(McpBackend(None, opener=opener([], fail=fail)), journal)
        out = await attio.handlers()["attio_run"]({"tool": "whoami", "arguments": {}})
        assert out["is_error"] and out["content"][0]["text"] == said
    first, second = unreached(journal)
    assert first["error"] == "NotSignedIn" and first["sign_in"] is True and second["error"] == "OSError" and second["message"] == "getaddrinfo failed"


async def test_another_service_with_a_server_of_its_own_is_treated_the_same(tmp_path):
    journal, sent = Journal(tmp_path / "j.jsonl"), []

    async def send(text):
        sent.append(text)
    app = McpApp("granola", FakeService(fail=Refused(403, "Forbidden: token revoked")), journal)
    app.sign_ins = Direct(tmp_path / "lapsed_direct.json", journal, send)
    out = await app.handlers()["granola_find"]({})
    assert out["is_error"] and "sign-in has lapsed or was withdrawn" in out["content"][0]["text"]
    await app.sign_ins.wait()
    line, = unreached(journal)
    assert (line["service"], line["where"], line["status"], line["sign_in"]) == ("granola", "mcpapp.call", 403, True)
    assert sent == [said_direct("granola", "Granola")] and "/connect granola" in sent[0]
    down = McpApp("granola", FakeService(fail=ConnectionError("no route")), journal)
    assert "could not be reached: ConnectionError" in (await down.handlers()["granola_find"]({}))["content"][0]["text"]
    assert unreached(journal)[-1]["message"] == "no route" and "sign_in" not in unreached(journal)[-1]


def test_a_status_the_library_dropped_is_read_back_from_the_last_refused_response_and_only_while_fresh():
    import time as _time
    from odysseus import attio
    opaque = RuntimeError(attio.OPAQUE)
    attio._refused_last.clear()
    assert "status" not in attio.cause(opaque) and not attio.sign_in_refused(opaque)
    attio._refused_last.update(status=401, host="db.example", at=_time.monotonic())
    try:
        got = attio.cause(opaque)
        assert got["status"] == 401 and got["status_from"] == "db.example" and attio.sign_in_refused(opaque)
        assert "status" not in attio.cause(RuntimeError("the network went away")), "only for the one opaque sentence"
        attio._refused_last.update(status=503)
        assert attio.cause(opaque)["status"] == 503 and not attio.sign_in_refused(opaque)
        attio._refused_last.update(status=401, at=_time.monotonic() - attio.STATUS_FRESH_S - 1)
        assert "status" not in attio.cause(opaque) and not attio.sign_in_refused(opaque), "an old refusal explains nothing"
    finally:
        attio._refused_last.clear()
