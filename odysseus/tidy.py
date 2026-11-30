"""Clearing out the inbox: what the owner is shown before many messages are archived, and what a message offers for
unsubscribing. The tools themselves are in apps.py, with the other mail tools; this file is the parts of them that
touch no account and so can be read and tested by themselves.

  archiving many   "Archive old promotions" is hundreds of messages. One question each is no safeguard, and none at all
                   is too few for something the model chose from a search it wrote. So there is one question, written
                   here from what the search really matches at the moment of asking: how many, from when to when, who
                   most of them are from, and the search itself. The owner approves that, and code archives that.
                   Archiving only takes a message out of the inbox. Nothing here deletes, and nothing here can.
  unsubscribing    A mailing list says how to leave it in a header of each message. That header is read and handed
                   over, and nothing more: the program sends nothing and opens nothing. The address in it was written
                   by a stranger, so the web one is for the owner to open, and the email one is an ordinary send that
                   the owner is asked about like any other.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

ARCHIVE_MOST = 500          # messages one approval covers
SENDERS_SHOWN = 5
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_TARGET = re.compile(r"<\s*([^<>\s]+)\s*>")


def message_id(m: dict[str, Any]) -> str:
    return str(m.get("messageId") or m.get("message_id") or m.get("id") or "").strip()


def sender_of(m: dict[str, Any]) -> str:
    """The address a message came from, lower case, or what stands in its place when there is none to be found."""
    said = " ".join(str(m.get("sender") or m.get("from") or "").split())
    found = _ADDRESS.search(said)
    return found.group(0).lower() if found else (said[:60] or "(no sender given)")


def when_of(m: dict[str, Any]) -> datetime | None:
    raw = m.get("messageTimestamp") or m.get("date") or m.get("internalDate")
    if raw in (None, ""):
        return None
    try:
        if isinstance(raw, (int, float)) or str(raw).strip().isdigit():
            return datetime.fromtimestamp(int(raw) / 1000, timezone.utc)       # the mail service's own count, in thousandths of a second
        at = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _day(at: datetime) -> str:
    return f"{at.day} {at.strftime('%b %Y')}"


def archive_question(query: str, messages: list[dict[str, Any]], more: bool, account: str = "") -> str:
    """What the owner is asked before the messages a search matches are archived. Every figure in it is counted here."""
    n = len(messages)
    dates = sorted(d for d in (when_of(m) for m in messages) if d is not None)
    senders = Counter(sender_of(m) for m in messages)
    top = sorted(senders.items(), key=lambda s: (-s[1], s[0]))[:SENDERS_SHOWN]      # equal counts in the order of their names, so the same mailbox is always shown the same way
    lines = [f"Archive {'this message' if n == 1 else f'these {n} messages'}?", ""]
    if more:
        lines.append(f"More than {n} messages in your inbox match this search. One approval covers the {n} newest of them and no more:")
    else:
        lines.append(f"{n} message{'s' if n != 1 else ''} in your inbox match{'es' if n == 1 else ''} this search:")
    lines += [query, ""]
    if account:
        lines.append(f"Account: {account}")
    if dates:
        lines.append(f"Oldest: {_day(dates[0])}. Newest: {_day(dates[-1])}.")
    lines.append("Most are from:" if len(senders) > 1 else "From:")
    lines += [f"  {who[:80]} ({count})" for who, count in top]
    if len(senders) > len(top):
        rest = len(senders) - len(top)
        lines.append(f"  and {rest} other sender{'s' if rest != 1 else ''}")
    lines += ["", "Archiving takes them out of the inbox. Nothing is deleted: each one stays in All Mail and can still be searched for."]
    return "\n".join(lines)


def _header(m: dict[str, Any], name: str) -> str:
    """One header of a message, wherever the mail service put the headers, or "" when it is not there."""
    want = name.lower()
    places = [m.get("headers"), (m.get("payload") or {}).get("headers") if isinstance(m.get("payload"), dict) else None]
    for held in places:
        if isinstance(held, dict):
            for k, v in held.items():
                if str(k).lower() == want and v:
                    return str(v)
        elif isinstance(held, list):
            for h in held:
                if isinstance(h, dict) and str(h.get("name") or "").lower() == want and h.get("value"):
                    return str(h["value"])
    for k, v in m.items():      # some shapes lift a header to the top, spelt their own way
        if re.sub(r"[^a-z]", "", str(k).lower()) == re.sub(r"[^a-z]", "", want) and isinstance(v, str) and v:
            return v
    return ""


def has_headers(m: dict[str, Any]) -> bool:
    return bool(m.get("headers")) or (isinstance(m.get("payload"), dict) and bool(m["payload"].get("headers")))


def unsubscribe_targets(m: dict[str, Any]) -> dict[str, Any]:
    """What a message's own List-Unsubscribe header offers: {"mail": [(address, subject, body)], "web": [address], "one_click": bool}.

    Only an email address and a secure web address are taken. Anything else in the header is left out, not guessed at."""
    raw = _header(m, "List-Unsubscribe")
    targets = _TARGET.findall(raw) or [t.strip() for t in raw.split(",") if t.strip()]
    mail: list[tuple[str, str, str]] = []
    web: list[str] = []
    for t in targets[:6]:
        if t.lower().startswith("mailto:"):
            parts = urlsplit(t)
            address = unquote(parts.path).strip()
            asked = parse_qs(parts.query)
            if _ADDRESS.fullmatch(address) and not any(address == a for a, _, _ in mail):
                mail.append((address, " ".join((asked.get("subject") or [""])[0].split())[:120], " ".join((asked.get("body") or [""])[0].split())[:200]))
        elif t.lower().startswith("https://") and len(t) <= 2000 and not re.search(r"\s", t) and t not in web:
            web.append(t)
    return {"mail": mail, "web": web, "one_click": "one-click" in _header(m, "List-Unsubscribe-Post").lower()}
