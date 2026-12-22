"""WhatsApp by a second route: through Vobiz, a telephony company that sells WhatsApp numbers and its own interface to
them, in place of this program speaking to Meta itself (whatsapp.py).

The owner chose it to get a number without buying and registering one. The WhatsApp account is still the owner's own
at Meta; Vobiz holds a token for it, receives Meta's deliveries and passes them on, and sends on the program's behalf.
So one more company carries every message on this route and keeps a readable copy. It is off unless its five settings
are present, and ODYSSEUS_VOBIZ=off switches it off without removing them. The direct route is untouched and both can
be on at once, each for its own number.

What is the same as the direct route, because it is the same code: Vobiz wraps Meta's own delivery in an envelope and
passes it on unchanged, so everything after the door (only the owner's number, once only, nothing acted on late,
files and voice notes handed over) is whatsapp.py's `_handle`.

What differs, and is all this file holds:

  the signature   Vobiz signs each delivery with a secret this program chose when it registered its address:
                  HMAC-SHA256 of the exact bytes, in hex, with no prefix. There is no timestamp in it, so a recorded
                  delivery could be posted again; it would be the same message id, which is handled once, and after
                  ten minutes it is a late message, which is not acted on.
  the number      a delivery is read only if it is for the number this route was set up with.
  sending         Vobiz's own shape, to its own address, with the account's id and token in headers.
  no buttons      Vobiz documents no way to send a message with reply buttons. The owner asked not to be sent to
                  another app for these, so an approval question is asked here in words and answered by one exact
                  word, read by code and never by a model (typed.py states the exception and its limits). If the
                  owner's tap on a button does arrive (Meta's shape allows it), it is handled as on the direct route.
  the window      Vobiz itself refuses a free-form message when no conversation is open (the 24 hours). The refusal
                  is raised, so a reminder sent here falls back to Telegram as on the direct route.
  files           fetched from Vobiz by the id in the delivery, with the account's headers.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import re
from typing import Any, Awaitable, Callable

from .conversation import Conversation, split_message
from . import fmt
from .journal import Journal
from .ocr import MAX_BYTES
from .typed import WAIT_S, TypedAnswers, how
from .whatsapp import CAPTION_LIMIT, GRAPH, STALE_AFTER_S, TEXT_LIMIT, Http, WhatsApp, digits, file_kind, reports, sent_id, signature_ok, size_of

FILE_LIMIT = 16 * 1024 * 1024        # the largest file this route takes
OPENING_MOST = 120                   # characters of the message carried in the approved opening line
# The opening line itself, as it is submitted for approval (scripts/vobiz_template.py). {{1}} is the first words of the message.
TEMPLATE_NAME = "assistant_update"
TEMPLATE_BODY = "Your assistant has something for you: {{1}}\n\nThe full message follows. Reply here at any time."


def base(auth_id: str) -> str:
    return f"https://api.vobiz.ai/api/v1/Account/{auth_id}/WhatsApp"


def _sanitize_template_param(text: str, limit: int = OPENING_MOST) -> str:
    """Meta/Vobiz WhatsApp template text params disallow newlines, tabs, control chars, and >3 consecutive spaces."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    collapsed = " ".join(cleaned.split())
    if not collapsed:
        return "an update"
    if len(collapsed) > limit:
        return collapsed[: max(4, limit - 3)].rstrip() + "..."
    return collapsed


