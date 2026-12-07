"""Putting a kept file into a folder of the owner's Google Drive.

The connector is a stand-in: nothing here is handed to anyone or put anywhere. These tests cover which file and folder
are accepted, the order things happen in, when the owner is asked and what they are shown, what comes back, and that a
failure is never followed by a second try.
"""
from __future__ import annotations

from types import SimpleNamespace

from claude_agent_sdk import PermissionResultAllow

from odysseus import drive as drive_mod
from odysseus import tools as tools_mod
from odysseus.anyapp import AnyApp
from odysseus.apps import AppError
from odysseus.drive import DRIVE_PUT, LOOK, PLAIN, RESUMABLE, DriveFiles
from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.memory import MemoryStore
from odysseus.tools import make_gate, make_tool_server

from test_slice import FakeSpec

FOLDER, DOC = "1AbCdEfGhIjKlMnOp", "1ZzYyXxWwVvUuTt"
RECEIPT = b"%PDF-1.4 a receipt for a cab, 620 rupees"


class FakeDrive:
    """The connector, as far as this needs it: a folder that can be read, a place to hand a file to, and one upload."""

    def __init__(self, fail=None, answer=None):
        self.calls, self.staged, self.fail = [], [], fail
        self.answer = answer if answer is not None else {"data": {"id": "f1", "name": "receipt.pdf", "webViewLink": "https://drive.google.com/file/d/f1/view?usp=drivesdk",
                                                                  "parents": [FOLDER]}, "successful": True}
        self.things = {FOLDER: {"id": FOLDER, "name": "Expenses 2031", "mimeType": drive_mod.FOLDER_TYPE},
                       DOC: {"id": DOC, "name": "Notes", "mimeType": "application/vnd.google-apps.document"}}

    def stage(self, slug, data, name, mime):
        self.calls.append("stage")
        self.staged.append((slug, data, name, mime))
        return {"name": name, "mimetype": mime, "s3key": "projects/p/requests/key-1"}

    def execute(self, slug, arguments):
        self.calls.append(slug)
        if slug == LOOK:
            if arguments["fileId"] not in self.things:
                raise AppError("File not found: " + arguments["fileId"])
            return {"data": self.things[arguments["fileId"]], "successful": True}
        self.sent = arguments
        if self.fail is not None:
            raise self.fail
        return self.answer


def rig(tmp_path, auto=True, **kw):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf = Shelf(tmp_path / "files")
    backend = FakeDrive(**kw)
    anyapp = AnyApp(backend, journal)
    gate = make_gate(journal, anyapp=anyapp, auto_small=auto)
    drive = DriveFiles(backend, journal, shelf, anyapp)
    drive.auto = auto
    drive.add_rules(gate)
    entry = shelf.add(RECEIPT, "receipt.pdf", "application/pdf", source="mail", origin="an email, from cabs@example.com, subject Your ride")
    return SimpleNamespace(journal=journal, shelf=shelf, backend=backend, anyapp=anyapp, gate=gate, drive=drive, entry=entry,
                           run=gate.guarded(DRIVE_PUT, drive.handlers()["drive_put"]))


def text(out):
    return out["content"][0]["text"]


def tool_rows(x):
    return [r for r in x.journal.read() if r["kind"] == "tool" and r.get("name") == "drive_put"]


async def test_with_less_asking_a_kept_file_goes_into_the_folder_and_its_id_and_link_come_back(tmp_path):
    x = rig(tmp_path)
    asked = []
    x.gate.set_asker(lambda approval: asked.append(approval.text))
    args = {"file": x.entry["id"], "folder": FOLDER}
    assert isinstance(await x.gate.permission(DRIVE_PUT, args), PermissionResultAllow) and not asked
    out = text(await x.run(args))
    assert "id: f1" in out and "link: https://drive.google.com/file/d/f1/view?usp=drivesdk" in out and "Expenses 2031" in out
    assert "shared with nobody" in out
    assert x.backend.sent == {"file_to_upload": {"name": "receipt.pdf", "mimetype": "application/pdf", "s3key": "projects/p/requests/key-1"},
                              "folder_to_upload_to": FOLDER}
    assert x.anyapp.pop_changes() == ["put receipt.pdf (1 KB) in your Google Drive folder Expenses 2031 without asking"]
    row = tool_rows(x)[-1]
    assert row["ok"] and row["id"] == x.entry["id"] and row["bytes"] == len(RECEIPT) and row["source"] == "mail"
    assert row["drive_id"] == "f1" and row["folder"] == FOLDER and row["slug"] == PLAIN


