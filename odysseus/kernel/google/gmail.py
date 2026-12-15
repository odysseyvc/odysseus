"""Direct Gmail REST action dispatch helpers."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from typing import Any

from ...apps import AppError
from .catalog import GMAIL_BASE, _join_addrs, _normalize_gmail_message


def populate_reply_headers(backend: Any, msg: EmailMessage, tid: str, subject: str, tok: str) -> str:
    try:
        thread = backend._req(
            "GET",
            f"{GMAIL_BASE}/threads/{tid}",
            tok,
            params=[
                ("format", "metadata"),
                ("metadataHeaders", "Subject"),
                ("metadataHeaders", "Message-ID"),
                ("metadataHeaders", "References"),
            ],
        )
        tmsgs = [m for m in (thread.get("messages") or []) if isinstance(m, dict)]
        if not tmsgs:
            return subject
        last_hdrs = {
            str(h.get("name") or "").lower(): str(h.get("value") or "")
            for h in ((tmsgs[-1].get("payload") or {}).get("headers") or [])
            if isinstance(h, dict)
        }
        orig_subj = last_hdrs.get("subject", "").strip()
        if not subject and orig_subj:
            subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
        last_mid = last_hdrs.get("message-id", "").strip()
        if last_mid:
            msg["In-Reply-To"] = last_mid
            refs = last_hdrs.get("references", "").strip()
            msg["References"] = f"{refs} {last_mid}".strip() if refs else last_mid
    except Exception:
        pass
    return subject


def send_or_draft_gmail(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    msg = EmailMessage()
    to_str = _join_addrs(args.get("recipient_email") or args.get("to"), args.get("extra_recipients"))
    if to_str:
        msg["To"] = to_str
    cc_str = _join_addrs(args.get("cc"))
    if cc_str:
        msg["Cc"] = cc_str
    bcc_str = _join_addrs(args.get("bcc"))
    if bcc_str:
        msg["Bcc"] = bcc_str

    subject = str(args.get("subject") or "").strip()
    tid = str(args.get("thread_id") or args.get("threadId") or "").strip()
    if tid and slug == "GMAIL_REPLY_TO_THREAD":
        subject = populate_reply_headers(backend, msg, tid, subject, tok)
    if subject:
        msg["Subject"] = subject

    body = str(args.get("body") or args.get("message_body") or "")
    if args.get("is_html"):
        msg.set_content(body, subtype="html")
    else:
        msg.set_content(body)
    raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    payload: dict[str, Any] = {"raw": raw_b64}
    if tid:
        payload["threadId"] = tid
    if slug == "GMAIL_CREATE_EMAIL_DRAFT":
        return backend._req("POST", f"{GMAIL_BASE}/drafts", tok, json={"message": payload})
    return backend._req("POST", f"{GMAIL_BASE}/messages/send", tok, json=payload)


def dispatch_gmail(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    if slug == "GMAIL_GET_PROFILE":
        return backend._req("GET", f"{GMAIL_BASE}/profile", tok)

    if slug == "GMAIL_FETCH_EMAILS":
        params: dict[str, Any] = {"maxResults": int(args.get("max_results") or 20)}
        if args.get("query"):
            params["q"] = str(args["query"])
        if args.get("page_token"):
            params["pageToken"] = str(args["page_token"])
        listing = backend._req("GET", f"{GMAIL_BASE}/messages", tok, params=params)
        mids = [str(item.get("id") or "") for item in (listing.get("messages") or [])[:40] if item.get("id")]
        want_full = bool(args.get("verbose"))
        fmt = "full" if want_full else "metadata"
        msgs: list[dict[str, Any]] = []
        if mids:
            backend._http()
            with ThreadPoolExecutor(max_workers=min(8, len(mids))) as pool:
                raw_msgs = list(pool.map(lambda mid: backend._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": fmt}), mids))
            msgs = [_normalize_gmail_message(raw, full=want_full) for raw in raw_msgs]
        return {"messages": msgs, "nextPageToken": listing.get("nextPageToken", "")}

    if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
        mid = str(args.get("message_id") or "").strip()
        raw = backend._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": str(args.get("format") or "full")})
        return _normalize_gmail_message(raw, full=True)

    if slug == "GMAIL_FETCH_MESSAGE_BY_THREAD_ID":
        tid = str(args.get("thread_id") or args.get("threadId") or "").strip()
        if not tid:
            raise AppError("GMAIL_FETCH_MESSAGE_BY_THREAD_ID requires thread_id.")
        raw_thread = backend._req("GET", f"{GMAIL_BASE}/threads/{tid}", tok, params={"format": str(args.get("format") or "full")})
        normalized = [_normalize_gmail_message(m, full=True) for m in (raw_thread.get("messages") or []) if isinstance(m, dict)]
        return {"id": str(raw_thread.get("id") or tid), "threadId": str(raw_thread.get("id") or tid), "messages": normalized}

    if slug in ("GMAIL_SEND_EMAIL", "GMAIL_REPLY_TO_THREAD", "GMAIL_CREATE_EMAIL_DRAFT"):
        return send_or_draft_gmail(backend, slug, args, tok)

    if slug in ("GMAIL_MODIFY_MESSAGE_LABELS", "GMAIL_ADD_LABEL_TO_EMAIL"):
        mid = str(args.get("message_id") or "").strip()
        body = {
            "addLabelIds": list(args.get("add_label_ids") or []),
            "removeLabelIds": list(args.get("remove_label_ids") or []),
        }
        return backend._req("POST", f"{GMAIL_BASE}/messages/{mid}/modify", tok, json=body)

    if slug == "GMAIL_GET_ATTACHMENT":
        mid = str(args.get("message_id") or "").strip()
        aid = str(args.get("attachment_id") or "").strip()
        return backend._req("GET", f"{GMAIL_BASE}/messages/{mid}/attachments/{aid}", tok)

    raise AppError(f"Unsupported direct Google action: {slug}")
