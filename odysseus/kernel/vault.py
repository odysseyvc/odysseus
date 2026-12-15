"""Zero-Exposure Encrypted Autofill Credential Vault for Odysseus.

Stores website login credentials encrypted-at-rest in `UnifiedDB.kv_state` using a
per-instance 256-bit master key (`<data_dir>/.vault.key`, `0o600`), authenticated
with HMAC-SHA256 + CTR-mode SHA-256 keystream encryption (zero extra dependencies).

Security invariant:
  * Raw passwords NEVER appear in tool output, journal logs, or LLM context.
  * `list_sites()` returns only `(domain, masked_username, label)`.
  * `autofill_for_browser(current_url, fill_fn)` checks strict HTTPS host matching
    against `current_url` before calling `fill_fn(username, password)` directly
    at the browser boundary.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from ..journal import Journal
from ..storage import atomic_write_bytes
from .db import UnifiedDB


def _normalize_domain(domain_or_url: str) -> str:
    raw = str(domain_or_url or "").strip().lower()
    if "://" in raw:
        host = (urlparse(raw).hostname or "").lower()
    else:
        host = raw.split("/", 1)[0].split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def _mask_username(user: str) -> str:
    u = str(user or "").strip()
    if "@" in u:
        local, dom = u.split("@", 1)
        return (local[:1] + "***@" + dom) if local else ("***@" + dom)
    if len(u) <= 2:
        return "*" * len(u)
    return u[:2] + "***"


class CredentialVault:
    """Zero-exposure authenticated credential vault + browser boundary autofill injector."""

    NAMESPACE = "vault"

    def __init__(self, db: UnifiedDB, tenant_id: str, key_file: Path, journal: Journal):
        self._db = db
        self._tid = str(tenant_id)
        self._key_file = Path(key_file)
        self._journal = journal
        self._master_key = self._load_or_create_key()

    def _load_or_create_key(self) -> bytes:
        if self._key_file.exists():
            raw = self._key_file.read_bytes().strip()
            if len(raw) >= 32:
                return hashlib.sha256(raw).digest()
        key = secrets.token_bytes(32)
        self._key_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self._key_file, key, mode=0o600)
        if os.name != "nt":
            try:
                os.chmod(self._key_file, 0o600)
            except OSError:
                pass
        return hashlib.sha256(key).digest()

    def _keystream(self, nonce: bytes, length: int, label: bytes) -> bytes:
        blocks: list[bytes] = []
        counter = 0
        while sum(len(b) for b in blocks) < length:
            blocks.append(
                hmac.new(
                    self._master_key,
                    label + nonce + counter.to_bytes(4, "big"),
                    hashlib.sha256,
                ).digest()
            )
            counter += 1
        return b"".join(blocks)[:length]

    def _encrypt(self, plaintext: dict[str, Any]) -> dict[str, str]:
        raw = json.dumps(plaintext, ensure_ascii=False).encode("utf-8")
        nonce = secrets.token_bytes(16)
        stream = self._keystream(nonce, len(raw), b"enc")
        ct = bytes(a ^ b for a, b in zip(raw, stream))
        mac_key = hmac.new(self._master_key, b"mac", hashlib.sha256).digest()
        tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        return {
            "n": base64.b64encode(nonce).decode("ascii"),
            "c": base64.b64encode(ct).decode("ascii"),
            "t": base64.b64encode(tag).decode("ascii"),
        }

    def _decrypt(self, blob: dict[str, str]) -> dict[str, Any]:
        nonce = base64.b64decode(blob["n"])
        ct = base64.b64decode(blob["c"])
        tag = base64.b64decode(blob["t"])
        mac_key = hmac.new(self._master_key, b"mac", hashlib.sha256).digest()
        expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Vault authentication tag mismatch.")
        stream = self._keystream(nonce, len(ct), b"enc")
        raw = bytes(a ^ b for a, b in zip(ct, stream))
        return json.loads(raw.decode("utf-8"))

    def store(self, domain: str, username: str, password: str, *, label: str = "") -> str:
        dom = _normalize_domain(domain)
        if not dom or "." not in dom:
            raise ValueError("Valid domain name required (e.g. example.com).")
        if not username or not password:
            raise ValueError("Both username and password are required.")
        enc = self._encrypt({
            "domain": dom,
            "username": str(username),
            "password": str(password),
            "label": str(label or "")[:80],
        })
        self._db.kv_set(self._tid, self.NAMESPACE, dom, enc)
        self._journal.write("vault", action="store", domain=dom)
        return dom

    def delete(self, domain: str) -> bool:
        dom = _normalize_domain(domain)
        return self._db.kv_delete(self._tid, self.NAMESPACE, dom)

    def list_sites(self) -> list[dict[str, str]]:
        """List stored sites with masked usernames only (never exposes passwords)."""
        items = self._db.kv_list(self._tid, self.NAMESPACE)
        out: list[dict[str, str]] = []
        for dom, blob in sorted(items.items()):
            try:
                rec = self._decrypt(blob)
            except Exception:
                continue
            out.append({
                "domain": dom,
                "username": _mask_username(rec.get("username", "")),
                "label": str(rec.get("label") or ""),
            })
        return out

    @staticmethod
    def _host_matches(current_host: str, stored_domain: str) -> bool:
        if not current_host or not stored_domain:
            return False
        ch = _normalize_domain(current_host)
        sd = _normalize_domain(stored_domain)
        return ch == sd or ch.endswith("." + sd)

    async def autofill_for_browser(
        self,
        current_url: str,
        fill_fn: Callable[[str, str], Awaitable[Any]],
        *,
        domain: str = "",
    ) -> tuple[bool, str]:
        """Inject credentials directly into `fill_fn` only when current URL host matches cleanly."""
        parsed = urlparse(str(current_url or "").strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            self._journal.write("vault", action="autofill_denied", reason="non_https_url")
            return False, "Refused autofill: browser page must be https:// with a valid hostname."

        items = self._db.kv_list(self._tid, self.NAMESPACE)
        wanted = _normalize_domain(domain) if domain else _normalize_domain(parsed.hostname)
        matched_dom = ""
        if wanted in items and self._host_matches(parsed.hostname, wanted):
            matched_dom = wanted
        else:
            for cand_dom in items:
                if self._host_matches(parsed.hostname, cand_dom):
                    matched_dom = cand_dom
                    break

        if not matched_dom:
            self._journal.write("vault", action="autofill_denied", reason="host_mismatch", host=_normalize_domain(parsed.hostname))
            return False, f"No matching credential in vault for host `{_normalize_domain(parsed.hostname)}`."

        rec = self._decrypt(items[matched_dom])
        await fill_fn(str(rec["username"]), str(rec["password"]))
        self._journal.write("vault", action="autofill", domain=matched_dom, ok=True)
        return True, f"Autofilled login for `{matched_dom}` directly at browser boundary."