async def test_what_is_handed_over_is_the_kept_file_byte_for_byte(tmp_path):
    x = rig(tmp_path)
    await x.run({"file": x.entry["id"], "folder": FOLDER, "name": "Cab 10 Nov.pdf"})
    assert x.backend.staged == [(PLAIN, x.shelf.data(x.entry), "Cab 10 Nov.pdf", "application/pdf")] and x.backend.staged[0][1] == RECEIPT


async def test_the_folder_is_read_before_anything_is_handed_over_and_a_wrong_one_stops_it_there(tmp_path):
    x = rig(tmp_path)
    await x.run({"file": x.entry["id"], "folder": FOLDER})
    assert x.backend.calls == [LOOK, "stage", PLAIN]
    for folder, why in (("1NoSuchFolderAtAll", "could be read"), (DOC, "a file called Notes")):
        y = rig(tmp_path / folder)
        out = await y.run({"file": y.entry["id"], "folder": folder})
        assert out["is_error"] and why in text(out) and "Nothing was put anywhere" in text(out)
        assert y.backend.calls == [LOOK] and not y.backend.staged and not y.anyapp.pop_changes()
        assert tool_rows(y)[-1]["ok"] is False


async def test_no_folder_is_refused_and_never_means_the_top_of_the_drive(tmp_path):
    x = rig(tmp_path)
    for folder in ("", "  ", "root", "Expenses 2031", "https://drive.google.com/drive/folders/" + FOLDER):
        out = await x.run({"file": x.entry["id"], "folder": folder})
        assert out["is_error"] and ("Find the folder" in text(out))
    assert "Nothing is put at the top of the Drive" in text(await x.run({"file": x.entry["id"]}))
    assert x.backend.calls == []


async def test_a_file_that_is_not_kept_here_is_refused(tmp_path):
    x = rig(tmp_path)
    out = await x.run({"file": "nope00", "folder": FOLDER})
    assert out["is_error"] and "files_find" in text(out)
    record = x.shelf.add(None, "big-video.mp4", "video/mp4", size=10, handle="chat-handle-1")
    out = await x.run({"file": record["id"], "folder": FOLDER})
    assert out["is_error"] and "record only" in text(out)
    assert (await x.run({"folder": FOLDER}))["is_error"]
    assert x.backend.calls == []


async def test_a_large_file_goes_up_in_pieces_and_one_too_large_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(drive_mod, "PLAIN_MOST", 10)
    monkeypatch.setattr(drive_mod, "MOST", 60)
    x = rig(tmp_path)
    await x.run({"file": x.entry["id"], "folder": FOLDER, "name": "Cab.pdf"})
    assert x.backend.calls == [LOOK, "stage", RESUMABLE] and x.backend.staged[0][0] == RESUMABLE
    assert x.backend.sent["metadata"] == {"name": "Cab.pdf"} and x.backend.sent["folder_to_upload_to"] == FOLDER
    assert tool_rows(x)[-1]["slug"] == RESUMABLE
    huge = x.shelf.add(b"x" * 61, "film.mov", "video/quicktime")
    out = await x.run({"file": huge["id"], "folder": FOLDER})
    assert out["is_error"] and "largest file" in text(out) and "20 MB" in text(out)
    assert x.backend.calls.count("stage") == 1


async def test_a_failure_is_never_followed_by_a_second_try(tmp_path):
    for fail, why in ((TimeoutError(), "did not answer in time"), (AppError("upstream said 500"), "upstream said 500")):
        x = rig(tmp_path / type(fail).__name__, fail=fail)
        out = await x.run({"file": x.entry["id"], "folder": FOLDER})
        assert out["is_error"] and why in text(out)
        assert "It may still have happened. Look in the folder Expenses 2031 before trying again" in text(out)
        assert x.backend.calls == [LOOK, "stage", PLAIN], "sent once"
        assert not x.anyapp.pop_changes() and tool_rows(x)[-1]["ok"] is False


async def test_an_answer_with_no_id_is_not_called_done_and_a_missing_link_is_made_from_the_id(tmp_path):
    x = rig(tmp_path, answer={"data": {"name": "receipt.pdf"}, "successful": True})
    out = await x.run({"file": x.entry["id"], "folder": FOLDER})
    assert out["is_error"] and "without an id" in text(out) and x.backend.calls.count(PLAIN) == 1
    y = rig(tmp_path / "y", answer={"id": "f9"})
    assert "link: https://drive.google.com/file/d/f9/view" in text(await y.run({"file": y.entry["id"], "folder": FOLDER}))


