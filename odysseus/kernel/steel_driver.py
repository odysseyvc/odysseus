"""Managed Browser Driver for Steel / Browserbase (Persistent Profiles + Residential Proxy + Live WebRTC Takeover).

Implements `NativeBrowserEngine`'s `BrowserDriver` protocol so cloud/residential browser
sessions with live WebRTC takeover URLs plug directly into Odysseus's existing Two-Lock
`NativeBrowserEngine` without rewriting security gates or checkout handoffs.
"""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from .browser_engine import PageSnapshot, detect_checkout_gate, detect_human_gate, extract_checkout_amount
from .http_pool import get_shared_http_client


class SteelBrowserDriver:
    """Managed Steel or Browserbase remote browser driver implementing `BrowserDriver`."""

    def __init__(
        self,
        *,
        api_key: str = "",
        api_url: str = "https://api.steel.dev/v1",
        provider: str = "steel",
        residential_proxy: bool = True,
        http_client: Any = None,
    ):
        self._api_key = (api_key or "").strip()
        self._api_url = (api_url or "https://api.steel.dev/v1").strip().rstrip("/")
        self._provider = (provider or "steel").strip().lower()
        self._proxy = bool(residential_proxy)
        self._http = http_client
        self._using_shared = False
        self._remote_sessions: dict[str, dict[str, str]] = {}

    async def _client(self) -> Any:
        if self._http is None:
            self._http = get_shared_http_client()
            self._using_shared = True
        return self._http

    def _headers(self) -> dict[str, str]:
        hdr = {"Content-Type": "application/json"}
        if self._api_key:
            if self._provider == "browserbase":
                hdr["X-BB-API-Key"] = self._api_key
            else:
                hdr["Steel-Api-Key"] = self._api_key
        return hdr

    @staticmethod
    def _to_snapshot(data: dict[str, Any], *, default_url: str = "", live_view_url: str = "") -> PageSnapshot:
        url = str(data.get("url") or default_url)
        title = str(data.get("title") or "")
        text = str(data.get("text") or data.get("text_excerpt") or "")[:4000]
        raw_elems = data.get("elements") if isinstance(data.get("elements"), list) else []
        elements = [
            {
                "idx": int(e.get("idx", idx + 1)),
                "role": str(e.get("role") or "button"),
                "name": str(e.get("name") or "")[:80],
                "selector": str(e.get("selector") or ""),
            }
            for idx, e in enumerate(raw_elems[:50])
            if isinstance(e, dict)
        ]
        png_b64 = str(data.get("screenshot_b64") or "")
        png = base64.b64decode(png_b64) if png_b64 else b""
        return PageSnapshot(
            url=url,
            title=title,
            elements=elements,
            text_excerpt=text,
            screenshot_png=png,
            human_gate=str(data.get("human_gate") or detect_human_gate(title, text)),
            checkout_gate=str(data.get("checkout_gate") or detect_checkout_gate(title, text, url)),
            detected_amount=str(data.get("detected_amount") or extract_checkout_amount(text)),
            live_view_url=str(data.get("live_view_url") or data.get("sessionViewerUrl") or live_view_url),
        )

    async def open_page(self, session_id: str, profile_dir: Path, url: str) -> PageSnapshot:
        client = await self._client()
        payload = {
            "sessionContext": {"profile": profile_dir.name},
            "useProxy": self._proxy,
            "url": url,
        }
        r = await client.post(f"{self._api_url}/sessions", headers=self._headers(), json=payload)
        if getattr(r, "status_code", 500) >= 400:
            raise RuntimeError(f"Managed browser session failed ({r.status_code}).")
        data = r.json() if hasattr(r, "json") else {}
        remote_id = str(data.get("id") or session_id)
        live_url = str(data.get("sessionViewerUrl") or data.get("live_view_url") or data.get("debugUrl") or "")
        self._remote_sessions[session_id] = {"remote_id": remote_id, "live_url": live_url}
        nav = await client.post(
            f"{self._api_url}/sessions/{remote_id}/navigate",
            headers=self._headers(),
            json={"url": url},
        )
        snap_data = nav.json() if (hasattr(nav, "json") and getattr(nav, "status_code", 500) < 400) else data
        return self._to_snapshot(snap_data, default_url=url, live_view_url=live_url)

    async def snapshot(self, session_id: str, with_screenshot: bool = False) -> PageSnapshot:
        meta = self._remote_sessions.get(session_id)
        if not meta:
            raise RuntimeError(f"No managed session {session_id!r}")
        client = await self._client()
        r = await client.get(
            f"{self._api_url}/sessions/{meta['remote_id']}/snapshot",
            headers=self._headers(),
            params={"screenshot": "1" if with_screenshot else "0"},
        )
        if getattr(r, "status_code", 500) >= 400:
            raise RuntimeError(f"Managed browser snapshot failed ({r.status_code}).")
        data = r.json() if hasattr(r, "json") else {}
        return self._to_snapshot(data, live_view_url=meta["live_url"])

    async def act(self, session_id: str, action: str, target: str, value: str = "") -> PageSnapshot:
        meta = self._remote_sessions.get(session_id)
        if not meta:
            raise RuntimeError(f"No managed session {session_id!r}")
        client = await self._client()
        r = await client.post(
            f"{self._api_url}/sessions/{meta['remote_id']}/act",
            headers=self._headers(),
            json={"action": action, "target": target, "value": value},
        )
        if getattr(r, "status_code", 500) >= 400:
            raise RuntimeError(f"Managed browser act failed ({r.status_code}).")
        data = r.json() if hasattr(r, "json") else {}
        return self._to_snapshot(data, live_view_url=meta["live_url"])

    async def close_page(self, session_id: str) -> None:
        meta = self._remote_sessions.pop(session_id, None)
        if not meta:
            return
        try:
            client = await self._client()
            await client.post(f"{self._api_url}/sessions/{meta['remote_id']}/release", headers=self._headers(), json={})
        except Exception:
            pass

    async def close_all(self) -> None:
        for sid in list(self._remote_sessions):
            await self.close_page(sid)
        if self._http is not None and not self._using_shared and hasattr(self._http, "aclose"):
            await self._http.aclose()
            self._http = None