class VobizChat:
    """The owner's WhatsApp thread on the Vobiz number, as conversation.py sees it."""

    def __init__(self, http: Http, url: str, channel_id: str, to: str, journal: Journal, typed: TypedAnswers,
                 *, meta_http: Http | None = None, line_id: str = "", api_health: Any = None,
                 discover_template: Callable[[], Awaitable[str]] | None = None,
                 react_allowed: Callable[[], bool] | None = None,
                 on_react_denied: Callable[[], None] | None = None,
                 on_sent: Callable[[str, str, str], None] | None = None):
        self._http, self._url, self._channel, self._to, self._journal, self._typed = http, url, channel_id, to, journal, typed
        self._meta_http, self._line_id = meta_http, line_id
        self.api_health = api_health
        self._discover_template = discover_template
        self._react_allowed = react_allowed
        self._on_react_denied = on_react_denied
        self._on_sent = on_sent
        self.heard_id = ""
        self.who = ""       # the sender's name as WhatsApp gives it; used only when someone joins (people.py)
        self.channel = "whatsapp"
        self.route = "vobiz"
        self.template, self.template_lang, self.template_category = "", "en", "UTILITY"     # an approved opening line for writing after a day's silence, if the owner has one
        # Said once to a person who joins on this number, after the welcome: one more company carries what they send.
        self.welcome_more = "\n\nOne more thing about this number: messages on it pass through the telephone company that provides it, which can read them."

    @property
    def can_react(self) -> bool:
        """Whether this chat has Meta Graph API credentials and message/line IDs needed for native reactions and typing."""
        allowed = self._react_allowed() if self._react_allowed is not None else True
        return bool(allowed and self.heard_id and self._meta_http is not None and self._line_id)

    async def mark_typing(self) -> None:
        """Send Meta's native read receipt + typing indicator when direct Meta Graph access is available."""
        if not self.can_react:
            return
        try:
            status, data = await self._meta_http(
                "POST",
                f"{GRAPH}/{self._line_id}/messages",
                {
                    "messaging_product": "whatsapp",
                    "status": "read",
                    "message_id": self.heard_id,
                    "typing_indicator": {"type": "text"},
                },
            )
            if status in (400, 403) and self._is_react_permission_error(data):
                if self._on_react_denied is not None:
                    self._on_react_denied()
        except Exception:
            pass

    @staticmethod
    def _is_react_permission_error(data: Any) -> bool:
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict) and (err.get("code") == 10 or err.get("error_subcode") == 2593181):
            return True
        text = json.dumps(data).lower() if not isinstance(data, (bytes, str)) else str(data).lower()
        return "does not have permission" in text or "2593181" in text

    async def react(self, emoji: str) -> bool:
        """Put a native WhatsApp reaction on the incoming message via Meta's Graph API (Vobiz has no reaction endpoint)."""
        if not self.can_react:
            return False
        status, data = await self._meta_http(
            "POST",
            f"{GRAPH}/{self._line_id}/messages",
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": self._to,
                "type": "reaction",
                "reaction": {"message_id": self.heard_id, "emoji": emoji},
            },
        )
        if status < 300:
            if self.api_health is not None:
                self.api_health.report_ok("meta_whatsapp")
            self._journal.write("wa_out", route=self.route, type="reaction", chars=len(emoji), id=sent_id(data))
            return True
        if status in (400, 403) and self._is_react_permission_error(data):
            if self._on_react_denied is not None:
                self._on_react_denied()
            self._journal.write("vobiz", notice="react_permission_needed", status=status)
            return False
        detail = json.dumps(data)[:300] if not isinstance(data, (bytes, str)) else str(data)[:300]
        if self.api_health is not None:
            self.api_health.report_error("meta_whatsapp", detail, status_code=status)
        self._journal.write("error", where="vobiz.react", status=status, message=detail)
        return False

    async def _post(self, body: dict[str, Any], again: bool = True) -> None:
        status, data = await self._http("POST", self._url, {"channel_id": self._channel, "to": "+" + self._to, **body})
        if status < 300:
            if self.api_health is not None:
                self.api_health.report_ok("vobiz")
            mid = sent_id(data)
            self._journal.write("wa_out", route=self.route, type=str(body.get("type", ""))[:20], chars=size_of(body), id=mid)
            if mid and body.get("type") == "text" and self._on_sent is not None:
                txt = str((body.get("text") or {}).get("body") or "")
                if txt:
                    self._on_sent(mid, self._to, txt)
            return
        error = data.get("error") if isinstance(data, dict) else data
        said = json.dumps(error) if isinstance(error, dict) else str(error)
        # WhatsApp lets a business write freely only for a day after the person last wrote. After that, the one thing
        # that may be sent is a message approved in advance (a template), and sending one opens the day again. So a
        # reminder to someone who has been silent is sent as the approved line, carrying the first words of what is to
        # be said, and then the message itself. Without an approved template the refusal stands, as before.
        if again and "open conversation required" in said.lower() and body.get("type") != "template":
            if not self.template and self._discover_template is not None:
                found = await self._discover_template()
                if found:
                    self.template = found
            if self.template:
                raw_first = str((body.get("text") or {}).get("body") or (body.get("media") or {}).get("caption") or "a file for you")
                first = _sanitize_template_param(raw_first, OPENING_MOST)
                tpl_body: dict[str, Any] = {
                    "name": self.template,
                    "language": {"code": self.template_lang},
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": first}]}],
                }
                if self.template_category:
                    tpl_body["category"] = self.template_category
                opened, back = await self._http("POST", self._url, {"channel_id": self._channel, "to": "+" + self._to, "type": "template", "template": tpl_body})
                if opened == 400 and "category" in tpl_body:
                    tpl_no_cat = {k: v for k, v in tpl_body.items() if k != "category"}
                    opened2, back2 = await self._http("POST", self._url, {"channel_id": self._channel, "to": "+" + self._to, "type": "template", "template": tpl_no_cat})
                    if opened2 < 300 or opened2 != opened:
                        opened, back = opened2, back2
                detail = (json.dumps(back, ensure_ascii=False) if isinstance(back, (dict, list)) else str(back or ""))[:180]
                self._journal.write(
                    "wa_out", route=self.route, type="template", ok=opened < 300,
                    id=sent_id(back) if opened < 300 else "",
                    **({"error": detail} if opened >= 300 and detail else {}),
                )
                if opened < 300:
                    await self._post(body, again=False)
                    return
                said = f"the approved opening line was refused too ({opened})" + (f": {detail}" if detail else "")
        if self.api_health is not None:
            self.api_health.report_error("vobiz", said, status_code=status)
        # Most often: no conversation is open, which is the 24-hour window. Raised so the reply is not counted as delivered.
        self._journal.write("error", where="vobiz.send", status=status, message=said[:300])
        raise RuntimeError(f"the WhatsApp line refused the message ({status})")

    async def send(self, text: str) -> None:
        for part in split_message(text, TEXT_LIMIT):
            await self._post({"type": "text", "text": {"body": fmt.whatsapp(part) or part}})

    async def draft(self, draft_id: int, text: str) -> None:
        pass

    async def send_file(self, name: str, data: bytes | None = None, handle: str = "", kind: str = "document", caption: str = "") -> None:
        """A file the assistant made or kept, sent into this thread: handed over first, then named in a message, in this
        route's own shapes. Without the bytes there is nothing to send, and the caller falls back to its copy."""
        if not data:
            raise ValueError("no file to send")
        if len(data) > FILE_LIMIT:
            raise ValueError("the file is too large for this WhatsApp number (16 MB at most)")
        upload = getattr(self._http, "upload", None)
        if upload is None:
            raise RuntimeError("files cannot be sent on this route")
        sent_as, mime = file_kind(name, kind)
        status, got = await upload(self._url.replace("/Message/", "/Media/"), {"channel_id": self._channel}, name, data, mime)
        media_id = str(got.get("media_id") or "") if isinstance(got, dict) else ""
        if status >= 300 or not media_id:
            self._journal.write("error", where="vobiz.upload", status=status)
            raise RuntimeError(f"the WhatsApp line did not take the file ({status})")
        about = fmt.whatsapp(caption)[:CAPTION_LIMIT]
        await self._post({"type": sent_as, "media": {"id": media_id, **({"filename": name[:200]} if sent_as == "document" else {}),
                                                     **({"caption": about} if about else {})}})

    async def send_voice(self, data: bytes) -> None:
        """Send an OGG/Opus voice reply over Vobiz WhatsApp."""
        await self.send_file("reply.ogg", data=data, kind="audio")

    async def status(self, line: str) -> None:
        """A few fixed words on what is being done, sent once when a task turns out to need a step (conversation.py)."""
        await self.send(line)

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        # The question is sent whole, and how to answer it comes last. It counts as asked only once it has been sent.
        await self.send(text + "\n\n" + how(thread))
        self._typed.asked(approval_id, thread, text)


