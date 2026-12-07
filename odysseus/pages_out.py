"""A page the owner can open at a link and hand to someone else, and that changes in place when they ask for a change.

The assistant can make an HTML file on its rented computer (sandbox.py) and send it in the chat. A file in a chat is
not a link: it cannot be passed on in a message, and "rank by fit now" makes a second file, not a new version of the
first. So a kept file (files.py) can be published here, at this program's own address (door.py), under a long random
name, and replaced later under the same name. (pages.py is something else: reading the pages of a document.)

  what goes in     one kept file, named by its id, that is one HTML file of at most 2 MB. A copy is stored, so the page
                   does not change when the kept file is removed, and does not change by itself at all.
  what comes back  the link, made here from the public address and a name drawn from `secrets`. The model is told to
                   give the owner that link and no other.
  who is reached   anyone who has the link. It is listed nowhere and search engines are told to stay away, but a link
                   that has been passed on cannot be called back, only taken down.
  the gate         publishing and replacing ask the owner every time, whatever they chose about being asked less: it is
                   the one thing here that makes something readable by people the owner has not named. The question is
                   written by code from the file itself. Taking a page down only withdraws, and runs unasked.

Why the page is served the way it is. Its HTML was written by a model that may have read text other people wrote (a
web page, an email), and it is served from the same address as the sign-in callback. So every page goes out with a
content policy that makes it inert towards everything else. `sandbox` without allow-same-origin gives the page an
origin of its own, so it shares nothing with this address: no cookies, no storage, no reading of any other path. It
cannot fetch, post a form, or load a script, style, font or image from anywhere; only what is written inside the file
runs or shows. So the worst a planted instruction can do is put misleading words or a link on a page the owner chose
to publish. Links in the page still work when a person clicks them (allow-popups), which is what a source link needs.

What the question cannot show: the links are counted by reading the HTML as written. Script inside the page can write
more links when it runs, and those are not counted.

Names. A page's name in its link is 192 random bits. Its first six characters are its short name: what the model
calls it by, and all of it that is ever written to the journal. The 156 bits that remain are in no log. A name that is
not published answers exactly as any path this program does not know, so names cannot be probed apart from guessing.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .apps import AppError
from .drive import SOURCES, _human
from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .storage import atomic_write_bytes, atomic_write_json

PUBLISH, UPDATE, REMOVE, LIST, VERSIONS, ROLLBACK = (
    f"mcp__odysseus__page_{n}" for n in ("publish", "update", "remove", "list", "versions", "rollback")
)
PREFIX = "/p/"
MOST = 2 * 1024 * 1024      # the largest page: a table of a few thousand rows with its script is well under this
MOST_PAGES = 50
MAX_VERSIONS = 5            # previous snapshots kept per published page for instant rollback
SHORT = 6                   # characters of a page's name that the model and the journal see
HOSTS_SHOWN = 5
_NAME = re.compile(r"[A-Za-z0-9_-]{22,64}")
_LOADS = {"script": "src", "img": "src", "iframe": "src", "video": "src", "audio": "src", "source": "src", "embed": "src",
          "object": "data", "link": "href"}
HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "no-store",
    "Content-Security-Policy": ("sandbox allow-scripts allow-popups; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                "img-src data:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"),
}
WHO = "Anyone who has the link can read it. It is not listed anywhere, and you can take it down by asking."

PROMPT = """Publishing a page at a link. When the owner asks for a page, or for a link they can open or hand to someone else (a list of companies to filter, a ranking, a comparison with its sources), make the page with the code tool and publish it with page_publish, which gives back the link. Do not use it for an ordinary answer: that goes in the chat. The page must be one self-contained HTML file, with its CSS and its script written inside it and no fonts, scripts, stylesheets or images fetched from anywhere else: the page is served so that nothing from outside loads and it can fetch nothing, so anything left outside will be missing. A picture goes in as inline SVG or as a data: address. Links to sources are ordinary links and work when a person clicks them. Anyone who has the link can read the page, so the owner is asked each time before a page is published or changed. When the owner wants a change to a page that is already published (ranked another way, one more column), make the new file and use page_update: the link stays the same, so never publish a second page for a change. page_list shows what is published and each page's short name, and page_remove takes one down. The link in your reply must be the one the tool returned, exactly as given: never write or alter one yourself."""


