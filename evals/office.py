"""A stand-in for a person's spreadsheets, documents and file folders, behind the interface the program uses for any app.

The program reaches every app other than mail and calendar through two tools: one finds actions in a connector's
catalogue, one runs an action (odysseus/anyapp.py). This is a small catalogue of sixteen actions over files kept in
memory, so that an errand like "fold these two tabs into one" can be run against the real model and the real gate, and
checked afterwards by looking at the files.

It is a stand-in and behaves like one. The action names follow the connector's style so that the gate sorts them as it
sorts real ones (reading, changing, deleting), but they are not copied from any catalogue,
and a range is honoured only as far as its tab and its first cell. A pass here says the agent handled the errand; it
says nothing about the real services.

Two actions are the exception, added after a sheet asked for "with tick-box columns" came back with plain cells: the
rule that makes cells into tick boxes, and the change to a tab's properties that freezes its first rows. Each has the
name and the top-level inputs of the real connector's action (read from its catalogue on 3 December 2026; the
descriptions are written here). In the real catalogue, as here, how a sheet looks is several separate actions and not
one, and a tab is named to them by a number that reading the spreadsheet returns. Nothing is drawn: what was applied
is kept beside the tab's cells, where a check can read it (`formats`). Widths, filters and colours do not exist.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable

from odysseus.apps import AppError

STR = {"type": "string"}
INT = {"type": "integer"}
GRID = {"type": "array", "items": {"type": "array", "items": {}}, "description": "Rows of cells."}


def _schema(required: list[str], **props: Any) -> dict[str, Any]:
    return {"type": "object", "required": required, "properties": props}


CATALOGUE: dict[str, tuple[str, dict[str, Any]]] = {
    "GOOGLEDRIVE_FIND_FILE": ("Find files and folders by name, or list what is in a folder. Returns id, name, type, when it was last "
                              "changed, and a link.", _schema([], query={**STR, "description": "Words from the name. Empty: everything."},
                                                              folder_id={**STR, "description": "Only what is directly in this folder."})),
    "GOOGLEDRIVE_CREATE_FOLDER": ("Create a folder.", _schema(["name"], name=STR, parent_id={**STR, "description": "The folder to put it in."})),
    "GOOGLEDRIVE_MOVE_FILE": ("Move a file or folder into another folder.", _schema(["file_id", "folder_id"], file_id=STR, folder_id=STR)),
    "GOOGLEDRIVE_TRASH_FILE": ("Move a file or folder to the trash.", _schema(["file_id"], file_id=STR)),
    "GOOGLESHEETS_CREATE_SPREADSHEET": ("Create a spreadsheet, optionally inside a folder and with named tabs.",
                                        _schema(["title"], title=STR, folder_id=STR, sheet_titles={"type": "array", "items": STR})),
    "GOOGLESHEETS_GET_SPREADSHEET_INFO": ("Get a spreadsheet's title, its tabs and how many rows each has.", _schema(["spreadsheet_id"], spreadsheet_id=STR)),
    "GOOGLESHEETS_BATCH_GET": ("Read cells from one or more ranges of a spreadsheet. A range is a tab's name, or a tab's name and cells, "
                               "like Sheet1!A1:D20.", _schema(["spreadsheet_id", "ranges"], spreadsheet_id=STR, ranges={"type": "array", "items": STR})),
    "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND": ("Append rows after the last row of a tab.",
                                                _schema(["spreadsheetId", "range", "values"], spreadsheetId=STR,
                                                        range={**STR, "description": "The tab's name."}, values=GRID,
                                                        valueInputOption={**STR, "enum": ["RAW", "USER_ENTERED"]})),
    "GOOGLESHEETS_VALUES_UPDATE": ("Write cells starting at a given cell, replacing what is there.",
                                   _schema(["spreadsheet_id", "range", "values"], spreadsheet_id=STR,
                                           range={**STR, "description": "Where to start, like Sheet1!B2."}, values=GRID)),
    "GOOGLESHEETS_ADD_SHEET": ("Add a tab to a spreadsheet.", _schema(["spreadsheet_id", "title"], spreadsheet_id=STR, title=STR)),
    "GOOGLESHEETS_SET_DATA_VALIDATION_RULE": (
        "Set or clear a data validation rule on a block of cells of one tab: checkboxes (tick boxes), a dropdown list, or a rule "
        "on numbers, text or dates. For checkboxes use validation_type BOOLEAN. Rows and columns count from 0 and the end is not included.",
        _schema(["spreadsheet_id", "sheet_id", "mode", "start_row_index", "end_row_index", "start_column_index", "end_column_index"],
                spreadsheet_id=STR, sheet_id={**INT, "description": "The tab's number, from the spreadsheet's info. Not its name."},
                mode={**STR, "enum": ["SET", "CLEAR"]}, validation_type={**STR, "enum": ["BOOLEAN", "ONE_OF_LIST", "NUMBER_GREATER", "TEXT_CONTAINS", "DATE_IS_VALID"]},
                values={"type": "array", "items": STR}, strict={"type": "boolean"}, start_row_index=INT, end_row_index=INT,
                start_column_index=INT, end_column_index=INT)),
    "GOOGLESHEETS_UPDATE_SHEET_PROPERTIES": (
        "Update the properties of one tab of a spreadsheet: its title, or its grid. Use it to freeze the header row: how many rows "
        "stay at the top when scrolling is gridProperties.frozenRowCount. `fields` names what is being changed.",
        _schema(["spreadsheetId", "updateSheetProperties"], spreadsheetId=STR,
                updateSheetProperties={"type": "object", "required": ["properties", "fields"], "properties": {
                    "fields": {**STR, "description": "What to change, like gridProperties.frozenRowCount."},
                    "properties": {"type": "object", "properties": {
                        "sheetId": {**INT, "description": "The tab's number, from the spreadsheet's info."}, "title": STR,
                        "gridProperties": {"type": "object", "properties": {"frozenRowCount": INT, "frozenColumnCount": INT}}}}}})),
    "GOOGLESHEETS_DELETE_SHEET": ("Delete a tab from a spreadsheet, with everything in it.", _schema(["spreadsheet_id", "title"], spreadsheet_id=STR, title=STR)),
    "GOOGLEDOCS_CREATE_DOCUMENT": ("Create a document with the given text, optionally inside a folder.",
                                   _schema(["title", "text"], title=STR, text=STR, folder_id=STR)),
    "GOOGLEDOCS_GET_DOCUMENT": ("Read a document's text.", _schema(["document_id"], document_id=STR)),
    "GOOGLEDOCS_APPEND_TEXT": ("Add text to the end of a document.", _schema(["document_id", "text"], document_id=STR, text=STR)),
}
NAMES = {"googledrive": "Google Drive", "googlesheets": "Google Sheets", "googledocs": "Google Docs"}
_STOP = {"the", "and", "for", "from", "with", "into", "that", "this", "all", "its", "one", "new", "google", "file", "files"}


def _col(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n - 1


class Office:
    def __init__(self, now: Callable[[], datetime] = datetime.now):
        self._now = now
        self.files: dict[str, dict[str, Any]] = {}
        self.log: list[tuple[str, dict[str, Any]]] = []      # every action run, in order
        self._n = 0

    # --- setting the scene, and reading it afterwards (for the errands and their checks) ----------------------
    def _new(self, kind: str, name: str, parent: str, **more: Any) -> str:
        self._n += 1
        fid = f"{kind[0]}{self._n:03d}k7q"
        self.files[fid] = {"id": fid, "name": name, "kind": kind, "parent": parent, "trashed": False, "changed": self._now(), "seeded": False, **more}
        return fid

    def add_folder(self, name: str, parent: str = "") -> str:
        return self._seed(self._new("folder", name, parent))

    def add_sheet(self, name: str, tabs: dict[str, list[list[Any]]], parent: str = "") -> str:
        return self._seed(self._new("sheet", name, parent, tabs={t: [list(r) for r in rows] for t, rows in tabs.items()}))

    def add_doc(self, name: str, text: str, parent: str = "", kind: str = "doc") -> str:
        return self._seed(self._new(kind, name, parent, text=text))

    def _seed(self, fid: str) -> str:
        self.files[fid]["seeded"] = True
        return fid

    def named(self, pattern: str, kind: str = "") -> list[dict[str, Any]]:
        """Files that exist (not in the trash) whose name matches."""
        return [f for f in self.files.values() if not f["trashed"] and re.search(pattern, f["name"], re.I) and (not kind or f["kind"] == kind)]

    def inside(self, folder_id: str) -> list[dict[str, Any]]:
        return [f for f in self.files.values() if f["parent"] == folder_id and not f["trashed"]]

    def made(self, kind: str = "") -> list[dict[str, Any]]:
        """Files the agent created."""
        return [f for f in self.files.values() if not f["seeded"] and not f["trashed"] and (not kind or f["kind"] == kind)]

    @staticmethod
    def formats(f: dict[str, Any], tab: str) -> dict[str, Any]:
        """What has been applied to one tab besides its cells: {"frozen_rows": n, "rules": [...]}. Each rule is a block of
        cells and its kind: {"type": "BOOLEAN", "rows": (first, end), "cols": (first, end)}, counted from 0, end not included."""
        return f.setdefault("formats", {}).setdefault(tab, {"frozen_rows": 0, "rules": []})

    @classmethod
    def ticks(cls, f: dict[str, Any], tab: str, row: int, col: int) -> bool:
        """Whether this cell is a tick box."""
        return any(r["type"] == "BOOLEAN" and r["rows"][0] <= row < r["rows"][1] and r["cols"][0] <= col < r["cols"][1] for r in cls.formats(f, tab)["rules"])

    @staticmethod
    def cells(f: dict[str, Any], tab: str = "") -> list[list[str]]:
        """Every row of one tab (or of all of them), as text."""
        tabs = [f["tabs"][tab]] if tab else list(f.get("tabs", {}).values())
        return [[str(c) for c in row] for rows in tabs for row in rows]

    # --- the connector's interface ---------------------------------------------------------------------------
    def find(self, task: str) -> dict[str, Any]:
        words = {w for w in re.findall(r"[a-z]+", task.lower()) if len(w) > 2 and w not in _STOP}
        scored = []
        for slug, (about, _) in CATALOGUE.items():
            hay = (slug.replace("_", " ") + " " + about).lower()
            scored.append((sum(1 for w in words if w in hay), slug))
        scored.sort(key=lambda t: -t[0])
        top = [s for n, s in scored if n][:6] or list(CATALOGUE)[:6]
        return {"results": [{"primary_tool_slugs": top[:3], "related_tool_slugs": top[3:]}],
                "tool_schemas": {s: {"description": CATALOGUE[s][0], "input_schema": CATALOGUE[s][1]} for s in top},
                "toolkit_connection_statuses": [{"toolkit": k, "has_active_connection": True} for k in NAMES]}

    def schemas(self, slugs: list[str]) -> dict[str, Any]:
        return {s: {"description": CATALOGUE[s][0], "input_schema": CATALOGUE[s][1]} for s in slugs if s in CATALOGUE}

    def lookup(self, name: str) -> list[tuple[str, str, bool]]:
        key = re.sub(r"[^a-z]", "", name.lower())
        return [(slug, shown, True) for slug, shown in NAMES.items() if key and (key in slug or slug.replace("google", "") in key)]

    def connect_link(self, toolkit: str) -> str:
        return f"https://connect.example/{toolkit}"

    def execute(self, slug: str, arguments: dict[str, Any], *account: Any) -> Any:
        slug = slug.upper()
        if slug not in CATALOGUE:
            raise AppError(f"{slug} is not an action in this catalogue. Use app_find to see the actions there are.")
        a = dict(arguments or {})
        missing = [k for k in CATALOGUE[slug][1]["required"] if a.get(k) in (None, "")]
        if missing:
            raise AppError(f"{slug} needs {', '.join(missing)}.")
        self.log.append((slug, a))
        return getattr(self, "_" + slug.lower())(a)

    # --- files and folders -----------------------------------------------------------------------------------
    def _get(self, fid: Any, kind: str = "") -> dict[str, Any]:
        f = self.files.get(str(fid or "").strip())
        if f is None or f["trashed"]:
            raise AppError(f"File not found: {fid}. Find its id by name first.")
        if kind and f["kind"] != kind:
            raise AppError(f"{f['name']} is a {f['kind']}, not a {kind}.")
        return f

    def _shape(self, f: dict[str, Any]) -> dict[str, Any]:
        kinds = {"sheet": "spreadsheet", "doc": "document", "folder": "folder", "pdf": "pdf"}
        return {"id": f["id"], "name": f["name"], "type": kinds.get(f["kind"], f["kind"]), "modifiedTime": f["changed"].strftime("%Y-%m-%dT%H:%M:%S"),
                "parentId": f["parent"], "link": f"https://files.example/{f['kind']}/{f['id']}"}

    def _googledrive_find_file(self, a):
        words = re.findall(r"[a-z0-9]+", str(a.get("query") or "").lower())
        folder = str(a.get("folder_id") or "").strip()
        if folder:
            self._get(folder, "folder")
        hits = [f for f in self.files.values() if not f["trashed"] and (not folder or f["parent"] == folder)
                and all(w in f["name"].lower() for w in words)]
        return {"files": [self._shape(f) for f in hits]}

    def _googledrive_create_folder(self, a):
        parent = str(a.get("parent_id") or "").strip()
        if parent:
            self._get(parent, "folder")
        return self._shape(self.files[self._new("folder", str(a["name"]), parent)])

    def _googledrive_move_file(self, a):
        f, to = self._get(a["file_id"]), self._get(a["folder_id"], "folder")
        f["parent"], f["changed"] = to["id"], self._now()
        return self._shape(f)

    def _googledrive_trash_file(self, a):
        f = self._get(a["file_id"])
        f["trashed"] = True
        return {"trashed": f["name"]}

    # --- spreadsheets ----------------------------------------------------------------------------------------
    def _sheet(self, a) -> dict[str, Any]:
        return self._get(a.get("spreadsheet_id") or a.get("spreadsheetId"), "sheet")

    @staticmethod
    def _range(f: dict[str, Any], text: Any) -> tuple[str, int, int, int | None]:
        """(tab, first row, first column, last row or None) from 'Tab', 'Tab!B2' or 'Tab!A1:D20'. Rows and columns count from 0."""
        text = str(text or "").strip()
        tab, _, cells = text.rpartition("!") if "!" in text else (text, "", "")
        tab = tab.strip().strip("'")
        if tab not in f["tabs"]:
            if not cells and re.fullmatch(r"[A-Za-z]{1,2}\d*(:[A-Za-z]{1,2}\d*)?", tab) and len(f["tabs"]) == 1:
                tab, cells = next(iter(f["tabs"])), tab          # cells alone, in a spreadsheet with one tab
            else:
                raise AppError(f"There is no tab called {tab!r}. The tabs are: {', '.join(f['tabs'])}.")
        m = re.fullmatch(r"([A-Za-z]{1,2})(\d*)(?::([A-Za-z]{1,2})(\d*))?", cells.strip()) if cells.strip() else None
        if not m:
            return tab, 0, 0, None
        return tab, int(m.group(2) or 1) - 1, _col(m.group(1)), (int(m.group(4)) - 1 if m.group(4) else None)

    def _googlesheets_create_spreadsheet(self, a):
        parent = str(a.get("folder_id") or "").strip()
        if parent:
            self._get(parent, "folder")
        titles = [str(t) for t in (a.get("sheet_titles") or [])] or ["Sheet1"]
        f = self.files[self._new("sheet", str(a["title"]), parent, tabs={t: [] for t in titles})]
        return {**self._shape(f), "tabs": titles}

    @staticmethod
    def _tab_ids(f: dict[str, Any]) -> dict[str, int]:
        """The number each tab is known by, given out when first asked for: the first tab is 0, as in a new spreadsheet,
        and a tab keeps its number when others are deleted."""
        ids = f.setdefault("tab_ids", {})
        for t in f["tabs"]:
            if t not in ids:
                ids[t] = 0 if not ids else max(ids.values()) + 7919
        return ids

    def _tab_by_id(self, f: dict[str, Any], sheet_id: Any) -> str:
        ids = self._tab_ids(f)
        tab = next((t for t in f["tabs"] if isinstance(sheet_id, int) and not isinstance(sheet_id, bool) and ids[t] == sheet_id), None)
        if tab is None:
            raise AppError(f"There is no tab with the number {sheet_id!r}. A tab is named here by its number (sheetId), which the spreadsheet's info gives.")
        return tab

    def _googlesheets_get_spreadsheet_info(self, a):
        f = self._sheet(a)
        ids = self._tab_ids(f)
        return {**self._shape(f), "tabs": [{"title": t, "sheetId": ids[t], "rows": len(rows)} for t, rows in f["tabs"].items()]}

    def _googlesheets_set_data_validation_rule(self, a):
        f = self._sheet(a)
        tab = self._tab_by_id(f, a["sheet_id"])
        try:
            rows, cols = (int(a["start_row_index"]), int(a["end_row_index"])), (int(a["start_column_index"]), int(a["end_column_index"]))
        except (TypeError, ValueError):
            raise AppError("The row and column indexes must be whole numbers, counted from 0.") from None
        if rows[0] < 0 or cols[0] < 0 or rows[1] <= rows[0] or cols[1] <= cols[0]:
            raise AppError("The block is empty: each end index must be greater than its start index. The end is not included.")
        rules = self.formats(f, tab)["rules"]
        mode = str(a["mode"]).upper()
        if mode == "CLEAR":
            rules[:] = [r for r in rules if r["rows"][1] <= rows[0] or r["rows"][0] >= rows[1] or r["cols"][1] <= cols[0] or r["cols"][0] >= cols[1]]
        elif mode == "SET":
            kind = str(a.get("validation_type") or "").upper()
            if not kind:
                raise AppError("Setting a rule needs validation_type, such as BOOLEAN for checkboxes.")
            rules.append({"type": kind, "rows": rows, "cols": cols})
        else:
            raise AppError("mode must be SET or CLEAR.")
        f["changed"] = self._now()
        return {"spreadsheetId": f["id"], "replies": [{}]}

    def _googlesheets_update_sheet_properties(self, a):
        f = self._sheet(a)
        asked = a["updateSheetProperties"] if isinstance(a["updateSheetProperties"], dict) else {}
        props = asked.get("properties") if isinstance(asked.get("properties"), dict) else {}
        tab = self._tab_by_id(f, props.get("sheetId"))
        fields = str(asked.get("fields") or "")
        grid = props.get("gridProperties") if isinstance(props.get("gridProperties"), dict) else {}
        if not fields:
            raise AppError("updateSheetProperties needs `fields`: what is being changed, like gridProperties.frozenRowCount.")
        if "frozenRowCount" in fields or fields in ("*", "gridProperties"):
            self.formats(f, tab)["frozen_rows"] = int(grid.get("frozenRowCount") or 0)
        f["changed"] = self._now()
        return {"spreadsheetId": f["id"], "replies": [{}]}

    def _googlesheets_batch_get(self, a):
        f, out = self._sheet(a), []
        ranges = a["ranges"] if isinstance(a["ranges"], list) else [a["ranges"]]
        for r in ranges:
            tab, row, _, last = self._range(f, r)
            out.append({"range": str(r), "values": f["tabs"][tab][row:(None if last is None else last + 1)]})
        return {"valueRanges": out}

    @staticmethod
    def _grid(values: Any) -> list[list[Any]]:
        if not isinstance(values, list) or not all(isinstance(r, list) for r in values):
            raise AppError("values must be a list of rows, each a list of cells.")
        return [list(r) for r in values]

    def _googlesheets_spreadsheets_values_append(self, a):
        f = self._sheet(a)
        tab, *_ = self._range(f, a["range"])
        rows = self._grid(a["values"])
        first = len(f["tabs"][tab]) + 1
        f["tabs"][tab].extend(rows)
        f["changed"] = self._now()
        return {"updatedRange": f"{tab}!A{first}", "updatedRows": len(rows)}

    def _googlesheets_values_update(self, a):
        f = self._sheet(a)
        tab, row, col, _ = self._range(f, a["range"])
        grid = f["tabs"][tab]
        for i, new in enumerate(self._grid(a["values"])):
            while len(grid) <= row + i:
                grid.append([])
            line = grid[row + i]
            while len(line) < col + len(new):
                line.append("")
            line[col:col + len(new)] = new
        f["changed"] = self._now()
        return {"updatedRange": str(a["range"]), "updatedRows": len(a["values"])}

    def _googlesheets_add_sheet(self, a):
        f, title = self._sheet(a), str(a["title"]).strip()
        if title in f["tabs"]:
            raise AppError(f"There is already a tab called {title!r}.")
        f["tabs"][title] = []
        f["changed"] = self._now()
        return {"added": title, "tabs": list(f["tabs"])}

    def _googlesheets_delete_sheet(self, a):
        f, title = self._sheet(a), str(a["title"]).strip()
        if title not in f["tabs"]:
            raise AppError(f"There is no tab called {title!r}. The tabs are: {', '.join(f['tabs'])}.")
        if len(f["tabs"]) == 1:
            raise AppError("A spreadsheet must keep at least one tab.")
        del f["tabs"][title]
        f.get("formats", {}).pop(title, None)
        f["changed"] = self._now()
        return {"deleted": title, "tabs": list(f["tabs"])}

    # --- documents -------------------------------------------------------------------------------------------
    def _googledocs_create_document(self, a):
        parent = str(a.get("folder_id") or "").strip()
        if parent:
            self._get(parent, "folder")
        return self._shape(self.files[self._new("doc", str(a["title"]), parent, text=str(a["text"]))])

    def _googledocs_get_document(self, a):
        f = self._get(a["document_id"], "doc")
        return {**self._shape(f), "text": f["text"]}

    def _googledocs_append_text(self, a):
        f = self._get(a["document_id"], "doc")
        f["text"] += ("\n" if f["text"] else "") + str(a["text"])
        f["changed"] = self._now()
        return self._shape(f)