class Vobiz(WhatsApp):
    """Receives what Vobiz passes on, checks it, and hands the owner's messages to the conversation."""
    route = "vobiz"

    def __init__(self, conversation: Conversation, journal: Journal, http: Http, *, auth_id: str, channel_id: str, number: str,
                 owner_number: str, secret: str, owner_id: int, meta_http: Http | None = None, api_health: Any = None,
                 auto_template: bool = False, on_delivery_failed: Callable[[str], Awaitable[None]] | None = None, **more: Any):
        super().__init__(conversation, journal, http, phone_id="", owner_number=owner_number, app_secret=secret, verify_token="",
                         owner_id=owner_id, **more)
        self._base, self._channel, self._number = base(auth_id), channel_id, digits(number)
        self._meta_http = meta_http
        self.api_health = api_health
        self.auto_template = bool(auto_template)
        self.on_delivery_failed = on_delivery_failed
        self._sent_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._recent_fallbacks: OrderedDict[str, float] = OrderedDict()
        self._template_paused_until = 0.0
        self._template_checked_at = 0.0
        self._react_denied_until = 0.0
        self._wait_s = float(getattr(getattr(conversation, "_gate", None), "_timeout_s", WAIT_S) or WAIT_S)
        self._typed = TypedAnswers(self._clock, wait_s=self._wait_s)
        self.template, self.template_lang, self.template_category = "", "en", "UTILITY"     # set by the program from the owner's settings (ODYSSEUS_WA_TEMPLATE)
        self._typed_by = {self._owner: self._typed}       # each person's own waiting questions: one person's word never answers another's
        self.number = self._number
        self._line_id = ""          # Meta's id for the number, as the last delivery gave it; needed to fetch a file

    def _deny_react(self) -> None:
        self._react_denied_until = self._clock() + 3600.0

    async def _discover_template(self) -> str:
        """Look up an approved ``assistant_update`` template on the Vobiz channel when none is configured."""
        if self.template:
            return self.template
        if not self.auto_template:
            return ""
        now_t = self._clock()
        if self._template_checked_at and (now_t - self._template_checked_at) < 21600.0:
            return ""
        self._template_checked_at = now_t
        try:
            url = f"{self._base}/Channel/{self._channel}/Template/"
            await self._http("POST", url + "Sync/", None)
            status, body = await self._http("GET", url, None)
        except Exception:
            return ""
        if status >= 300 or not isinstance(body, dict):
            return ""
        for item in body.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("name") == TEMPLATE_NAME and str(item.get("status") or "").lower() == "approved":
                self.template = TEMPLATE_NAME
                self.template_lang = str(item.get("language") or "en") or "en"
                cat = str(item.get("category") or "UTILITY").strip().upper()
                self.template_category = cat or "UTILITY"
                self._journal.write("vobiz", notice="template_auto_enabled", template=self.template, lang=self.template_lang, category=self.template_category)
                return self.template
        return ""

    def chat(self, to: str = "") -> VobizChat:
        to = to or self._owner
        if to not in self._typed_by:
            self._typed_by[to] = TypedAnswers(self._clock, wait_s=self._wait_s)
        chat = VobizChat(
            self._http,
            f"{self._base}/Message/",
            self._channel,
            to,
            self._journal,
            self._typed_by[to],
            meta_http=self._meta_http,
            line_id=self._line_id,
            api_health=self.api_health,
            discover_template=self._discover_template if self.auto_template and not self.template else None,
            react_allowed=lambda: self._clock() >= self._react_denied_until,
            on_react_denied=self._deny_react,
            on_sent=lambda mid, dest, txt: self._remember_sent(mid, dest, txt, retried=False),
        )
        chat.template, chat.template_lang, chat.template_category = self.template, self.template_lang, self.template_category
        return chat

    async def _handle(self, m: dict[str, Any]) -> None:
        # One exact word from the owner, while a question asked here is waiting, answers it (typed.py). The checks the
        # direct route makes for every message are made here first for this one: once, the owner, and not late.
        if m.get("group_id"):
            return          # said in a group, not to the number: never an answer to a question asked of the owner alone
        body = (m.get("text") or {}).get("body", "") if m.get("type") == "text" else ""
        person = self._person(m) if body and m.get("id") not in self._seen and not self._late(m) else None
        if person is not None:
            self._template_paused_until = 0.0
            who, number, conv = person
            found = self._typed_by[number].answer(body) if number in self._typed_by else None
            if found is not None:
                self._seen.append(m.get("id"))
                self._came(m, True)
                approval_id, answer, first = found
                c = self.chat(number)
                c.heard_id = str(m.get("id") or "")
                if c.can_react:
                    rtask = asyncio.create_task(c.react("👍" if answer in ("y", "t") else "👌"))
                    self._tasks.add(rtask)
                    rtask.add_done_callback(self._tasks.discard)
                try:
                    line = (await conv.handle_decision(who, approval_id, True, thread=True) if answer == "t"
                            else await conv.handle_decision(who, approval_id, answer == "y"))
                    await c.send(f'{line or "Noted."} ("{first}")')
                except Exception as e:
                    self._journal.write("error", where="vobiz.answer", error=type(e).__name__, message=str(e)[:300])
                return
            hint = self._typed_by[number].pending_hint(body) if number in self._typed_by else None
            if hint:
                self._seen.append(m.get("id"))
                self._came(m, True)
                await self.chat(number).send(hint)
                return
        await super()._handle(m)

    def _late(self, m: dict[str, Any]) -> bool:
        try:
            return bool(m.get("timestamp")) and self._clock() - int(m["timestamp"]) > STALE_AFTER_S
        except (TypeError, ValueError):
            return False

    def verify(self, query: dict[str, str]) -> tuple[int, str]:
        return 403, ""          # there is no handshake on this route: the address is registered with a secret instead

    def receive(self, raw: bytes, signature: str) -> int:
        if not signature_ok(self._secret, raw, "sha256=" + signature.strip().lower() if signature else ""):
            self._unsigned += 1
            if self._clock() - self._unsigned_logged >= 60:
                self._journal.write("dropped", what="vobiz deliveries with a bad signature", count=self._unsigned)
                self._unsigned, self._unsigned_logged = 0, self._clock()
            return 403
        try:
            event = json.loads(raw)
        except ValueError:
            return 200
        if not isinstance(event, dict) or event.get("event_type") != "message.inbound" or not isinstance(event.get("payload"), dict):
            self._reported(event)
            return 200          # a status report, or something this program does not use
        for entry in event["payload"].get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                line = value.get("metadata") or {}
                if digits(line.get("display_phone_number", "")) != self._number:
                    continue        # for another number of the account
                self._line_id = str(line.get("phone_number_id") or self._line_id)
                for message in value.get("messages") or []:
                    self._name(value, message)
                    task = asyncio.get_running_loop().create_task(self._handle(message))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        return 200

    def _reported(self, event: Any) -> None:
        """A report on a message this program sent. Its form on this route is not documented well enough to rely on, so
        it is read in the platform's own form where that is there, and otherwise only its kind and outcome are kept."""
        if not isinstance(event, dict):
            return
        payload, found = event.get("payload") if isinstance(event.get("payload"), dict) else {}, False
        for entry in payload.get("entry") or []:
            for change in (entry.get("changes") or []) if isinstance(entry, dict) else []:
                statuses = ((change.get("value") or {}).get("statuses")) if isinstance(change, dict) else None
                if statuses:
                    found = True
                    reports(self._journal, "vobiz", statuses)
                    self._check_async_131047(statuses)
        outcome = str(payload.get("status") or event.get("status") or "")[:20]
        if not found and outcome not in ("sent", "read"):
            self._journal.write("wa_status", route="vobiz", event=str(event.get("event_type") or "")[:40], status=outcome,
                                id=str(payload.get("message_id") or payload.get("id") or "")[-16:])

    def _remember_sent(self, mid: str, to: str, text: str, *, retried: bool = False) -> None:
        key = str(mid or "").strip()
        if not key:
            return
        self._sent_cache[key] = {"to": to, "text": text, "retried": retried}
        self._sent_cache.move_to_end(key)
        while len(self._sent_cache) > 50:
            self._sent_cache.popitem(last=False)

    async def _deliver_fallback(self, text: str, *, event_kind: str = "wa_131047_recovered") -> bool:
        if self.on_delivery_failed is None:
            return False
        now = self._clock()
        for k, ts in list(self._recent_fallbacks.items()):
            if now - ts > 120.0:
                self._recent_fallbacks.pop(k, None)
        sig = hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()
        if sig in self._recent_fallbacks:
            return True
        self._recent_fallbacks[sig] = now
        self._recent_fallbacks.move_to_end(sig)
        while len(self._recent_fallbacks) > 50:
            self._recent_fallbacks.popitem(last=False)
        try:
            await self.on_delivery_failed(text)
            self._journal.write(event_kind, via="fallback")
            return True
        except Exception as e:
            self._recent_fallbacks.pop(sig, None)
            self._journal.write("error", where=f"vobiz.{event_kind}_fallback", error=type(e).__name__)
            return False

    def _lookup_sent(self, sid: str) -> dict[str, Any] | None:
        key = str(sid or "").strip()
        cached = self._sent_cache.pop(key, None)
        if cached is None and key:
            tail = key[-16:]
            match_k = next((k for k in reversed(self._sent_cache) if k.endswith(tail)), None)
            if match_k is not None:
                cached = self._sent_cache.pop(match_k)
        return cached

    def _check_async_131047(self, statuses: Any) -> None:
        if not isinstance(statuses, list):
            return
        for s in statuses:
            if not isinstance(s, dict) or str(s.get("status") or "").lower() != "failed":
                continue
            errs = s.get("errors") if isinstance(s.get("errors"), list) else ()
            is_cap = any(
                (isinstance(e, dict) and (e.get("code") == 131049 or "healthy ecosystem" in str(e.get("title") or e.get("message") or "").lower()))
                for e in errs
            )
            is_window = any(
                (isinstance(e, dict) and (e.get("code") == 131047 or "re-engagement" in str(e.get("title") or e.get("message") or "").lower()))
                for e in errs
            )
            if not (is_cap or is_window):
                continue
            cached = self._lookup_sent(str(s.get("id") or ""))
            if is_cap:
                self._template_paused_until = self._clock() + 6 * 3600.0
                if cached is not None:
                    try:
                        t = asyncio.get_running_loop().create_task(
                            self._deliver_fallback(cached["text"], event_kind="wa_131049_recovered")
                        )
                        self._tasks.add(t)
                        t.add_done_callback(self._tasks.discard)
                    except RuntimeError:
                        pass
                else:
                    self._journal.write("wa_131049_paused", hours=6)
                continue
            if cached is not None:
                try:
                    t = asyncio.get_running_loop().create_task(
                        self._recover_131047(cached["to"], cached["text"], bool(cached.get("retried")))
                    )
                    self._tasks.add(t)
                    t.add_done_callback(self._tasks.discard)
                except RuntimeError:
                    pass

    async def _recover_131047(self, to: str, text: str, already_retried: bool) -> None:
        if not already_retried and self._clock() >= self._template_paused_until:
            if not self.template and self.auto_template:
                await self._discover_template()
            if self.template:
                c = self.chat(to)
                c._on_sent = lambda mid, dest, t: self._remember_sent(mid, dest, t, retried=True)
                first = _sanitize_template_param(text, OPENING_MOST)
                tpl_body: dict[str, Any] = {
                    "name": self.template,
                    "language": {"code": self.template_lang},
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": first}]}],
                }
                if self.template_category:
                    tpl_body["category"] = self.template_category
                opened, back = await c._http("POST", c._url, {"channel_id": c._channel, "to": "+" + c._to, "type": "template", "template": tpl_body})
                if opened == 400 and "category" in tpl_body:
                    opened, back = await c._http("POST", c._url, {"channel_id": c._channel, "to": "+" + c._to, "type": "template", "template": {k: v for k, v in tpl_body.items() if k != "category"}})
                if opened < 300:
                    tpl_mid = sent_id(back)
                    if tpl_mid:
                        self._remember_sent(tpl_mid, to, text, retried=True)
                    try:
                        await c.send(text)
                        self._journal.write("wa_131047_recovered", via="template")
                        return
                    except Exception:
                        pass
        await self._deliver_fallback(text, event_kind="wa_131047_recovered")

    async def _download(self, media_id: str) -> tuple[bytes | None, int]:
        """A file arrives as an id. Vobiz hands over its bytes for that id and the number it came to."""
        if not media_id or not self._line_id:
            return None, 0
        status, data = await self._http("GET", f"{self._base}/Media/{media_id}/?phone_number_id={self._line_id}", None)
        if status >= 300 or not isinstance(data, bytes):
            if status >= 300:
                self._journal.write("error", where="vobiz.download", status=status)
            return None, 0
        return (data, len(data)) if len(data) <= MAX_BYTES else (None, len(data))