class _Reader(HTMLParser):
    """The links a reader could click, and the things the page would load from outside itself, as the HTML is written."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.outside = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = {k: (v or "").strip() for k, v in attrs}
        if tag in ("a", "area") and given.get("href", "").lower().startswith(("http://", "https://")):
            self.links.append(given["href"])
        elif given.get(_LOADS.get(tag, "")) and not given[_LOADS[tag]].lower().startswith("data:"):
            self.outside += 1


def _host(link: str) -> str:
    try:
        host = (urlsplit(link).hostname or "").lower()
        host = host.encode("idna").decode("ascii")      # a name in look-alike letters is shown in the form that gives it away
    except (ValueError, UnicodeError):
        return "an address that could not be read"
    return re.sub(r"[^a-z0-9.:-]", "?", host)[:60] or "an address that could not be read"


def read_html(text: str) -> tuple[int, list[str], int]:
    """How many links the page has, the distinct hosts they point to in the order they appear, and how many things it
    asks for from outside itself (which will not load)."""
    reader = _Reader()
    try:
        reader.feed(text)
        reader.close()
    except Exception:
        pass                    # whatever was read before the HTML stopped making sense still counts
    return len(reader.links), list(dict.fromkeys(_host(link) for link in reader.links)), reader.outside


def _when(stamp: Any) -> str:
    return str(stamp or "")[:16].replace("T", " ")


class Published:
    def __init__(self, folder: Path, journal: Journal, shelf: Any, public_url: str, now: Callable[[], datetime] = datetime.now):
        self._dir, self._journal, self._shelf, self._now = Path(folder), journal, shelf, now
        self._base = str(public_url or "").rstrip("/")

    @property
    def offered(self) -> bool:
        """Without a public address there is nowhere to publish, and the model is given no such tools."""
        return bool(self._base)

    # --- what is kept ------------------------------------------------------------------------

    def _read(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads((self._dir / "index.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [p for p in raw if isinstance(p, dict) and isinstance(p.get("id"), str) and _NAME.fullmatch(p["id"])] if isinstance(raw, list) else []

    def _write(self, pages: list[dict[str, Any]]) -> None:
        atomic_write_json(self._dir / "index.json", pages, indent=1)

    def _file(self, name: str) -> Path:
        return self._dir / f"{name}.html"

    def _version_file(self, name: str, version: int) -> Path:
        return self._dir / "versions" / f"{name}.v{version}.html"

    def _store(self, name: str, data: bytes) -> None:
        # Written beside and moved into place atomically, so a reader gets the old page or the new one and never half of one.
        atomic_write_bytes(self._file(name), data)

    def _snapshot(self, page: dict[str, Any]) -> None:
        """Archive the current HTML before an update so the owner can roll back to any of the last MAX_VERSIONS builds."""
        cur = self._file(page["id"])
        if not cur.exists():
            return
        versions: list[dict[str, Any]] = list(page.get("versions") or [])
        next_v = (max((int(v.get("v") or 0) for v in versions), default=0)) + 1
        try:
            old_bytes = cur.read_bytes()
        except OSError:
            return
        atomic_write_bytes(self._version_file(page["id"], next_v), old_bytes)
        versions.append({
            "v": next_v,
            "changed": page.get("changed", ""),
            "size": len(old_bytes),
            "name": page.get("name", "file"),
        })
        while len(versions) > MAX_VERSIONS:
            dropped = versions.pop(0)
            try:
                self._version_file(page["id"], int(dropped["v"])).unlink(missing_ok=True)
            except OSError:
                pass
        page["versions"] = versions

    def link(self, page: dict[str, Any]) -> str:
        return f"{self._base}{PREFIX}{page['id']}"

    # --- serving -----------------------------------------------------------------------------

    def open(self, door: Any) -> Callable[[], None]:
        """Answer the links at the program's one door. Returns what stops answering them."""
        if door is None or not self.offered:
            return lambda: None
        return door.under("GET", PREFIX, self.serve)

    async def serve(self, request: Any) -> Any:
        """The page with this name, or None: the door then answers as it does for any path it does not know."""
        try:
            name = str(request.path)[len(PREFIX):]
            if not _NAME.fullmatch(name):
                return None
            page = next((p for p in self._read() if hmac.compare_digest(p["id"], name)), None)
            if page is None:
                return None
            body = self._file(page["id"]).read_bytes()
        except Exception:
            return None         # a page that cannot be read is a page that is not there; a failure must not answer differently
        from aiohttp import web
        return web.Response(body=body, headers=dict(HEADERS))

    # --- what is being asked for -------------------------------------------------------------

    def _wanted_file(self, args: dict[str, Any], tool: str) -> tuple[dict[str, Any], bytes, str]:
        """The kept file, its bytes and its text. Refuses in words the model can act on, before the owner is asked anything."""
        file_id = " ".join(str(args.get("file") or "").split())
        if not file_id:
            raise AppError(f"{tool} needs `file`: the id of a kept HTML file. The run that made the file gives its id, and so does files_find.")
        entry = self._shelf.get(file_id) if self._shelf is not None else None
        if entry is None:
            raise AppError(f"No kept file has the id {file_id[:40]}. Use files_find to get the id.")
        name = str(entry.get("name") or "file")
        if not (str(entry.get("mime") or "").lower().startswith("text/html") or name.lower().endswith((".html", ".htm"))):
            raise AppError(f"{name} is not an HTML file. A page is one self-contained HTML file: make one with the code tool and publish that.")
        if int(entry.get("size") or 0) > MOST:
            raise AppError(f"{name} is {_human(int(entry['size']))}, and the largest page that can be published is 2 MB. Make it smaller: "
                           "fewer rows, or smaller pictures inside it.")
        data = self._shelf.data(entry) if entry.get("kept") else None
        if data is None:
            raise AppError(f"{name} is kept as a record only: there is no copy of it here to publish.")
        if len(data) > MOST:
            raise AppError(f"{name} is {_human(len(data))}, and the largest page that can be published is 2 MB.")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise AppError(f"{name} is not saved as UTF-8 text, and a page is served as UTF-8. Write the file again with encoding utf-8.") from None
        if not text.strip():
            raise AppError(f"{name} is empty.")
        return entry, data, text

    def _wanted_page(self, args: dict[str, Any], tool: str) -> dict[str, Any]:
        """The published page, by its short name. A link or a whole name is refused, so that neither ends up in a log
        of what was asked for."""
        said = str(args.get("page") or "").strip()
        if not said:
            raise AppError(f"{tool} needs `page`: the page's short name, the six characters page_list shows in brackets.")
        if len(said) != SHORT:
            raise AppError("`page` must be the page's short name: the six characters page_list shows in brackets, not its link or its title.")
        page = next((p for p in self._read() if p["id"][:SHORT] == said), None)
        if page is None:
            raise AppError("No published page has that short name. Use page_list to see what is published.")
        return page

    def _title(self, args: dict[str, Any]) -> str:
        title = " ".join(str(args.get("title") or "").split())[:120]
        if not title:
            raise AppError("page_publish needs `title`: a few words the owner will know the page by.")
        return title

    def _room(self) -> None:
        if len(self._read()) >= MOST_PAGES:
            raise AppError(f"{MOST_PAGES} pages are published already, and that is the most there can be. Nothing was published. Ask the "
                           "owner which page to remove (page_list shows them), remove it with page_remove, and then publish this one.")

    # --- the gate ----------------------------------------------------------------------------

    def _about_file(self, entry: dict[str, Any], data: bytes, text: str, label: str = "File") -> str:
        where = " ".join(str(entry.get("origin") or "").split())[:200] or SOURCES.get(str(entry.get("source") or "chat"), str(entry.get("source")))
        count, hosts, _ = read_html(text)
        if not count:
            links = "none"
        else:
            shown = ", ".join(hosts[:HOSTS_SHOWN])
            more = f", and {len(hosts) - HOSTS_SHOWN} more" if len(hosts) > HOSTS_SHOWN else ""
            links = f"{count}, to {shown}{more}"
        return f"{label}: {entry.get('name', 'file')} ({_human(len(data))})\nWhere it came from: {where}\nLinks in the page: {links}"

    def describe_publish(self, args: dict[str, Any]) -> str:
        title = self._title(args)
        entry, data, text = self._wanted_file(args, "page_publish")
        self._room()
        return f"Publish this page at a link?\n\nTitle: {title}\n{self._about_file(entry, data, text)}\n\n{WHO}"

    def describe_update(self, args: dict[str, Any]) -> str:
        page = self._wanted_page(args, "page_update")
        entry, data, text = self._wanted_file(args, "page_update")
        return (f"Replace this published page with a new version? Its link stays the same.\n\n"
                f"Page: {page.get('title', 'untitled')}\nLast changed: {_when(page.get('changed'))}\n"
                f"{self._about_file(entry, data, text, 'New file')}\n\n{WHO}")

    def describe_rollback(self, args: dict[str, Any]) -> str:
        page = self._wanted_page(args, "page_rollback")
        versions = list(page.get("versions") or [])
        if not versions:
            raise AppError(f"Page {page.get('title', 'untitled')} has no previous versions to roll back to.")
        wanted = args.get("version")
        target = next((v for v in versions if int(v.get("v") or 0) == int(wanted)), None) if wanted is not None else versions[-1]
        if target is None:
            raise AppError(f"Version {wanted} is not available. Use page_versions to see kept versions.")
        return (f"Roll back published page `{page.get('title', 'untitled')}` to version v{target['v']} "
                f"(from {_when(target.get('changed'))}, {_human(int(target.get('size') or 0))})? Its link stays the same.\n\n{WHO}")

    def add_rules(self, gate: Gate) -> None:
        # Always asked, and not from a setting: this is what makes something readable by people the owner has not named.
        gate.rule(PUBLISH, ASK, self.describe_publish, floor=True)       # floor: it shows something to people; never judged (gate.py)
        gate.rule(UPDATE, ASK, self.describe_update, floor=True)
        gate.rule(ROLLBACK, ASK, self.describe_rollback, floor=True)
        gate.rule(REMOVE, ALLOW)        # it only withdraws
        gate.rule(LIST, ALLOW)
        gate.rule(VERSIONS, ALLOW)

    # --- the tools ---------------------------------------------------------------------------

    def _new_name(self, pages: list[dict[str, Any]]) -> str:
        taken = {p["id"][:SHORT] for p in pages}
        while True:
            name = secrets.token_urlsafe(24)
            # A link that ends in a mark is cut short by some chat programs, and a short name is easier to say in letters and digits.
            if name[:SHORT].isalnum() and name[-1].isalnum() and name[:SHORT] not in taken:
                return name

    def _outside_note(self, text: str) -> str:
        outside = read_html(text)[2]
        return (f"\nNote: the file asks for {outside} thing{'s' if outside != 1 else ''} from outside itself (a script, stylesheet, font, "
                "picture or frame). None of them will load at the link. If the page needs them, put them inside the file and use "
                "page_update.") if outside else ""

    def handlers(self) -> dict[str, Any]:
        async def publish(a: dict[str, Any]) -> str:
            title = self._title(a)
            entry, data, text = self._wanted_file(a, "page_publish")
            self._room()
            pages = self._read()
            at = self._now().isoformat(timespec="seconds")
            page = {"id": self._new_name(pages), "title": title, "made": at, "changed": at, "size": len(data),
                    "file": entry["id"], "name": str(entry.get("name") or "file")}
            self._store(page["id"], data)
            self._write(pages + [page])
            self._journal.write("page", action="publish", page=page["id"][:SHORT], bytes=len(data), file=entry["id"], source=str(entry.get("source") or ""))
            return (f"Done. The page is published.\nlink: {self.link(page)}\nshort name: {page['id'][:SHORT]}\n"
                    "Give the owner this link exactly as it is. Anyone who has it can read the page. To change the page later use "
                    f"page_update with the short name, which keeps the link.{self._outside_note(text)}")

        async def update(a: dict[str, Any]) -> str:
            page = self._wanted_page(a, "page_update")
            entry, data, text = self._wanted_file(a, "page_update")
            pages = self._read()
            mine = next(p for p in pages if p["id"] == page["id"])
            self._snapshot(mine)
            self._store(mine["id"], data)
            mine.update(changed=self._now().isoformat(timespec="seconds"), size=len(data), file=entry["id"], name=str(entry.get("name") or "file"))
            self._write(pages)
            self._journal.write("page", action="update", page=mine["id"][:SHORT], bytes=len(data), file=entry["id"], source=str(entry.get("source") or ""))
            return (f"Done. The page {mine.get('title', '')} now shows the new version, at the same link.\nlink: {self.link(mine)}\n"
                    f"Use this link exactly as it is.{self._outside_note(text)}")

        async def remove(a: dict[str, Any]) -> str:
            page = self._wanted_page(a, "page_remove")
            # Out of the index first: from that moment the link answers that nothing is there, whatever becomes of the file.
            self._write([p for p in self._read() if p["id"] != page["id"]])
            try:
                self._file(page["id"]).unlink(missing_ok=True)
                for v in page.get("versions") or []:
                    self._version_file(page["id"], int(v["v"])).unlink(missing_ok=True)
            except OSError:
                pass
            self._journal.write("page", action="remove", page=page["id"][:SHORT], bytes=int(page.get("size") or 0))
            return f"Done. The page {page.get('title', '')} is taken down. Its link now answers that nothing is there, and cannot be brought back: publishing again gives a new link."

        async def listing(a: dict[str, Any]) -> str:
            pages = sorted(self._read(), key=lambda p: str(p.get("changed", "")), reverse=True)
            if not pages:
                return "No pages are published."
            return f"Published pages ({len(pages)} of at most {MOST_PAGES}):\n" + "\n".join(
                f"[{p['id'][:SHORT]}] {p.get('title', 'untitled')}\n    link: {self.link(p)}\n    last changed {_when(p.get('changed'))}, {_human(int(p.get('size') or 0))}"
                for p in pages)

        async def versions(a: dict[str, Any]) -> str:
            page = self._wanted_page(a, "page_versions")
            vs = list(page.get("versions") or [])
            if not vs:
                return f"[{page['id'][:SHORT]}] {page.get('title', 'untitled')} has only its current live version (no older snapshots yet)."
            lines = [f"[{page['id'][:SHORT]}] {page.get('title', 'untitled')}: kept previous snapshots:"]
            for v in reversed(vs):
                lines.append(f"  v{v['v']}: {_when(v.get('changed'))}, {_human(int(v.get('size') or 0))} ({v.get('name', 'file')})")
            return "\n".join(lines)

        async def rollback(a: dict[str, Any]) -> str:
            page = self._wanted_page(a, "page_rollback")
            pages = self._read()
            mine = next(p for p in pages if p["id"] == page["id"])
            vs = list(mine.get("versions") or [])
            if not vs:
                raise AppError("No previous version is kept for this page.")
            wanted = a.get("version")
            target = next((v for v in vs if int(v.get("v") or 0) == int(wanted)), None) if wanted is not None else vs[-1]
            if target is None:
                raise AppError(f"Version {wanted} was not found. Use page_versions to list kept versions.")
            vpath = self._version_file(mine["id"], int(target["v"]))
            if not vpath.exists():
                raise AppError(f"Snapshot v{target['v']} is missing on disk.")
            data = vpath.read_bytes()
            self._snapshot(mine)
            self._store(mine["id"], data)
            mine.update(changed=self._now().isoformat(timespec="seconds"), size=len(data), name=str(target.get("name") or "file"))
            self._write(pages)
            self._journal.write("page", action="rollback", page=mine["id"][:SHORT], version=target["v"], bytes=len(data))
            return f"Done. Rolled back {mine.get('title', '')} to v{target['v']} at the same link.\nlink: {self.link(mine)}"

        def safe(action: str, run: Any) -> Any:
            async def handler(args: dict[str, Any]) -> dict[str, Any]:
                try:
                    return {"content": [{"type": "text", "text": await run(args)}]}
                except AppError as e:
                    self._journal.write("page", action=action, ok=False, error=str(e)[:200])
                    return {"content": [{"type": "text", "text": f"Not done: {e}"}], "is_error": True}
                except Exception as e:
                    self._journal.write("page", action=action, ok=False, error=type(e).__name__)
                    return {"content": [{"type": "text", "text": f"Not done: {type(e).__name__}"}], "is_error": True}
            return handler
        return {"page_publish": safe("publish", publish), "page_update": safe("update", update),
                "page_remove": safe("remove", remove), "page_list": safe("list", listing),
                "page_versions": safe("versions", versions), "page_rollback": safe("rollback", rollback)}


