"""Composio connector client, protocol, ID tracking, and output secret/OTP sanitization."""
from __future__ import annotations

import json
import re
import threading
from typing import Any, Protocol

GMAIL, CALENDAR = "gmail", "googlecalendar"
MOST_ACCOUNTS = 5
MAIL_PART = 12000

HIDDEN = "[hidden by Odysseus: this line looks like a sign-in code or an account link]"
_CODE_LINE = re.compile(
    r"(?i)\b(code|otp|passcode|pin|verification|verify|one[- ]?time|2fa|security)\b.*\b\d{4,8}\b"
    r"|\b\d{4,8}\b.*\b(code|otp|passcode|verification|one[- ]?time)\b"
)
_ACCOUNT_LINK = re.compile(r"(?i)https?://\S*(reset|verify|confirm|activate|magic|signin|sign-in|login|unlock|token=|password)\S*")
_ID_KEYS = ("messageId", "message_id", "threadId", "thread_id", "id", "eventId", "event_id")

_CODE_HINT = re.compile(
    r"(?i)\b(?:verification|security|login|sign[- ]?in|one[- ]?time|passcode|otp|2fa|auth(?:entication)?|confirmation)\b.*\bcode\b"
    r"|\b(?:otp|passcode|2fa|verification\s+code|one[- ]?time\s+(?:code|pin|password))\b"
)
_BARE_CODE = re.compile(r"^\s*\d{4,8}\s*$")
_ERROR_HIDES = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 [hidden]"),
    (re.compile(r"(https?://[^\s?#'\"<>]+)[?#][^\s'\"<>]*"), r"\1?[hidden]"),
    (re.compile(r"(?i)\b((?:[a-z]+[_-])?(?:token|key|secret|password|passcode|code|authorization|cookie|session|state|verifier|challenge)s?)"
                r"(\"?'?\s*[:=]\s*\"?'?)[^\s\"',;&)}\]]+"), r"\1\2[hidden]"),
    (re.compile(r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"), "[hidden]"),
)


class AppError(Exception):
    pass


def _ids_in(data: Any, depth: int = 0) -> set[str]:
    """Every id a result carries, so that a later call about one of them goes to the account it came from."""
    out: set[str] = set()
    if depth > 6:
        return out
    if isinstance(data, dict):
        for k, v in data.items():
            if k in _ID_KEYS and isinstance(v, str) and 6 <= len(v) <= 200:
                out.add(v)
            elif isinstance(v, (dict, list)):
                out |= _ids_in(v, depth + 1)
    elif isinstance(data, list):
        for v in data[:200]:
            out |= _ids_in(v, depth + 1)
    return out


class AppBackend(Protocol):
    def execute(self, slug: str, arguments: dict[str, Any]) -> Any: ...
    def connected(self) -> dict[str, bool]: ...
    def connect_link(self, toolkit: str) -> str: ...


class ComposioBackend:
    """One Composio session for the owner. Mail and calendar use it through apps.py; every other app through anyapp.py."""

    def __init__(self, api_key: str, user_id: str):
        self._api_key, self._user_id, self._session, self._client = api_key, user_id, None, None
        self._lock = threading.Lock()
        self.note: Any = None

    def _c(self):
        with self._lock:
            if self._client is None:
                from composio import Composio
                self._client = Composio(api_key=self._api_key)
            return self._client

    def _s(self):
        with self._lock:
            if self._session is None:
                from composio import Composio
                if self._client is None:
                    self._client = Composio(api_key=self._api_key)
                self._session = self._client.sessions.create(
                    user_id=self._user_id,
                    manage_connections=False,
                    sandbox={"enable": False},
                    instant=False,
                    multi_account={"enable": True, "max_accounts_per_toolkit": MOST_ACCOUNTS, "require_explicit_selection": False},
                )
            return self._session

    def accounts(self, toolkit: str) -> list[dict[str, str]]:
        got = self._c().connected_accounts.list(user_ids=[self._user_id], toolkit_slugs=[toolkit], statuses=["ACTIVE"])
        items = [i.model_dump() if hasattr(i, "model_dump") else dict(i) for i in getattr(got, "items", None) or []]
        items.sort(key=lambda d: str(d.get("created_at") or ""))
        return [{"id": str(d["id"]), "alias": str(d.get("alias") or "")} for d in items if d.get("id")]

    def expired(self) -> list[dict[str, str]]:
        got = self._c().connected_accounts.list(user_ids=[self._user_id], statuses=["EXPIRED"])
        items = [i.model_dump() if hasattr(i, "model_dump") else dict(i) for i in getattr(got, "items", None) or []]
        out = []
        for d in items:
            kit = d.get("toolkit")
            kit = str((kit.get("slug") if isinstance(kit, dict) else kit) or "").lower()
            if d.get("id") and kit:
                out.append({"id": str(d["id"]), "toolkit": kit, "alias": str(d.get("alias") or ""), "when": str(d.get("updated_at") or "")})
        return out

    def execute(self, slug: str, arguments: dict[str, Any], account: str | None = None) -> Any:
        result = self._s().execute(slug, arguments=arguments, **({"account": account} if account else {}))
        if self.note is not None:
            try:
                self.note(slug, str(getattr(result, "result_type", "") or ""), str(getattr(result, "log_id", "") or ""))
            except Exception:
                pass
        if getattr(result, "result_type", None) != "completed":
            raise AppError(str(getattr(result, "error", None) or f"{slug} ended as {getattr(result, 'result_type', 'unknown')}")[:300])
        return result.data

    def stage(self, slug: str, data: bytes, name: str, mime: str) -> dict[str, str]:
        import hashlib
        from composio import Composio
        from composio.utils.url_safety import safe_request

        got = Composio(api_key=self._api_key).client.files.create_presigned_url(
            md5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
            filename=name,
            mimetype=mime,
            tool_slug=slug,
            toolkit_slug=slug.split("_", 1)[0].lower(),
        )
        headers = {"Content-Type": mime}
        if str(getattr(getattr(got, "metadata", None), "storage_backend", "") or "") == "azure_blob_storage":
            headers["x-ms-blob-type"] = "BlockBlob"
        try:
            sent = safe_request("PUT", got.new_presigned_url, data=data, headers=headers, timeout=(5, 60))
        except Exception as e:
            raise AppError(f"The file could not be handed to the connector ({type(e).__name__}).") from None
        if self.note is not None:
            try:
                self.note(slug, f"staged {sent.status_code}", "")
            except Exception:
                pass
        if sent.status_code not in (200, 201):
            raise AppError(f"The file could not be handed to the connector (it answered {sent.status_code}).")
        return {"name": name, "mimetype": mime, "s3key": str(got.key)}

    def connected(self) -> dict[str, bool]:
        items = self._s().toolkits(toolkits=[GMAIL, CALENDAR]).items
        state = {i.slug.lower(): bool(i.connection and i.connection.is_active) for i in items}
        return {GMAIL: state.get(GMAIL, False), CALENDAR: state.get(CALENDAR, False)}

    def connect_link(self, toolkit: str, alias: str | None = None) -> str:
        return self._s().authorize(toolkit, **({"alias": alias} if alias else {})).redirect_url

    def find(self, task: str) -> dict[str, Any]:
        return self._s().search(query=task).model_dump(mode="json")

    def schemas(self, slugs: list[str]) -> dict[str, Any]:
        result = self._s().execute_meta("COMPOSIO_GET_TOOL_SCHEMAS", arguments={"tool_slugs": slugs})
        data = result.data if isinstance(result.data, dict) else {}
        return dict(data.get("tool_schemas") or {})

    def labels(self, slugs: list[str]) -> dict[str, list[str]]:
        from concurrent.futures import ThreadPoolExecutor
        from composio import Composio

        tools = Composio(api_key=self._api_key).tools

        def one(slug: str) -> list[str] | None:
            try:
                return list(getattr(tools.get_raw_composio_tool_by_slug(slug), "tags", None) or [])
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=20) as pool:
            return {slug: tags for slug, tags in zip(slugs, pool.map(one, slugs)) if tags is not None}

    def lookup(self, name: str) -> list[tuple[str, str, bool]]:
        items = self._s().toolkits(search=name, limit=5).items
        return [(i.slug, i.name, bool(i.connection and i.connection.is_active)) for i in items]


def hide_secrets(text: str) -> str:
    """Remove lines carrying sign-in codes or account links (including multi-line OTPs)."""
    out = []
    expect_code = 0
    for line in str(text).splitlines():
        if _CODE_LINE.search(line) or _ACCOUNT_LINK.search(line):
            out.append(HIDDEN)
            expect_code = 0
        elif expect_code > 0 and _BARE_CODE.match(line):
            out.append(HIDDEN)
            expect_code = 0
        else:
            out.append(line)
            if _CODE_HINT.search(line):
                expect_code = 3
            elif line.strip():
                expect_code = max(0, expect_code - 1)
    return "\n".join(out)


def safe_error(text: Any, most: int = 200) -> str:
    """Redact credentials, queries, and OTP codes from logged error lines."""
    line = " ".join(str(text or "").split())
    for pattern, put in _ERROR_HIDES:
        line = pattern.sub(put, line)
    return hide_secrets(line)[:most]