def make_http(auth_id: str, auth_token: str) -> tuple[Http, Callable[[], Awaitable[None]]]:
    """The real connection to Vobiz. The id and token go in headers and never appear in an address or a log."""
    import importlib.util
    import httpx
    h2 = importlib.util.find_spec("h2") is not None
    client = httpx.AsyncClient(
        timeout=60,
        http2=h2,
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=120.0),
        headers={"X-Auth-ID": auth_id, "X-Auth-Token": auth_token},
    )

    async def http(method: str, url: str, body: Any) -> tuple[int, Any]:
        r = await client.request(method, url, json=body) if body is not None else await client.request(method, url)
        if "application/json" in r.headers.get("content-type", ""):
            return r.status_code, r.json()
        return r.status_code, r.content

    async def upload(url: str, fields: dict[str, str], name: str, data: bytes, mime: str) -> tuple[int, Any]:
        """Hand a file over as a form, with the account's headers."""
        r = await client.post(url, data=fields, files={"file": (name, data, mime)}, timeout=120)
        return r.status_code, (r.json() if "application/json" in r.headers.get("content-type", "") else r.content)
    http.upload = upload
    return http, client.aclose


def attach(vobiz: Vobiz, door: Any) -> Callable[[], None]:
    """Answer /vobiz at the program's one door (door.py). Returns what takes it away again."""
    from aiohttp import web

    async def post(request):
        return web.Response(status=vobiz.receive(await request.read(), request.headers.get("X-Webhook-Signature", "")))
    return door.route("POST", "/vobiz", post)