GUARDED = {"page_publish": PUBLISH, "page_update": UPDATE, "page_remove": REMOVE, "page_rollback": ROLLBACK}

SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "page_publish": ("Publish one kept HTML file as a page at a link the owner can open and hand to someone else. The file must be one "
                     "self-contained HTML file of at most 2 MB, made with the code tool. Gives back the link and the page's short name. The "
                     "owner is asked first, every time.",
                     {"type": "object",
                      "properties": {"file": {"type": "string", "description": "The kept file's id, from the run that made it or from files_find."},
                                     "title": {"type": "string", "description": "A few words the owner will know the page by."}},
                      "required": ["file", "title"]}),
    "page_update": ("Replace what a published page shows with a new kept HTML file. The link stays the same and the previous version is "
                    "snapshotted for rollback. The owner is asked first, every time.",
                    {"type": "object",
                     "properties": {"page": {"type": "string", "description": "The page's short name: the six characters page_list shows in brackets. Not its link."},
                                    "file": {"type": "string", "description": "The id of the kept HTML file with the new version."}},
                     "required": ["page", "file"]}),
    "page_remove": ("Take a published page down. Its link then answers that nothing is there.",
                    {"type": "object",
                     "properties": {"page": {"type": "string", "description": "The page's short name: the six characters page_list shows in brackets. Not its link."}},
                     "required": ["page"]}),
    "page_list": ("The pages that are published: each one's short name, title, link, when it last changed and its size.",
                  {"type": "object", "properties": {}}),
    "page_versions": ("List the kept previous snapshots of a published page so it can be rolled back if needed.",
                      {"type": "object",
                       "properties": {"page": {"type": "string", "description": "The page's short name (six characters)."}},
                       "required": ["page"]}),
    "page_rollback": ("Roll back a published page to a previous snapshot (latest snapshot if version is omitted). The link stays the same. Always asks approval.",
                      {"type": "object",
                       "properties": {"page": {"type": "string", "description": "The page's short name (six characters)."},
                                      "version": {"type": "integer", "description": "Optional version number from page_versions."}},
                       "required": ["page"]}),
}
