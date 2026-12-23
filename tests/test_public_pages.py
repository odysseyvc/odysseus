"""Tests for public OAuth verification pages (`/`, `/privacy`, `/terms`)."""
from __future__ import annotations

import asyncio

from odysseus.door import Door
from odysseus.public_pages import (
    LIMITED_USE_URL,
    attach_public_pages,
)


class _Req:
    def __init__(self, method: str, path: str) -> None:
        self.method = method
        self.path = path
        self.query: dict[str, str] = {}


def test_public_pages_routes_headers_and_limited_use_disclosure() -> None:
    door = Door()
    contact = "privacy@assistant.example"
    unsub = attach_public_pages(door, public_url="https://assistant.example", contact_email=contact)

    home = asyncio.run(door._handle(_Req("GET", "/")))
    assert home.status == 200
    assert 'href="/privacy"' in home.text
    assert 'href="/terms"' in home.text
    assert contact in home.text
    assert "default-src 'none'" in home.headers["Content-Security-Policy"]
    assert home.headers["X-Frame-Options"] == "DENY"
    assert home.headers["X-Content-Type-Options"] == "nosniff"
    assert home.headers["Referrer-Policy"] == "no-referrer"

    privacy = asyncio.run(door._handle(_Req("GET", "/privacy")))
    assert privacy.status == 200
    assert "Google API Services User Data Policy" in privacy.text
    assert "Limited Use" in privacy.text
    assert LIMITED_USE_URL in privacy.text
    assert contact in privacy.text
    assert "default-src 'none'" in privacy.headers["Content-Security-Policy"]

    terms = asyncio.run(door._handle(_Req("GET", "/terms")))
    assert terms.status == 200
    assert "Terms of Service" in terms.text
    assert contact in terms.text
    assert "default-src 'none'" in terms.headers["Content-Security-Policy"]

    # Detaching unmounts cleanly
    unsub()
    assert asyncio.run(door._handle(_Req("GET", "/privacy"))).status == 404
    assert asyncio.run(door._handle(_Req("GET", "/terms"))).status == 404


def test_public_pages_contain_no_secrets(monkeypatch) -> None:
    monkeypatch.setenv("ODYSSEUS_CONTACT_EMAIL", "team@assistant.example")
    door = Door()
    attach_public_pages(door, public_url="https://assistant.example")
    for path in ("/", "/privacy", "/terms"):
        resp = asyncio.run(door._handle(_Req("GET", path)))
        assert "team@assistant.example" in resp.text
        lower = resp.text.lower()
        assert "sk-ant-" not in lower
        assert "client_secret" not in lower
        assert "token_hash" not in lower
        assert "api_key" not in lower
