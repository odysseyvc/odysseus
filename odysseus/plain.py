"""What an action would do, written for a person and not for a machine.

A question put to the owner used to show the action as the service spells it and its inputs as the program holds them:

    Action: GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND
    With:
    { "spreadsheetId": "1ONA...", "values": [ [ "23 Oct", "Asha", ...

Every character of it was true and almost none of it could be read on a phone. The owner approved fourteen rows of a
spreadsheet by scrolling through sixty lines of brackets, cut across three messages wherever the limit fell. A question
nobody can read is approved without being read, which is the failure the question exists to prevent.

This module turns the same action and the same inputs into lines a person reads: what will be done, in words; rows as rows;
fields by name. Nothing that bears on the decision is left out and nothing is summarised: the rule that the owner sees
everything they approve is kept, and the gate still refuses a question too long to show whole. It knows no service. It
works from the shape of the inputs alone: a list of lists is a table, a list of things with fields is a list, a long
opaque string is an identifier.

Since 30 November 2026 two kinds of input are no longer shown in a question when the thing acted on has a name of its
own: identifiers a person cannot use (a sheet's id), and settings written in a service's own code words (USER_ENTERED).
The owner's words: "polished, concise, and user-facing". Neither is something a person can judge, and a line says how
many were left out. When nothing in the inputs names the thing, the identifiers are all there is to say which thing it
is, so they are still shown, last and labelled. The words of a message, a recipient, a name and an amount are content
and are always shown.

It also writes the record of what was done that goes under a reply (did, record): one short line, from the action's
name and the thing's own name, with no identifier in it at all. The whole of every action stays in the journal.
"""
from __future__ import annotations

import re
from typing import Any

_OPAQUE = re.compile(r"[A-Za-z0-9_\-]{20,}")            # an id: long, and with no spaces
_SMALL = {"a", "an", "the", "of", "to", "in", "on", "for", "and", "or", "by", "with"}


def words(name: str) -> str:
    """spreadsheetId -> spreadsheet id; value_input_option -> value input option."""
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name)).replace("_", " ").replace("-", " ")
    return " ".join(name.split()).lower()


def action(slug: str) -> str:
    """What the action is called, read as words: GOOGLESHEETS_VALUES_APPEND -> Values append.

    Only the name is used, never the service's own description of the action. The name is what the gate sorted the
    action by, so what the owner reads and what the rule judged are the same thing. A description is prose by whoever
    published the action, and letting it open the question would let them choose the words the owner is asked in."""
    parts = [p for p in str(slug).split("_")[1:] if p] or [str(slug)]
    return " ".join(parts).capitalize()


def app(name: str) -> str:
    """googlesheets -> Google Sheets: the name a person knows the app by, where the service gave only its own short name."""
    low = str(name).replace("_", " ").strip()
    for maker in ("google", "microsoft"):
        if low.lower().startswith(maker) and len(low) > len(maker) and " " not in low:
            low = maker + " " + low[len(maker):]
    return " ".join(w if w.lower() in _SMALL else w[:1].upper() + w[1:] for w in low.split())


def _cell(v: Any) -> str:
    if v is None or v == "":
        return "(empty)"
    if isinstance(v, bool):
        return "yes" if v else "no"
    return " ".join(str(v).split()) if not isinstance(v, (dict, list)) else _inline(v)


def _inline(v: Any) -> str:
    if isinstance(v, dict):
        return "; ".join(f"{words(k)}: {_cell(x)}" for k, x in v.items())
    if isinstance(v, list):
        return ", ".join(_cell(x) for x in v)
    return _cell(v)


def _is_table(v: Any) -> bool:
    return isinstance(v, list) and len(v) > 0 and all(isinstance(r, list) for r in v)


def _is_records(v: Any) -> bool:
    return isinstance(v, list) and len(v) > 0 and all(isinstance(r, dict) for r in v)


_CODE_WORD = re.compile(r"[A-Z][A-Z0-9]*(_[A-Z0-9]+)+")      # USER_ENTERED: a setting in the service's own code words
# The inputs that carry a thing's own name, by the last word of the input's name. Looked for in every action alike.
_NAMING = ("title", "name", "subject", "tab", "label", "filename", "summary")
RECORD_MOST = 300       # characters of the record of what was done, under a reply; what is beyond it is counted
UNASKED = " without asking"     # how a line of the record is marked, where it is made, as having run with no question


