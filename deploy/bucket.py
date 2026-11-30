"""The few calls the guard and the watcher make to things outside the machine, with nothing but the standard library:
reading and writing small objects in an S3-compatible bucket, and sending the owner one line on Telegram.

Why not a library: the guard runs beside the program on a machine whose memory is already spoken for, and it needs
three calls. A signed GET and PUT are forty lines; the usual client costs tens of megabytes held for as long as the
machine runs.

The one call that matters is `put` with a condition. `if_match` writes only if the object is still the version that
was read, and `if_absent` only if there is no object. The bucket refuses with 412 otherwise, and `put` returns None.
That refusal is what lets two machines agree on which of them may run without talking to each other.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping


class BucketError(Exception):
    """The bucket could not be reached or refused for a reason other than a condition."""


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


class Bucket:
    def __init__(self, env: Mapping[str, str] | None = None, opener: Any = None, now: Any = None, timeout: float = 20):
        env = os.environ if env is None else env
        self.name = env["BUCKET_NAME"]
        self.key_id = env["AWS_ACCESS_KEY_ID"]
        self.secret = env["AWS_SECRET_ACCESS_KEY"]
        self.endpoint = env.get("AWS_ENDPOINT_URL_S3", "https://fly.storage.tigris.dev").rstrip("/")
        self.region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "auto"
        self._open = opener or urllib.request.urlopen
        self._now = now or (lambda: datetime.datetime.now(datetime.UTC))
        self.timeout = timeout
        self.tries, self._sleep = 3, time.sleep

    def _send(self, method: str, key: str, body: bytes = b"", extra: Mapping[str, str] | None = None) -> tuple[int, bytes, str | None]:
        """Send, trying again when the answer did not arrive or the far end was busy. A refusal is an answer and is
        returned at once. A request is signed afresh each time, because the signature carries the time."""
        last = "no answer"
        for attempt in range(self.tries):
            if attempt:
                self._sleep(attempt * 2)
            try:
                with self._open(self._request(method, key, body, extra), timeout=self.timeout) as r:
                    return 200, r.read(), r.headers.get("ETag") or ""
            except urllib.error.HTTPError as e:
                if e.code not in (408, 429, 500, 502, 503, 504):
                    return e.code, b"", None
                last = str(e.code)
            except OSError as e:
                last = type(e).__name__
        raise BucketError(f"{method} {key}: {last}")

    def _request(self, method: str, key: str, body: bytes = b"", extra: Mapping[str, str] | None = None) -> urllib.request.Request:
        """One signed request (AWS Signature Version 4), the bucket named in the host."""
        scheme, rest = self.endpoint.split("://", 1)
        host = f"{self.name}.{rest}"
        path = "/" + urllib.parse.quote(key, safe="/-_.~")
        when = self._now()
        stamp, day = when.strftime("%Y%m%dT%H%M%SZ"), when.strftime("%Y%m%d")
        digest = hashlib.sha256(body).hexdigest()
        signed = {"host": host, "x-amz-content-sha256": digest, "x-amz-date": stamp}
        names = ";".join(sorted(signed))
        canonical = "\n".join([method, path, "", "".join(f"{k}:{signed[k]}\n" for k in sorted(signed)), names, digest])
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        k = _sign(_sign(_sign(_sign(("AWS4" + self.secret).encode(), day), self.region), "s3"), "aws4_request")
        signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers = {
            "x-amz-content-sha256": digest, "x-amz-date": stamp,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={self.key_id}/{scope}, SignedHeaders={names}, Signature={signature}",
            # Ask for the newest version wherever it was written: a stale answer here is a machine believing it may still run.
            "X-Tigris-Consistent": "true",
            **(extra or {}),
        }
        return urllib.request.Request(f"{scheme}://{host}{path}", data=body if method == "PUT" else None, method=method, headers=headers)

    def get(self, key: str) -> tuple[bytes | None, str | None]:
        """The object and its version tag, or (None, None) if there is no such object."""
        code, body, tag = self._send("GET", key)
        if code == 404:
            return None, None
        if code != 200:
            raise BucketError(f"GET {key}: {code}")
        return body, tag

    def put(self, key: str, body: bytes, if_match: str | None = None, if_absent: bool = False) -> str | None:
        """Write the object. Returns its new version tag, or None if the condition did not hold (someone else wrote first)."""
        extra = {"Content-Type": "application/json"}
        if if_match:
            extra["If-Match"] = if_match
        if if_absent:
            extra["If-None-Match"] = "*"
        code, _, tag = self._send("PUT", key, body, extra)
        if code in (409, 412):
            return None
        if code != 200:
            raise BucketError(f"PUT {key}: {code}")
        return tag

    def read(self, key: str) -> tuple[dict | None, str | None]:
        body, tag = self.get(key)
        if body is None:
            return None, None
        try:
            return json.loads(body), tag
        except ValueError as e:
            raise BucketError(f"{key} is not JSON") from e

    def write(self, key: str, value: dict, **condition: Any) -> str | None:
        """Write a value. A conditional write whose answer was lost and which was then sent again is refused the second
        time although the first went through; so after a refusal the object is read, and if it is what was being
        written, the write happened."""
        tag = self.put(key, json.dumps(value, sort_keys=True).encode(), **condition)
        if tag is None and condition:
            now, now_tag = self.read(key)
            if now == value:
                return now_tag or ""
        return tag


def tell(text: str, env: Mapping[str, str] | None = None, opener: Any = None) -> bool:
    """One line to the owner on Telegram. It only sends: it never asks Telegram for messages, so it cannot take them from
    the program. Without the two settings it prints the line and returns False."""
    env = os.environ if env is None else env
    print("TELL:", text, flush=True)
    token, owner = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("OWNER_TELEGRAM_ID", "")
    if not token or not owner:
        return False
    data = urllib.parse.urlencode({"chat_id": owner, "text": text[:3500], "disable_web_page_preview": "true"}).encode()
    try:
        with (opener or urllib.request.urlopen)(urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=20) as r:
            return r.status == 200
    except OSError as e:
        print("TELL failed:", type(e).__name__, flush=True)
        return False
