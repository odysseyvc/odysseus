"""Mail, calendar, and schema formatting, validation, and approval question builders."""
from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

from .composio_backend import AppError, MAIL_PART, hide_secrets

_MSG_SIGNAL_KEYS = ("subject", "sender", "from", "messageText", "message_text", "body", "text", "snippet", "preview")


def _unwrap(data: Any) -> Any:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return data
    while isinstance(data, dict) and set(data) <= {"data", "successful", "error"} and "data" in data:
        data = data["data"]
    return data


def _first(d: dict, *keys: str, default: str = "") -> Any:
    for k in keys:
        if d.get(k) not in (None, "", [], {}):
            return d[k]
    return default


def _clip(text: Any, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _extract_items(data: Any) -> list[dict[str, Any]]:
    raw = _unwrap(data)
    if isinstance(raw, list):
        return [m for m in raw if isinstance(m, dict)]
    if isinstance(raw, dict):
        key = next((k for k in ("messages", "emails") if k in raw), None)
        if key is not None:
            return [m for m in (raw[key] or []) if isinstance(m, dict)]
        if isinstance(raw.get("thread"), dict):
            sub = _first(raw["thread"], "messages", "emails", default=None)
            if isinstance(sub, list):
                return [m for m in sub if isinstance(m, dict)]
        return [raw] if any(k in raw for k in _MSG_SIGNAL_KEYS) else []
    return []


def _msg_sort_key(m: dict[str, Any]) -> tuple[float, int]:
    raw_ms = m.get("internalDate")
    if raw_ms is not None and str(raw_ms).isdigit():
        return (float(raw_ms) / 1000.0, 0)
    raw_dt = str(m.get("messageTimestamp") or m.get("date") or "").strip()
    if raw_dt:
        try:
            return (datetime.fromisoformat(raw_dt.replace("Z", "+00:00")).timestamp(), 0)
        except ValueError:
            pass
        try:
            return (parsedate_to_datetime(raw_dt).timestamp(), 0)
        except Exception:
            pass
    return (0.0, 1)


def _format_one(m: dict[str, Any], *, full: bool = False, header_prefix: str = "") -> str:
    preview = m.get("preview")
    body = _first(m, "messageText", "message_text", "body", "text", "snippet",
                  default=(preview.get("body", "") if isinstance(preview, dict) else preview or ""))
    head = (
        header_prefix
        + f"id: {_first(m, 'messageId', 'message_id', 'id')}  thread: {_first(m, 'threadId', 'thread_id')}\n"
        + f"From: {_clip(_first(m, 'sender', 'from'), 160)}\nTo: {_clip(_first(m, 'to', 'recipient'), 160)}\n"
        + f"Date: {_first(m, 'messageTimestamp', 'date', 'internalDate')}\nSubject: {hide_secrets(_clip(_first(m, 'subject'), 200))}"
    )
    text = hide_secrets(str(body)) if full else hide_secrets(_clip(body, 300))
    files = [
        f"{_clip(a.get('filename'), 80)} ({a.get('mimeType') or 'unknown type'})"
        for a in (m.get("attachmentList") or [])
        if isinstance(a, dict) and a.get("filename")
    ]
    if files:
        head += "\nAttachments: " + "; ".join(files[:8]) + (f"; and {len(files) - 8} more" if len(files) > 8 else "")
    return head + ("\n\n" + text if text else "")


def format_thread(msgs: list[dict[str, Any]], part: int = 1) -> str:
    ordered = [m for m in msgs if isinstance(m, dict)]
    if not ordered:
        return "No messages."
    total = len(ordered)
    combined = "\n\n---\n\n".join(
        _format_one(m, full=True, header_prefix=(f"[Message {idx} of {total}]\n" if total > 1 else ""))
        for idx, m in enumerate(ordered, 1)
    )
    parts = max(1, -(-len(combined) // MAIL_PART))
    at = min(max(1, int(part or 1)), parts)
    chunk = combined[(at - 1) * MAIL_PART: at * MAIL_PART]
    if parts > 1:
        kind_noun = "thread" if total > 1 else "message"
        chunk += (
            f"\n\n[This is part {at} of {parts} of this {kind_noun}. "
            + (
                f"Read on with mail_read and part={at + 1}. Nothing after this point has been read yet: do not answer as if it had."
                if at < parts else "This is the last part."
            )
            + "]"
        )
    return chunk


def _relaxed_mail_query(query: str) -> str:
    q = " ".join(str(query or "").split())
    if len(q) <= 1 or "category:" in q.lower():
        return q
    relaxed = re.sub(r'(\b\w+):"([^"]+)"', r"\1:(\2)", q).replace('"', "").strip()
    low = relaxed.lower()
    if "in:" not in low and "label:" not in low:
        relaxed = f"{relaxed} in:anywhere".strip()
    return relaxed


def format_messages(data: Any, full: bool = False, part: int = 1) -> str:
    data = _unwrap(data)
    if isinstance(data, list):
        msgs = data
    elif isinstance(data, dict):
        key = next((k for k in ("messages", "emails") if k in data), None)
        msgs = (data[key] or []) if key else [data]
    else:
        msgs = []
    if not msgs:
        return "No messages."
    blocks = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        preview = m.get("preview")
        body = _first(m, "messageText", "message_text", "body", "text", "snippet",
                      default=(preview.get("body", "") if isinstance(preview, dict) else preview or ""))
        head = (
            f"id: {_first(m, 'messageId', 'message_id', 'id')}  thread: {_first(m, 'threadId', 'thread_id')}\n"
            + f"From: {_clip(_first(m, 'sender', 'from'), 160)}\nTo: {_clip(_first(m, 'to', 'recipient'), 160)}\n"
            + f"Date: {_first(m, 'messageTimestamp', 'date', 'internalDate')}\nSubject: {hide_secrets(_clip(_first(m, 'subject'), 200))}"
        )
        text = hide_secrets(str(body)) if full else hide_secrets(_clip(body, 300))
        files = [
            f"{_clip(a.get('filename'), 80)} ({a.get('mimeType') or 'unknown type'})"
            for a in (m.get("attachmentList") or [])
            if isinstance(a, dict) and a.get("filename")
        ]
        if files:
            head += "\nAttachments: " + "; ".join(files[:8]) + (f"; and {len(files) - 8} more" if len(files) > 8 else "")
        if full and text:
            parts = max(1, -(-len(text) // MAIL_PART))
            at = min(max(1, int(part or 1)), parts)
            text = text[(at - 1) * MAIL_PART: at * MAIL_PART]
            if parts > 1:
                text += (
                    f"\n\n[This is part {at} of {parts} of this message. "
                    + (
                        f"Read on with mail_read and part={at + 1}. Nothing after this point has been read yet: do not answer as if it had."
                        if at < parts else "This is the last part."
                    )
                    + "]"
                )
        blocks.append(head + ("\n\n" + text if text else ""))
    return "\n\n---\n\n".join(blocks) or "No messages."


def format_events(data: Any) -> str:
    data = _unwrap(data)
    items = data if isinstance(data, list) else _first(data, "items", "events", default=[]) if isinstance(data, dict) else []
    if not items:
        return "No events."
    lines = []
    for e in items:
        if not isinstance(e, dict):
            continue
        start, end = e.get("start") or {}, e.get("end") or {}
        s = start.get("dateTime") or start.get("date") or "" if isinstance(start, dict) else start
        en = end.get("dateTime") or end.get("date") or "" if isinstance(end, dict) else end
        who = ", ".join(a.get("email", "") for a in e.get("attendees") or [] if isinstance(a, dict))[:200]
        line = f"{s} to {en}: {_clip(e.get('summary') or '(no title)', 150)}"
        if e.get("location"):
            line += f" @ {_clip(e['location'], 80)}"
        if who:
            line += f" (with {who})"
        org = e.get("organizer") or e.get("creator") or {}
        if isinstance(org, dict) and (org.get("email") or org.get("displayName") or org.get("self")):
            if org.get("self"):
                line += " [by you]"
            else:
                by = _clip(org.get("displayName") or org.get("email"), 80)
                line += f" [by {by}]"
        my_rsvp = next(
            (str(a.get("responseStatus") or "").strip() for a in (e.get("attendees") or [])
             if isinstance(a, dict) and a.get("self") and a.get("responseStatus")),
            "",
        )
        if my_rsvp:
            line += f" [RSVP: {my_rsvp}]"
        if e.get("id"):
            line += f"  [id: {e['id']}]"
        lines.append(hide_secrets(line))
    return "\n".join(lines) or "No events."


def parse_busy(data: Any) -> list[tuple[datetime, datetime]]:
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    out: list[tuple[datetime, datetime]] = []
    for cal in ((data or {}).get("calendars") or {}).values() if isinstance(data, dict) else ():
        for b in (cal or {}).get("busy") or []:
            try:
                s, e = (datetime.fromisoformat(re.sub(r"Z$", "+00:00", str(b[k]))) for k in ("start", "end"))
            except (KeyError, ValueError, TypeError):
                continue
            out.append((s if s.tzinfo else s.replace(tzinfo=timezone.utc), e if e.tzinfo else e.replace(tzinfo=timezone.utc)))
    return out


def within_bounds(inputs: Any, schema: Any) -> tuple[Any, list[str]]:
    props = (schema or {}).get("properties") if isinstance(schema, dict) else None
    if not isinstance(inputs, dict) or not isinstance(props, dict):
        return inputs, []
    out, changed = dict(inputs), []
    for key, value in inputs.items():
        spec = props.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isinstance(spec, dict):
            continue
        low, high = spec.get("minimum"), spec.get("maximum")
        if isinstance(high, (int, float)) and value > high:
            out[key] = high
            changed.append(f"{key} {value} to {high}")
        elif isinstance(low, (int, float)) and value < low:
            out[key] = low
            changed.append(f"{key} {value} to {low}")
    return out, changed


def same_tool(name: str, names: Any) -> str:
    plain = re.sub(r"[-_\s]+", "", str(name).lower())
    hits = [n for n in names if re.sub(r"[-_\s]+", "", str(n).lower()) == plain]
    return hits[0] if len(hits) == 1 else ""


def near_tools(name: str, names: Any, most: int = 4) -> str:
    names, low = list(names), str(name).lower()
    stem = re.sub(r"[-_\s]+", "", low)
    hits = [n for n in names if stem and (stem in re.sub(r"[-_\s]+", "", n.lower()) or re.sub(r"[-_\s]+", "", n.lower()) in stem)]
    hits += [n for n in difflib.get_close_matches(low, names, n=most, cutoff=0.6) if n not in hits]
    return f" The closest names are: {', '.join(hits[:most])}." if hits else ""


def _emails(value: Any) -> list[str]:
    if not value:
        return []
    items = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value))
    out = [str(v).strip() for v in items if str(v).strip()]
    for v in out:
        if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", v):
            raise AppError(f"'{v}' is not an email address.")
    return out


def describe_send(args: dict[str, Any]) -> str:
    to = _emails(args.get("to"))
    if not to:
        raise AppError("An email needs at least one recipient in `to`.")
    cc = _emails(args.get("cc"))
    body = str(args.get("body", "")).strip()
    if not body and not str(args.get("subject", "")).strip():
        raise AppError("An email needs a subject or a body.")
    acct = " ".join(str(args.get("account") or "").split())[:60]
    return (
        f"Send this email from your {acct + ' ' if acct else ''}account?\n\nTo: {', '.join(to)}\n"
        + (f"Cc: {', '.join(cc)}\n" if cc else "")
        + f"Subject: {str(args.get('subject', '')).strip() or '(none)'}\n\n{body}"
    )


def describe_reply(args: dict[str, Any]) -> str:
    to = _emails(args.get("to"))
    if not to or not str(args.get("thread_id", "")).strip():
        raise AppError("A reply needs `thread_id` and the address it goes to in `to`.")
    body = str(args.get("body", "")).strip()
    if not body:
        raise AppError("A reply needs a body.")
    return f"Send this reply from your account?\n\nTo: {', '.join(to)}\nIn the thread: {args['thread_id']}\n\n{body}"


def _event_times(args: dict[str, Any], now: Callable[[], datetime]) -> tuple[datetime, int]:
    try:
        start = datetime.fromisoformat(str(args.get("start", "")).strip())
    except ValueError as e:
        raise AppError("`start` must be a local date and time like 2026-11-18T12:30.") from e
    if start.tzinfo is not None:
        raise AppError("Give `start` as local time with no zone.")
    if start < now() - timedelta(minutes=1):
        raise AppError("That start time is in the past.")
    minutes = int(args.get("duration_minutes") or 60)
    if not 5 <= minutes <= 24 * 60:
        raise AppError("duration_minutes must be between 5 and 1440.")
    return start, minutes


def describe_event(args: dict[str, Any], now: Callable[[], datetime] = datetime.now) -> str:
    start, minutes = _event_times(args, now)
    guests = _emails(args.get("attendees"))
    title = str(args.get("title", "")).strip()
    if not title:
        raise AppError("An event needs a title.")
    end = start + timedelta(minutes=minutes)
    text = (
        f"Create this event and email an invitation to each guest?\n\nGuests: {', '.join(guests)}\n"
        f"Title: {title}\nWhen: {start:%a %d %b %Y, %H:%M} to {end:%H:%M}"
    )
    if str(args.get("description", "")).strip():
        text += f"\n\n{str(args['description']).strip()}"
    return text


def _planned_change(args: dict[str, Any], now: Callable[[], datetime], apps: Any) -> tuple[dict[str, Any], str, datetime, int]:
    event = apps.event(str(args.get("event_id", "")).strip()) if apps is not None else None
    if event is None:
        raise AppError("That event id is not one calendar_list has returned. List the calendar for that day first, then use the id shown.")
    if event["start"] is None:
        raise AppError("All-day events cannot be changed yet.")
    old_minutes = int((event["end"] - event["start"]).total_seconds() // 60)
    title = str(args.get("title") or "").strip() or event["title"]
    start = event["start"]
    if str(args.get("start") or "").strip():
        start, _ = _event_times({"start": args["start"]}, now)
    minutes = int(args.get("duration_minutes") or old_minutes)
    if not 5 <= minutes <= 24 * 60:
        raise AppError("duration_minutes must be between 5 and 1440.")
    if (title, start, minutes) == (event["title"], event["start"], old_minutes):
        raise AppError("Nothing would change: give a new start, a new length or a new title.")
    return event, title, start, minutes


def describe_change(args: dict[str, Any], now: Callable[[], datetime] = datetime.now, apps: Any = None) -> str:
    event, title, start, minutes = _planned_change(args, now, apps)
    end = start + timedelta(minutes=minutes)
    text = (
        f"Change this event and email the change to its guests?\n\nGuests: {', '.join(event['guests'])}\n"
        f"Event: {event['title']}\nNow: {event['start']:%a %d %b %Y, %H:%M} to {event['end']:%H:%M}\n"
        f"New: {start:%a %d %b %Y, %H:%M} to {end:%H:%M}"
    )
    return text + (f"\nNew title: {title}" if title != event["title"] else "")


def describe_delete(args: dict[str, Any], apps: Any = None) -> str:
    event = apps.event(str(args.get("event_id", "")).strip()) if apps is not None else None
    if event is None:
        raise AppError("That event id is not one calendar_list has returned. List the calendar for that day first, then use the id shown.")
    when = f"{event['start']:%a %d %b %Y, %H:%M} to {event['end']:%H:%M}" if event["start"] else "all day"
    text = f"Delete this event from your calendar?\n\nEvent: {event['title']}\nWhen: {when}"
    return text + (f"\nGuests who will be told it is cancelled: {', '.join(event['guests'])}" if event["guests"] else "")


def compact_inputs(schema: Any) -> str:
    props = (schema or {}).get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return "(no inputs)"
    required = set((schema or {}).get("required") or [])

    def kind(v: dict[str, Any]) -> str:
        t = v.get("type") or "|".join(sorted({str(x.get("type")) for x in v.get("anyOf") or [] if isinstance(x, dict) and x.get("type")})) or "any"
        return "|".join(map(str, t)) if isinstance(t, list) else str(t)

    parts = []
    for name, v in props.items():
        if not isinstance(v, dict):
            continue
        bit = f"{name}{'*' if name in required else ''}: {kind(v)}"
        if v.get("enum"):
            bit += " one of " + "/".join(map(str, v["enum"][:14]))
        if isinstance(v.get("items"), dict):
            bit += f" of {kind(v['items'])}"
        inner = v.get("properties")
        if isinstance(inner, dict) and inner:
            bit += " {" + ", ".join(
                f"{k}" + (" one of " + "/".join(map(str, x["enum"][:12])) if isinstance(x, dict) and x.get("enum") else "")
                for k, x in list(inner.items())[:8]
            ) + "}"
        if "maximum" in v:
            bit += f", at most {v['maximum']}"
        said = " ".join(str(v.get("description") or "").split())
        if said:
            bit += f" ({said[:110]})"
        parts.append(bit)
    return "; ".join(parts)