def _is_id(key: str, value: Any) -> bool:
    """An identifier a person cannot use: a long string with no spaces, or anything short under a name that says "id"."""
    if isinstance(value, str) and _OPAQUE.fullmatch(value.strip()):
        return True
    last = (words(key).split() or [""])[-1]
    return last in ("id", "ids") and not isinstance(value, (dict, list)) and " " not in str(value).strip()


def _is_setting(key: str, value: Any) -> bool:
    return isinstance(value, str) and bool(_CODE_WORD.fullmatch(value.strip()))


def named(args: Any) -> str:
    """The thing's own name, where an input carries one: a title, a name, a subject, a tab. "" if none does."""
    if not isinstance(args, dict):
        return ""
    for key, value in args.items():
        last = (words(key).split() or [""])[-1]
        if last in _NAMING and isinstance(value, str) and value.strip() and not _is_id(key, value) and not _is_setting(key, value):
            return " ".join(value.split())[:80]
    for value in args.values():         # one level down: a service often wraps the thing's fields in an object
        if isinstance(value, dict) and named(value):
            return named(value)
    return ""


def counted(args: Any) -> str:
    """How much, where an input is a list: "31 rows" for a table, "4 attendees" for a list under that name. "" if none is."""
    if not isinstance(args, dict):
        return ""
    for key, value in args.items():
        if _is_table(value):
            return f"{len(value)} {'row' if len(value) == 1 else 'rows'}"
    for key, value in args.items():
        if isinstance(value, list) and len(value) > 1:
            return f"{len(value)} {words(key)}"
    return ""


# The record says what was done, so it is written in the past tense with the act first: "Updated values", not "values
# update". These are English verbs, not anything about one app; an action whose name holds none of them is left as it is.
_VERBS = ("create", "add", "append", "update", "delete", "remove", "move", "copy", "rename", "insert", "set", "write", "upload",
          "trash", "archive", "edit", "patch", "put", "clear", "sort", "format", "merge", "duplicate", "import", "mark", "label",
          "assign", "close", "cancel", "restore", "replace", "upsert", "modify", "hide", "show", "freeze", "resize")
_PAST = {"set": "set", "put": "put", "write": "wrote", "format": "formatted", "cancel": "cancelled", "label": "labelled", "upsert": "added or updated"}


def done(act: str) -> str:
    """"values update" -> "updated values"; "create google sheet" -> "created sheet". The app is named after it anyway."""
    words_ = [w for w in act.split() if w != "google"]
    at = next((i for i, w in enumerate(words_) if w in _VERBS), None)
    if at is None:
        return " ".join(words_) or act
    verb = words_[at]
    past = _PAST.get(verb) or (verb + "d" if verb.endswith("e") else verb[:-1] + "ied" if verb.endswith("y") and verb[-2] not in "aeiou" else verb + "ed")
    return " ".join([past, *words_[:at], *words_[at + 1:]])