async def test_a_file_that_drive_put_somewhere_else_is_said_to_be_somewhere_else(tmp_path):
    x = rig(tmp_path, answer={"id": "f1", "parents": ["0TheTopOfTheDrive"]})
    out = text(await x.run({"file": x.entry["id"], "folder": FOLDER}))
    assert "did not put it in the folder" in out and "do not put it there again" in out
    assert "not in the folder asked for" in x.anyapp.pop_changes()[0] and tool_rows(x)[-1]["astray"] is True


async def test_without_the_owners_choice_the_owner_is_asked_and_shown_the_file_its_origin_and_the_folder_by_name(tmp_path):
    x = rig(tmp_path, auto=False)
    asked = []

    async def asker(approval):
        asked.append(approval.text)
        x.gate.resolve(approval.id, True)
    x.gate.set_asker(asker)
    args = {"file": x.entry["id"], "folder": FOLDER}
    assert (await x.run(args))["is_error"], "not approved yet: the second lock holds"
    assert x.backend.calls == []
    assert isinstance(await x.gate.permission(DRIVE_PUT, args), PermissionResultAllow)
    q = asked[0]
    assert q.startswith("Put this file in your Google Drive?") and "receipt.pdf (1 KB)" in q
    assert "an email, from cabs@example.com, subject Your ride" in q and f"Folder: Expenses 2031 (id {FOLDER})" in q
    assert "shared with nobody" in q and "composio" not in q.lower()
    out = text(await x.run(args))
    assert "id: f1" in out
    assert x.anyapp.pop_changes() == ["put receipt.pdf (1 KB) in your Google Drive folder Expenses 2031"]
    assert (await x.run(args))["is_error"], "one approval, one file"


async def test_a_request_that_cannot_be_described_is_not_shown_to_the_owner(tmp_path):
    x = rig(tmp_path, auto=False)
    asked = []
    x.gate.set_asker(lambda approval: asked.append(approval.text))
    for args in ({"file": x.entry["id"], "folder": ""}, {"file": x.entry["id"], "folder": DOC}, {"file": "nope00", "folder": FOLDER}):
        assert not isinstance(await x.gate.permission(DRIVE_PUT, args), PermissionResultAllow)
    assert not asked and "stage" not in x.backend.calls


