"""Direct Google Calendar REST action dispatch."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote as urlquote

from ...apps import AppError
from .catalog import CALENDAR_BASE, _calendar_time_obj, _format_attendees, _normalize_rfc3339


def dispatch_calendar(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    if slug == "GOOGLECALENDAR_LIST_CALENDARS":
        return backend._req("GET", f"{CALENDAR_BASE}/users/me/calendarList", tok)

    if slug == "GOOGLECALENDAR_EVENTS_LIST":
        cal_id = urlquote(str(args.get("calendarId") or args.get("calendar_id") or "primary"), safe="")
        alias_map = (
            ("timeMin", ("timeMin", "time_min")),
            ("timeMax", ("timeMax", "time_max")),
            ("singleEvents", ("singleEvents", "single_events")),
            ("orderBy", ("orderBy", "order_by")),
            ("maxResults", ("maxResults", "max_results")),
            ("q", ("q",)),
            ("showDeleted", ("showDeleted", "show_deleted")),
            ("updatedMin", ("updatedMin", "updated_min")),
            ("pageToken", ("pageToken", "page_token")),
        )
        params: dict[str, Any] = {}
        for target_key, candidates in alias_map:
            for cand in candidates:
                if cand in args and args[cand] is not None:
                    val = args[cand]
                    if isinstance(val, bool) and target_key in ("singleEvents", "showDeleted"):
                        val = "true" if val else "false"
                    params[target_key] = val
                    break
        return backend._req("GET", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, params=params)

    if slug == "GOOGLECALENDAR_CREATE_EVENT":
        cal_id = urlquote(str(args.pop("calendarId", None) or args.pop("calendar_id", None) or "primary"), safe="")
        send_updates = args.pop("sendUpdates", None) or args.pop("send_updates", None)
        meet_room = bool(args.pop("create_meeting_room", False))
        tz = str(args.pop("timezone", None) or "").strip() or None
        start_dt_raw = args.pop("start_datetime", None)
        dur_h = int(args.pop("event_duration_hour", 0) or 0)
        dur_m = int(args.pop("event_duration_minutes", 0) or 0)
        if "start" not in args and start_dt_raw is not None:
            s_str = str(start_dt_raw).strip()
            args["start"] = _calendar_time_obj(s_str, tz)
            if "end" not in args:
                try:
                    parsed_s = datetime.fromisoformat(s_str.replace("Z", "+00:00"))
                    e_dt = parsed_s + timedelta(hours=dur_h, minutes=dur_m)
                    e_str = e_dt.isoformat()
                except ValueError:
                    e_str = s_str
                args["end"] = _calendar_time_obj(e_str, tz)
        if "attendees" in args:
            args["attendees"] = _format_attendees(args["attendees"])
        params_c: dict[str, Any] = {}
        if send_updates:
            params_c["sendUpdates"] = str(send_updates)
        if meet_room and "conferenceData" not in args:
            args["conferenceData"] = {
                "createRequest": {
                    "requestId": secrets.token_hex(8),
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            }
            params_c["conferenceDataVersion"] = "1"
        return backend._req("POST", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, params=params_c or None, json=args)

    if slug == "GOOGLECALENDAR_PATCH_EVENT":
        cal_id = urlquote(str(args.pop("calendarId", None) or args.pop("calendar_id", None) or "primary"), safe="")
        eid = urlquote(str(args.pop("eventId", None) or args.pop("event_id", "")).strip(), safe="")
        send_updates = args.pop("sendUpdates", None) or args.pop("send_updates", None)
        tz = str(args.pop("timezone", None) or "").strip() or None
        start_time = args.pop("start_time", None)
        end_time = args.pop("end_time", None)
        if start_time is not None and "start" not in args:
            args["start"] = _calendar_time_obj(str(start_time).strip(), tz)
        if end_time is not None and "end" not in args:
            args["end"] = _calendar_time_obj(str(end_time).strip(), tz)
        if "attendees" in args:
            args["attendees"] = _format_attendees(args["attendees"])
        params_p = {"sendUpdates": str(send_updates)} if send_updates else None
        return backend._req("PATCH", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok, params=params_p, json=args)

    if slug == "GOOGLECALENDAR_DELETE_EVENT":
        cal_id = urlquote(str(args.get("calendarId") or args.get("calendar_id") or "primary"), safe="")
        eid = urlquote(str(args.get("eventId") or args.get("event_id") or "").strip(), safe="")
        send_updates = args.get("sendUpdates") or args.get("send_updates")
        params_d = {"sendUpdates": str(send_updates)} if send_updates else None
        return backend._req("DELETE", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok, params=params_d)

    if slug == "GOOGLECALENDAR_FREE_BUSY_QUERY":
        body = dict(args)
        if "timeMin" not in body and "time_min" in body:
            body["timeMin"] = body.pop("time_min")
        if "timeMax" not in body and "time_max" in body:
            body["timeMax"] = body.pop("time_max")
        if body.get("timeMin"):
            body["timeMin"] = _normalize_rfc3339(body["timeMin"])
        if body.get("timeMax"):
            body["timeMax"] = _normalize_rfc3339(body["timeMax"])
        return backend._req("POST", f"{CALENDAR_BASE}/freeBusy", tok, json=body)

    raise AppError(f"Unsupported direct Google action: {slug}")
