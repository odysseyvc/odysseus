"""One real trial of putting a kept file into the owner's Google Drive (odysseus/drive.py). No model runs.

It makes a small text file on a shelf of its own under var/live, finds the Drive folder named exactly
"Odysseus test (safe to delete)", puts the file there by the same code the drive_put tool runs, and reads the folder
back. If that folder does not exist, or more than one has the name, it stops: it makes no folder, writes nowhere else
and shares nothing.

It prints only: the action used, ok or the error, whether an id and a link came back, the names of the top-level fields
of Drive's answer, whether the file is seen in the folder afterwards, and the seconds taken. No ids, links or contents.

    .venv/Scripts/python scripts/live_drive.py [account name, only if the owner has more than one Drive account]
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import warnings
from pathlib import Path

warnings.simplefilter("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from odysseus import drive as drive_mod  # noqa: E402
from odysseus.anyapp import AnyApp  # noqa: E402
from odysseus.apps import ComposioBackend, _unwrap  # noqa: E402
from odysseus.config import load  # noqa: E402
from odysseus.files import Shelf  # noqa: E402
from odysseus.journal import Journal  # noqa: E402

FOLDER_NAME = "Odysseus test (safe to delete)"
FIND = "GOOGLEDRIVE_FIND_FILE"


def quiet(text: str) -> str:
    """An error with anything that could be an id or an address taken out."""
    return re.sub(r"[A-Za-z0-9_-]{16,}", "<id>", re.sub(r"https?://\S+", "<link>", str(text)))[:300]


def files_in(answer) -> list[dict]:
    answer = _unwrap(answer)
    found = answer.get("files") if isinstance(answer, dict) else None
    if found is None and isinstance(answer, dict):
        found = next((v.get("files") for v in answer.values() if isinstance(v, dict) and isinstance(v.get("files"), list)), None)
    return [f for f in (found or []) if isinstance(f, dict)]


async def main() -> None:
    settings = load()
    account = " ".join(sys.argv[1:]).strip()
    data_dir = Path(f"var/live/drive-{int(time.time())}")
    journal = Journal(data_dir / "journal.jsonl")
    connector = ComposioBackend(settings.composio_api_key, f"odysseus-{settings.owner_id}")
    anyapp = AnyApp(connector, journal)
    shelf = Shelf(data_dir / "files")
    out: dict = {"action": None, "ok": False}

    answers: list = []       # what Drive answered to the upload, kept to name its fields and never printed
    real = connector.execute

    def recording(slug, arguments, *which):
        got = real(slug, arguments, *which)
        if slug in (drive_mod.PLAIN, drive_mod.RESUMABLE):
            out["action"] = slug
            answers.append(got)
        return got
    connector.execute = recording

    try:
        which = await anyapp._which_account(drive_mod.PLAIN, account, "change")
        query = f"name = '{FOLDER_NAME}' and mimeType = '{drive_mod.FOLDER_TYPE}' and trashed = false"
        folders = [f for f in files_in(await asyncio.to_thread(real, FIND, {"q": query}, *which)) if f.get("name") == FOLDER_NAME and f.get("id")]
        if len(folders) != 1:
            out["error"] = f"{len(folders)} folders are named exactly '{FOLDER_NAME}'. Make one, or leave only one, and run this again. Nothing was put anywhere."
            return
        folder = str(folders[0]["id"])
        name = f"odysseus-live-{int(time.time())}.txt"
        entry = shelf.add(f"A trial file made by scripts/live_drive.py at {time.strftime('%Y-%m-%d %H:%M:%S')}. Safe to delete.\n".encode(),
                          name, "text/plain", source="code", origin="made by scripts/live_drive.py")
        files = drive_mod.DriveFiles(connector, journal, shelf, anyapp)
        files.auto = True
        started = time.monotonic()
        result = await files.handlers()["drive_put"]({"file": entry["id"], "folder": folder, **({"account": account} if account else {})})
        out["seconds"] = round(time.monotonic() - started, 1)
        said = result["content"][0]["text"]
        out["ok"] = not result.get("is_error")
        if not out["ok"]:
            out["error"] = quiet(said)
        out["id_came_back"] = bool(re.search(r"^id: \S+", said, re.M))
        row = next((r for r in reversed(journal.read()) if r["kind"] == "tool" and r.get("name") == "drive_put"), {})
        out["put_outside_the_folder"] = bool(row.get("astray"))
        if answers:
            answer = _unwrap(answers[-1])
            out["answer_fields"] = sorted(answer) if isinstance(answer, dict) else type(answer).__name__
            out["link_came_back"] = bool(drive_mod._field(answer, "webViewLink", "web_view_link"))
            out["parents_came_back"] = bool(drive_mod._field(answer, "parents"))
        seen = files_in(await asyncio.to_thread(real, FIND, {"folder_id": folder, "q": f"name = '{name}' and trashed = false"}, *which))
        out["seen_in_the_folder_afterwards"] = sum(1 for f in seen if f.get("name") == name)
    except Exception as e:
        out["error"] = quiet(f"{type(e).__name__}: {e}")
    finally:
        print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