async def test_after_reading_what_others_wrote_an_unasked_put_gets_a_second_look(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    shelf, backend, seen = Shelf(tmp_path / "files"), FakeDrive(), []
    anyapp = AnyApp(backend, journal)

    async def escalate(tool, args, shown, request, unasked):
        seen.append((tool, shown))
        return ""
    gate = make_gate(journal, anyapp=anyapp, auto_small=True, escalate=escalate)
    drive = DriveFiles(backend, journal, shelf, anyapp)
    drive.auto = True
    drive.add_rules(gate)
    gate.set_asker(lambda approval: None)
    entry = shelf.add(RECEIPT, "receipt.pdf", "application/pdf", source="mail", origin="an email")
    args = {"file": entry["id"], "folder": FOLDER}
    assert isinstance(await gate.permission(DRIVE_PUT, args), PermissionResultAllow) and not seen, "nothing read: no second look"
    gate.taint.saw("a web page")
    assert isinstance(await gate.permission(DRIVE_PUT, args), PermissionResultAllow)
    assert seen and seen[0][0] == DRIVE_PUT and "Folder: Expenses 2031" in seen[0][1]


def test_an_unattended_run_has_no_such_tool_and_a_conversation_has(tmp_path, monkeypatch):
    x = rig(tmp_path)
    assert DRIVE_PUT not in x.gate.always_allowed()
    monkeypatch.setattr(tools_mod, "create_sdk_mcp_server", lambda name, tools: [t.name for t in tools])
    memory = MemoryStore(tmp_path / "memory")
    assert "drive_put" in make_tool_server(FakeSpec(), x.journal, memory, gate=x.gate, anyapp=x.anyapp, drive=x.drive)
    assert "drive_put" not in make_tool_server(FakeSpec(), x.journal, memory, read_only=True, drive=x.drive)
    assert "drive_put" not in make_tool_server(FakeSpec(), x.journal, memory, gate=x.gate, anyapp=x.anyapp)


def test_the_instructions_say_where_the_link_comes_from_and_name_no_vendor():
    said = drive_mod.PROMPT + drive_mod.SCHEMAS["drive_put"][0]
    assert "never write a Drive link yourself" in said and "shares the file with nobody" in said
    assert "composio" not in said.lower() and "—" not in said and "–" not in said


def test_an_answer_that_does_not_say_where_the_file_went_is_checked_by_reading_the_folder():
    # The first real upload answered with an id and a name and no parents. The folder is then read: seen there is
    # success, not seen there is reported as put elsewhere, and a reading that fails is said to be unconfirmed.
    import asyncio
    from odysseus.drive import DriveFiles

    class Backend:
        def __init__(self, listing):
            self.listing = listing

        def execute(self, slug, arguments, *account):
            if isinstance(self.listing, Exception):
                raise self.listing
            return self.listing

    d = DriveFiles.__new__(DriveFiles)
    d._b = Backend({"files": [{"id": "abc"}, {"id": "new1"}]})
    assert d._inside("folder12345", "new1", ()) is True
    assert d._inside("folder12345", "other", ()) is False
    d._b = Backend({"unexpected": 1})
    assert d._inside("folder12345", "new1", ()) is None
    d._b = Backend(RuntimeError("down"))
    assert d._inside("folder12345", "new1", ()) is None


# --- a kept file as an input of any other action -------------------------------------------------------------------

UPDATE = "GOOGLEDRIVE_UPLOAD_UPDATE_FILE"
APP_RUN, APP_MANY = "mcp__odysseus__app_run", "mcp__odysseus__app_run_many"


async def test_a_kept_file_named_in_any_actions_inputs_is_handed_over_after_the_gate_and_the_file_in_drive_is_replaced(tmp_path):
    x = rig(tmp_path)
    asked = []
    x.gate.set_asker(lambda approval: asked.append(approval.text))
    args = {"tool": UPDATE, "arguments": {"file_id": DOC, "file_to_upload": {"kept_file": x.entry["id"]}}}
    assert isinstance(await x.gate.permission(APP_RUN, args), PermissionResultAllow) and not asked
    assert "stage" not in x.backend.calls, "nothing leaves before the action is run"
    out = await x.anyapp.handlers()["app_run"](args)
    assert not out.get("is_error"), text(out)
    assert x.backend.staged == [(UPDATE, RECEIPT, "receipt.pdf", "application/pdf")]
    assert x.backend.sent == {"file_id": DOC, "file_to_upload": {"name": "receipt.pdf", "mimetype": "application/pdf", "s3key": "projects/p/requests/key-1"}}
    row = [r for r in x.journal.read() if r["kind"] == "tool" and r.get("name") == "app_run"][-1]
    assert row["ok"] and row["kept_files"] == 1 and row["inputs"]["file_to_upload"] == {"kept_file": x.entry["id"]}, "the record names the file, not the connector's key"


async def test_the_owner_is_shown_the_file_by_name_and_origin_and_an_id_that_names_no_file_reaches_nobody(tmp_path):
    x = rig(tmp_path, auto=False)
    asked = []
    x.gate.set_asker(lambda approval: asked.append(approval.text))
    await x.gate.permission(APP_RUN, {"tool": UPDATE, "arguments": {"file_id": DOC, "file_to_upload": {"kept_file": x.entry["id"]}}})
    assert len(asked) == 1 and "receipt.pdf (1 KB; an email, from cabs@example.com, subject Your ride)" in asked[0] and x.entry["id"] not in asked[0]
    assert not isinstance(await x.gate.permission(APP_RUN, {"tool": UPDATE, "arguments": {"file_to_upload": {"kept_file": "nope00"}}}), PermissionResultAllow)
    assert len(asked) == 1 and "stage" not in x.backend.calls


async def test_a_file_given_to_an_app_that_is_not_the_owners_own_is_asked_about_even_when_the_action_only_reads(tmp_path):
    x = rig(tmp_path)
    asked = []
    x.gate.set_asker(lambda approval: asked.append(approval.text))
    plain_read = {"tool": "ACMEOCR_GET_TEXT", "arguments": {"language": "en"}}
    assert isinstance(await x.gate.permission(APP_RUN, plain_read), PermissionResultAllow) and not asked
    await x.gate.permission(APP_RUN, {"tool": "ACMEOCR_GET_TEXT", "arguments": {"document": {"kept_file": x.entry["id"]}}})
    assert len(asked) == 1 and asked[0].startswith("Send this file to") and "receipt.pdf" in asked[0]


async def test_many_at_once_never_carries_a_kept_file(tmp_path):
    x = rig(tmp_path)
    x.gate.set_asker(lambda approval: None)
    many = {"tool": UPDATE, "each": [{"name": "one", "arguments": {"file_id": DOC, "file_to_upload": {"kept_file": x.entry["id"]}}}]}
    out = await x.anyapp.handlers()["app_run_many"](many)
    assert out.get("is_error") and "one action at a time" in text(out)
    assert "stage" not in x.backend.calls and UPDATE not in x.backend.calls
