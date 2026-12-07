"""Putting a file the assistant holds into a folder of the owner's Google Drive.

The assistant can make files (sandbox.py), is sent files and reads them out of mail (files.py keeps all three), and can
read and edit Drive through the connector's catalogue (anyapp.py). What the catalogue cannot do by itself is take a file
from here: its upload actions want the file handed to the connector first, and the model has no way to do that. So a
row in an expenses sheet could not link to its receipt, and a deck made for the owner could only be sent in the chat.

  what goes in     one kept file, named by its id, and one folder, named by its id. Never the top of the Drive: a file
                   put there by default is a file the owner cannot find, and the action behind this falls back to the top
                   without a word when the folder is wrong. So the folder is read first, and the answer is checked after.
  what comes back  the file's id and its link, from Drive's own answer. The model is told to use those and no others.
  who is reached   nobody. The file is added to the owner's own Drive and shared with no one. There is no input here that
                   shares, and sharing stays where it was: an action of its own that the owner is asked about every time.
                   That matters most for a file that came from outside, in mail or from a link: keeping it is not
                   passing it on.
  the gate         an addition to the owner's own files, which reaches nobody and can be removed again. Under the owner's
                   choice to be asked less it runs and is listed in the reply; otherwise the owner is asked, and shown the
                   file, where it came from and the folder by the name Drive gives it.
  once             the action is sent once and never again by code. If it fails or does not answer, the file may be there
                   all the same, and a second try would put it there twice.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import mimetypes
import re
from typing import Any

from .apps import CALL_TIMEOUT_S, AppError, _unwrap
from .gate import ALLOW, ASK, Gate
from .journal import Journal

DRIVE_PUT = "mcp__odysseus__drive_put"
PLAIN, RESUMABLE, LOOK = "GOOGLEDRIVE_UPLOAD_FILE", "GOOGLEDRIVE_RESUMABLE_UPLOAD", "GOOGLEDRIVE_GET_FILE_METADATA"
LIST = "GOOGLEDRIVE_FIND_FILE"
PLAIN_MOST = 5 * 1024 * 1024        # the plain action takes no more than this; a larger file goes up in pieces
MOST = 20 * 1024 * 1024             # the largest file put there at all, the same as the largest that goes to the rented computer
FOLDER_TYPE = "application/vnd.google-apps.folder"
STAGE_S, BIG_S = 120, 180           # how long handing the file over, and the action on a large file, may take
ASK_LOOK_S = 20                     # how long the question to the owner waits for Drive to name the folder
SOURCES = {"chat": "you sent it to me", "code": "I made it with code", "mail": "an attachment I read in your mail",
           "docsend": "a document I read from a link you sent", "a long job": "the results of a long job"}

PROMPT = """Putting a file in the owner's Google Drive. drive_put takes a kept file by its id and puts it in a Drive folder, and gives back the file's id and its link. Use it when a file should live in the owner's Drive: the receipt or invoice that proves a row in an expenses sheet, a PDF, spreadsheet or deck you made that the owner wants kept, a file the owner sent you. A file you made with code and an attachment you read in mail are both kept files: files_find gives the id. The folder is named by its id, never by its name: find it first (app_find, then app_run), or make it if the owner asked for a new one. There is no default folder. When a link to the file is wanted, in a sheet's cell or in your reply, use the link in drive_put's result exactly as given; never write a Drive link yourself. drive_put shares the file with nobody. Sharing is a separate action that the owner is always asked about. drive_put always makes a new file. To change a file that is already in Drive and is not a Google sheet, document or deck (an Excel workbook, a PDF, a picture), make the new version with code and replace the file's content with it, so that it stays the same file with the same link: find the app's action for updating a file's content with app_find, and run it with app_run, giving {"kept_file": "<the kept file's id>"} where the action wants the file. The same works for any action in any app that takes a file as an input. Never put a second copy beside the first when the owner asked for the same file to be changed."""


def _human(size: int) -> str:
    return f"{size / 1048576:.1f} MB" if size >= 1048576 else f"{max(1, size // 1024)} KB"


def _field(data: Any, *keys: str) -> Any:
    """A field of what the connector answered, looked for at the top and one level in: the wrapping differs between actions."""
    if not isinstance(data, dict):
        return None
    for k in keys:
        if data.get(k) not in (None, "", [], {}):
            return data[k]
    for inner in data.values():
        if isinstance(inner, dict):
            for k in keys:
                if inner.get(k) not in (None, "", [], {}):
                    return inner[k]
    return None


class DriveFiles:
    def __init__(self, backend: Any, journal: Journal, shelf: Any, anyapp: Any):
        self._b, self._journal, self._shelf, self._anyapp = backend, journal, shelf, anyapp
        self.auto = False       # the owner's choice to be asked less: set where the program is assembled
        if anyapp is not None:
            anyapp.kept = self  # an action of any app that takes a file as an input is handed a kept one from here

    # --- a kept file as an input of any other action (anyapp.py) -----------------------------

    def _entry(self, file_id: str) -> dict[str, Any]:
        entry = self._shelf.get(file_id) if self._shelf is not None and file_id else None
        if entry is None:
            raise AppError(f"No kept file has the id {file_id[:40] or '(none given)'}. Use files_find to get the id.")
        if not entry.get("kept"):
            raise AppError(f"{entry.get('name', 'That file')} is kept as a record only: there is no copy of it here to hand over.")
        if int(entry.get("size") or 0) > MOST:
            raise AppError(f"{entry.get('name', 'That file')} is {_human(int(entry['size']))}, and the largest file that can be handed to an app is 20 MB.")
        return entry

    def label(self, file_id: str) -> str:
        """The file as the owner is shown it in a question: its name, its size and where it came from."""
        entry = self._entry(file_id)
        where = " ".join(str(entry.get("origin") or "").split())[:200] or SOURCES.get(str(entry.get("source") or "chat"), str(entry.get("source")))
        return f"the file {entry.get('name', 'file')} ({_human(int(entry.get('size') or 0))}; {where})"

    def staged(self, slug: str, file_id: str) -> dict[str, str]:
        """Hand the kept file to the connector for one action, and return what the action is given in its place."""
        entry = self._entry(file_id)
        data = self._shelf.data(entry)
        if data is None:
            raise AppError(f"{entry.get('name', 'That file')} is kept as a record only: there is no copy of it here to hand over.")
        name = " ".join(re.sub(r"[\\/\x00-\x1f]", " ", str(entry.get("name") or "file")).split())[:120] or "file"
        mime = str(entry.get("mime") or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._journal.write("tool", name="kept_file", ok=True, id=entry["id"], bytes=len(data), source=str(entry.get("source") or ""), slug=slug)
        return self._b.stage(slug, data, name, mime)

    # --- what is being asked for -------------------------------------------------------------

    def _wanted(self, args: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """The kept file, the folder's id and the name the file is to have. Refuses in words the model can act on."""
        file_id = " ".join(str(args.get("file") or "").split())
        if not file_id:
            raise AppError("drive_put needs `file`: the id of a kept file. Use files_find to get the id.")
        entry = self._shelf.get(file_id) if self._shelf is not None else None
        if entry is None:
            raise AppError(f"No kept file has the id {file_id[:40]}. Use files_find to get the id.")
        if not entry.get("kept"):
            raise AppError(f"{entry.get('name', 'That file')} is kept as a record only: there is no copy of it here to put in Drive.")
        if int(entry.get("size") or 0) > MOST:
            raise AppError(f"{entry.get('name', 'That file')} is {_human(int(entry['size']))}, and the largest file that can be put in Drive this way is 20 MB.")
        folder = str(args.get("folder") or "").strip()
        if not folder:
            raise AppError("drive_put needs `folder`: the id of the Drive folder the file goes in. Nothing is put at the top of the Drive "
                           "by default. Find the folder first with app_find and app_run, or make it if the owner asked for a new one, and "
                           "pass its id.")
        if folder.lower() == "root" or not re.fullmatch(r"[A-Za-z0-9_-]{8,200}", folder):
            raise AppError("`folder` must be a Drive folder's id, not its name or its address. Find the folder with app_find and app_run and pass its id.")
        name = " ".join(re.sub(r"[\\/\x00-\x1f]", " ", str(args.get("name") or entry.get("name") or "file")).split())[:120] or "file"
        return entry, folder, name

    def _look(self, folder: str, account: str) -> tuple[str, tuple]:
        """The folder's name as Drive gives it, and which of the owner's accounts it is in. Not async: the question to the
        owner needs it too, and that is written by code that cannot wait."""
        which = asyncio.run(self._anyapp._which_account(PLAIN, account, "change")) if self._anyapp is not None else ()
        try:
            got = _unwrap(self._b.execute(LOOK, {"fileId": folder, "fields": "id,name,mimeType,trashed"}, *which))
        except AppError as e:
            raise AppError(f"No folder with the id {folder} could be read in Google Drive ({str(e)[:160]}). Nothing was put anywhere. "
                           "Find the folder with app_find and app_run, or make it, and pass its id.") from None
        kind, name = str(_field(got, "mimeType", "mime_type") or ""), " ".join(str(_field(got, "name", "title") or "").split())[:120]
        if kind != FOLDER_TYPE:
            raise AppError(f"The id {folder} is {'a file called ' + name if name and kind else 'not something Drive names as a folder'}, "
                           "not a folder. Nothing was put anywhere. Pass the id of the folder the file goes in.")
        if _field(got, "trashed") is True:
            raise AppError(f"The folder {name or folder} is in the bin. Nothing was put anywhere. Ask the owner which folder to use.")
        return name or "(a folder with no name)", which

    def _inside(self, folder: str, drive_id: str, which: tuple) -> bool | None:
        """Is the file in the folder, by reading the folder? None when the reading could not say.

        The first real upload answered with the file's id and name and nothing about where it was put, and this is the
        action that falls back to the top of the Drive without a word. So the folder is read once afterwards. It is a
        read, and a failure here changes nothing: the file is where it is, and the owner is told it was not confirmed.
        """
        try:
            got = _unwrap(self._b.execute(LIST, {"folder_id": folder, "pageSize": 200, "fields": "files(id)"}, *which))
        except Exception:
            return None
        files = _field(got, "files")
        if not isinstance(files, list):
            return None
        return any(isinstance(f, dict) and str(f.get("id")) == drive_id for f in files) or (None if len(files) >= 200 else False)

    # --- the gate ----------------------------------------------------------------------------

    def decide(self, args: dict[str, Any]) -> str:
        return ALLOW if self.auto else ASK

    def describe(self, args: dict[str, Any]) -> str:
        entry, folder, name = self._wanted(args)
        # The folder is shown by the name Drive gives it, not by anything the model said about it: an id alone tells the
        # owner nothing, and a name from the model could be the wrong folder's.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            folder_name, _ = pool.submit(self._look, folder, str(args.get("account") or "")).result(timeout=ASK_LOOK_S)
        except concurrent.futures.TimeoutError:
            raise AppError("Google Drive did not name the folder in time, so the owner could not be asked. Try once more.") from None
        finally:
            pool.shutdown(wait=False)
        where = " ".join(str(entry.get("origin") or "").split())[:200] or SOURCES.get(str(entry.get("source") or "chat"), str(entry.get("source")))
        kept_as = f"\nSaved there as: {name}" if name != entry.get("name") else ""
        account = f"\nAccount: {' '.join(str(args.get('account')).split())[:60]}" if args.get("account") else ""
        return (f"Put this file in your Google Drive?\n\nFile: {entry.get('name', 'file')} ({_human(int(entry.get('size') or 0))})\n"
                f"Where it came from: {where}{kept_as}\nFolder: {folder_name} (id {folder}){account}\n\n"
                "It is added to that folder and shared with nobody.")

    def add_rules(self, gate: Gate) -> None:
        gate.rule(DRIVE_PUT, self.decide, self.describe)

    # --- the tool ----------------------------------------------------------------------------

    def handlers(self) -> dict[str, Any]:
        async def drive_put(a: dict[str, Any]) -> str:
            entry, folder, name = self._wanted(a)
            data = self._shelf.data(entry)
            if data is None:
                raise AppError(f"{entry.get('name', 'That file')} is kept as a record only: there is no copy of it here to put in Drive.")
            if len(data) > MOST:
                raise AppError(f"{entry.get('name', 'That file')} is {_human(len(data))}, and the largest file that can be put in Drive this way is 20 MB.")
            mime = str(entry.get("mime") or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
            slug = PLAIN if len(data) <= PLAIN_MOST else RESUMABLE
            # The folder before anything else. Given a folder it cannot use, the action puts the file at the top of the
            # Drive and reports success, so a wrong id has to be caught here, while nothing has left this machine.
            folder_name, which = await asyncio.wait_for(asyncio.to_thread(self._look, folder, str(a.get("account") or "")), CALL_TIMEOUT_S)
            try:
                staged = await asyncio.wait_for(asyncio.to_thread(self._b.stage, slug, data, name, mime), STAGE_S)
            except asyncio.TimeoutError:
                raise AppError("The file could not be handed to the connector in time. Nothing was put in Drive.") from None
            except AppError as e:
                raise AppError(f"{e} Nothing was put in Drive.") from None
            inputs: dict[str, Any] = {"file_to_upload": staged, "folder_to_upload_to": folder}
            if slug == RESUMABLE:
                inputs["metadata"] = {"name": name}
            try:
                got = await asyncio.wait_for(asyncio.to_thread(self._b.execute, slug, inputs, *which), CALL_TIMEOUT_S if slug == PLAIN else BIG_S)
            except (AppError, asyncio.TimeoutError, OSError) as e:
                # A change is never repeated by code: Drive may have taken the file and the answer been lost.
                why = "did not answer in time" if isinstance(e, asyncio.TimeoutError) else str(e)[:300]
                raise AppError(f"Putting {name} in Google Drive failed: {why}. It may still have happened. Look in the folder {folder_name} "
                               "before trying again, so that the file is not put there twice, and tell the owner what you found.") from None
            got = _unwrap(got)
            drive_id = str(_field(got, "id", "file_id", "fileId") or "").strip()
            if not drive_id:
                raise AppError(f"Google Drive answered without an id for {name}. It may be in the folder {folder_name} all the same: look "
                               "there before trying again, so that the file is not put there twice, and tell the owner what you found.")
            link = str(_field(got, "webViewLink", "web_view_link") or "").strip()
            if not link.startswith("https://"):
                link = f"https://drive.google.com/file/d/{drive_id}/view"      # the address Drive gives every file, from the id it returned
            parents = _field(got, "parents")
            astray = isinstance(parents, list) and bool(parents) and folder not in [str(p) for p in parents]
            unsure = ""
            if not isinstance(parents, list) or not parents:
                seen = await asyncio.wait_for(asyncio.to_thread(self._inside, folder, drive_id, which), CALL_TIMEOUT_S)
                astray = seen is False
                unsure = "" if seen is not None else " I could not read the folder afterwards to confirm it is there."
            self._journal.write("tool", name="drive_put", ok=True, id=entry["id"], bytes=len(data), source=str(entry.get("source") or ""),
                                drive_id=drive_id, folder=folder, slug=slug, **({"astray": True} if astray else {}))
            if self._anyapp is not None:
                self._anyapp._changes.append(f"put {name} ({_human(len(data))}) in your Google Drive"
                                             + (", but not in the folder asked for" if astray else f" folder {folder_name}")
                                             + (" without asking" if self.auto else ""))
            if astray:
                return (f"{name} is in the owner's Google Drive, but Drive did not put it in the folder {folder_name}. Tell the owner so, and "
                        f"do not put it there again.\nid: {drive_id}\nlink: {link}\nIt is shared with nobody.")
            return (f"Done. {name} is in the Google Drive folder {folder_name}.{unsure}\nid: {drive_id}\nlink: {link}\n"
                    "Use this link exactly as it is wherever a link to the file is wanted. The file is shared with nobody: the owner can "
                    "open it, and anyone else would have to be given it, which is a separate action the owner is asked about.")

        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            try:
                return {"content": [{"type": "text", "text": await drive_put(args)}]}
            except AppError as e:
                self._journal.write("tool", name="drive_put", ok=False, error=str(e)[:200])
                return {"content": [{"type": "text", "text": f"Not done: {e}"}], "is_error": True}
            except (Exception, asyncio.TimeoutError) as e:
                self._journal.write("tool", name="drive_put", ok=False, error=f"{type(e).__name__}: {str(e)[:200]}")
                return {"content": [{"type": "text", "text": f"Not done: {type(e).__name__}: {str(e)[:300]}"}], "is_error": True}
        return {"drive_put": handler}


SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "drive_put": ("Put one kept file into a folder of the owner's Google Drive, and get back its id and its link. The file is one "
                  "files_find lists: sent by the owner, made by your code, or read from their mail. It is shared with nobody. Files up to "
                  "20 MB.",
                  {"type": "object",
                   "properties": {"file": {"type": "string", "description": "The kept file's id, from files_find or from the run that made it."},
                                  "folder": {"type": "string", "description": "The id of the Drive folder it goes in. Required: find or make the folder first."},
                                  "name": {"type": "string", "description": "The name it has in Drive, with its ending. Leave out to keep the file's own name."},
                                  "account": {"type": "string", "description": "Only when the owner has more than one Google Drive account: which one, by its name."}},
                   "required": ["file", "folder"]}),
}