def did(slug: str, app_name: str, args: Any = None, names: Any = (), times: int = 1) -> str:
    """One line of the record of what was done, from the action's name read as words and the thing's own name.
    No identifier and no setting is ever in it: "create google sheet in Google Sheets: House help attendance"."""
    act = done(re.sub(r"(?<=[a-z])\d+\b", "", action(slug).lower()))        # a service's "sheet1" is a sheet
    called = [" ".join(str(n).split())[:80] for n in names if str(n).strip()] or ([named(args)] if named(args) else [])
    if len(called) > 5:         # a long list is named by its first few and counted
        called = called[:4] + [f"{len(called) - 4} more"]
    line = f"{act} in {app_name}"
    if called:
        return f"{line}: {_and(called)}"
    if times > 1:
        return f"{line}, {times} times"
    return line + (f" ({counted(args)})" if counted(args) else "")


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def record(lines: list[str], spared: Any = (), most: int = RECORD_MOST) -> str:
    """What was done on the owner's accounts, as one short paragraph to go under a reply. Every line comes from code that
    ran the act; this only makes them read as a person would write them. The same act on several things becomes one
    sentence, the same line several times is counted, and past `most` characters the rest are counted and not listed.
    That some ran with no question is said once, with the reason and how to put it back where the gate gave them
    (`spared`: what, why, how, from gate.pop_authorised)."""
    unasked = sum(1 for line in lines if UNASKED in line)
    merged: dict[str, list[str]] = {}
    for line in lines:
        line = " ".join(line.replace(UNASKED, "").split()).rstrip(".")
        head, sep, tail = line.partition(": ")
        merged.setdefault(head if sep else line, []).append(tail if sep else "")
    sentences = []
    for head, tails in merged.items():
        names = [t for t in tails if t]
        text = head + (f": {_and(list(dict.fromkeys(names)))}" if names else f", {len(tails)} times" if len(tails) > 1 else "")
        sentences.append(text[:1].upper() + text[1:] + ".")
    out, used = [], 0
    for n, sentence in enumerate(sentences):
        if out and used + len(sentence) > most:
            out.append(f"And {len(sentences) - n} more.")
            break
        if not out and len(sentence) > most:
            sentence = sentence[:most].rstrip() + "…"
        out.append(sentence)
        used += len(sentence) + 1
    spared = list(spared)
    total = unasked + len(spared)
    if total:
        whys = list(dict.fromkeys(str(s.get("why") or "") for s in spared if s.get("why")))
        which = "It" if len(lines) <= 1 and total == 1 else "All of it" if total >= len(lines) and not (spared and not lines) else f"{total} of these"
        if spared and not lines:        # nothing above says what it was: the gate's own few words for the act do
            out.append(_and([str(s.get("what") or "something").rstrip(".") for s in spared]) + ".")
            which = "It" if total == 1 else "All of it"
        out.append(f"{which} ran without asking" + (f", {_and(whys)}" if whys else "") + ".")
        hows = list(dict.fromkeys(str(s.get("how")) for s in spared if s.get("how")))[:2]
        if hows:
            out.append("To undo: " + "; ".join(h[:1].lower() + h[1:] for h in hows) + " (the assistant's own suggestion).")
        if any(s.get("failed") for s in spared):
            out.append("It reported a failure." if total == 1 else "One of these reported a failure.")
    return " ".join(out)


def inputs(args: dict[str, Any], name: str = "", note: bool = True) -> str:
    """The inputs of an action as lines to read: what a person can judge. Identifiers and a service's code words are left
    out and counted when the thing has a name (its own, or `name` given by the caller); with no name they are all that
    says which thing it is, and are shown last, labelled."""
    lines, ids, settings = [], [], 0
    has_name = bool(name or named(args))
    for key, value in (args or {}).items():
        label = words(key)
        label = label[:1].upper() + label[1:]
        if _is_id(key, value):
            ids.append(f"{words(key)} {str(value).strip()}")
        elif _is_setting(key, value):
            settings += 1
        elif _is_table(value):
            lines.append(f"{label} ({len(value)} {'row' if len(value) == 1 else 'rows'}):")
            lines += [f"{n}. " + " | ".join(_cell(c) for c in row) for n, row in enumerate(value, 1)]
        elif _is_records(value):
            lines.append(f"{label} ({len(value)}):")
            lines += [f"{n}. {_inline(item)}" for n, item in enumerate(value, 1)]
        elif isinstance(value, dict) and value:
            lines.append(f"{label}:")
            lines += [f"   {words(k)}: {_cell(x)}" for k, x in value.items()]
        else:
            lines.append(f"{label}: {_cell(value)}")
    if ids and not has_name:
        lines.append("(Shown because nothing else here names the thing: its internal " + ("ids, " if len(ids) > 1 else "id, ") + "; ".join(ids) + ")")
        ids = []
    left = ([f"{len(ids)} internal id{'s' if len(ids) != 1 else ''}"] if ids else []) + ([f"{settings} technical setting{'s' if settings != 1 else ''}"] if settings else [])
    if not note:            # one of many in a list: the caller says once what is not shown
        return "\n".join(lines)
    if left and lines:
        lines.append(f"({' and '.join(left)} not shown.)")
    return "\n".join(lines) if lines else "(no inputs)" if not left else f"({' and '.join(left)}, and nothing else.)"
