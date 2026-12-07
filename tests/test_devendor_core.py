"""Tests for De-Vendor Core Loop:
1. DirectGoogleBackend + HybridAppBackend (OAuth2 CSRF state, token refresh, Gmail, Calendar, Drive binary overwrite)
2. LocalFirstOcr (zero-cost PDF + DOCX + PPTX extraction, scanned/image escalation)
3. LocalDockerSandbox (hardened --network=none --read-only --cap-drop=ALL execution & timeout handling)
4. PlacesEngine (Haversine geo-ranking, OSRM/Places distance lookup, IntentToolRouter 'places' domain)
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from odysseus.apps import AppError
from odysseus.config import load
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.google_direct import DirectGoogleBackend, HybridAppBackend
from odysseus.kernel.local_sandbox import LocalDockerSandbox
from odysseus.kernel.places import PlacesEngine, haversine_km
from odysseus.kernel.router import IntentToolRouter
from odysseus.ocr import DOCX_MIME, IMAGE_TYPES, LocalFirstOcr, OcrResult, PDF


class _FakeSyncResp:
    def __init__(self, status_code: int = 200, data: Any = None):
        self.status_code = status_code
        self._data = data
        self.content = json.dumps(data).encode("utf-8") if data is not None else b""
        self.text = json.dumps(data) if data is not None else ""

    def json(self):
        return self._data


def test_direct_google_oauth_refresh_and_binary_drive_overwrite(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "j.jsonl")
    now = [1_700_000_000.0]
    calls: list[tuple[str, str, Any]] = []

    class _FakeSyncClient:
        def post(self, url: str, data: dict | None = None, **_kw):
            calls.append(("POST", url, data))
            if data and data.get("grant_type") == "authorization_code":
                return _FakeSyncResp(200, {"access_token": "tok_init", "refresh_token": "ref_1", "expires_in": 3600})
            if data and data.get("grant_type") == "refresh_token":
                return _FakeSyncResp(200, {"access_token": "tok_refreshed", "expires_in": 3600})
            return _FakeSyncResp(200, {})

        def get(self, url: str, headers: dict | None = None, **_kw):
            calls.append(("GET", url, headers))
            return _FakeSyncResp(200, {"emailAddress": "founder@odyssey.vc"})

        def request(self, method: str, url: str, headers: dict | None = None, **kw):
            calls.append((method, url, {"headers": headers, **kw}))
            if url.endswith("/messages") and method == "GET":
                return _FakeSyncResp(200, {"messages": [{"id": "m1"}]})
            if "/messages/m1" in url and method == "GET":
                b64 = base64.urlsafe_b64encode(b"Hello founder").decode("ascii")
                return _FakeSyncResp(200, {
                    "id": "m1",
                    "threadId": "th1",
                    "snippet": "Hello founder",
                    "payload": {
                        "headers": [{"name": "From", "value": "Maya <maya@vc.com>"}, {"name": "Subject", "value": "Q2 Sync"}],
                        "parts": [{"mimeType": "text/plain", "body": {"data": b64}}],
                    },
                })
            if "upload/drive/v3/files/file_xlsx_1" in url and method == "PATCH":
                return _FakeSyncResp(200, {"id": "file_xlsx_1", "name": "Replay x Exams.xlsx", "webViewLink": "https://drive.google.com/file/d/file_xlsx_1"})
            return _FakeSyncResp(200, {"ok": True})

    direct = DirectGoogleBackend(
        db, "owner", journal,
        client_id="cid", client_secret="csec",
        redirect_uri="https://bot.example/callback/google",
        http_client=_FakeSyncClient(),
        clock=lambda: now[0],
    )

    # 1. Generate OAuth consent URL & enforce CSRF one-time state
    url = direct.connect_link("gmail", alias="work")
    assert "accounts.google.com/o/oauth2/v2/auth" in url
    state = url.split("state=")[1].split("&")[0]
    with pytest.raises(AppError):
        direct.handle_callback("code123", "wrong-state")

    cb = direct.handle_callback("code123", state)
    assert cb["email"] == "founder@odyssey.vc"
    # Replaying consumed one-time state MUST fail
    with pytest.raises(AppError):
        direct.handle_callback("code123", state)
    assert direct.is_connected() is True
    assert direct.connected()["gmail"] is True

    # 2. Fetch Gmail normalized into Apps-compatible shape
    emails = direct.execute("GMAIL_FETCH_EMAILS", {"query": "is:unread", "max_results": 5})
    assert emails["messages"][0]["from"] == "Maya <maya@vc.com>"
    assert emails["messages"][0]["subject"] == "Q2 Sync"

    # 3. Advance clock past expiry -> transparent OAuth2 refresh!
    now[0] += 4000
    xlsx_bytes = b"PK\x03\x04binary-excel-content"
    staged = direct.stage("GOOGLEDRIVE_UPDATE_FILE_CONTENT", xlsx_bytes, "Replay x Exams.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    upd = direct.execute("GOOGLEDRIVE_UPDATE_FILE_CONTENT", {"fileId": "file_xlsx_1", "file_to_upload": staged})
    assert upd["id"] == "file_xlsx_1"
    patch_call = [c for c in calls if c[0] == "PATCH" and "file_xlsx_1" in c[1]][0]
    assert patch_call[2]["content"] == xlsx_bytes
    assert patch_call[2]["headers"]["Authorization"] == "Bearer tok_refreshed"

    # 4. HybridAppBackend routes Google slugs directly and non-Google slugs to fallback
    class _FakeComposio:
        def __init__(self):
            self.seen: list[str] = []

        def execute(self, slug, args, *rest):
            self.seen.append(slug)
            return {"from_composio": slug}

        def connected(self):
            return {"notion": True}

    fb = _FakeComposio()
    hybrid = HybridAppBackend(direct, fallback=fb)
    assert hybrid.execute("NOTION_SEARCH", {"q": "roadmap"}) == {"from_composio": "NOTION_SEARCH"}
    assert fb.seen == ["NOTION_SEARCH"]
    assert hybrid.connected()["notion"] is True and hybrid.connected()["gmail"] is True
    db.close()


def test_local_first_ocr_extracts_pdf_and_docx_without_vendor_calls():
    from pypdf import PdfWriter

    fallback_calls: list[str] = []

    class _SpyFallback:
        def read(self, data: bytes, mime: str) -> OcrResult:
            fallback_calls.append(mime)
            return OcrResult(text="from-mistral-fallback", pages=1, pictured=(1,))

    ocr = LocalFirstOcr(fallback=_SpyFallback())

    # 1. Build valid local DOCX zip in memory -> MUST extract with 0 Mistral calls!
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>Term Sheet Summary</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Pre-money valuation $12M.</w:t></w:r></w:p></w:body></w:document>',
        )
    res_docx = ocr.read(buf.getvalue(), DOCX_MIME)
    assert "Term Sheet Summary" in res_docx.text and "$12M" in res_docx.text
    assert fallback_calls == []

    # 2. Blank scanned PDF (0 chars on page) MUST escalate to fallback
    pdf_buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.write(pdf_buf)
    res_scan = ocr.read(pdf_buf.getvalue(), PDF)
    assert res_scan.text == "from-mistral-fallback"
    assert fallback_calls == [PDF]

    # 3. Raster image MUST escalate to fallback
    img_mime = next(iter(IMAGE_TYPES))
    res_img = ocr.read(b"fake-png", img_mime)
    assert res_img.text == "from-mistral-fallback"
    assert fallback_calls == [PDF, img_mime]


def test_local_docker_sandbox_hardened_flags_and_execution(monkeypatch: pytest.MonkeyPatch):
    sb = LocalDockerSandbox(image="python:3.12-slim", memory="256m", cpus="0.5", pids_limit=64)
    cmd = sb.build_docker_cmd(Path("/host/in"), Path("/host/out"), Path("/host/run.py"))
    joined = " ".join(cmd)
    assert "--network none" in joined
    assert "--read-only" in joined
    assert "--cap-drop=ALL" in joined
    assert "--security-opt no-new-privileges" in joined
    assert "--pids-limit 64" in joined
    assert "ANTHROPIC_API_KEY" not in joined

    async def _fake_exec(*args, **kwargs):
        # Verify out_dir exists and simulate container writing an artifact file
        out_mount = [a for a in args if isinstance(a, str) and a.endswith(":/home/user/out:rw")][0]
        host_out = Path(out_mount.rsplit(":/home/user/out:rw", 1)[0])
        (host_out / "summary.txt").write_text("42", encoding="utf-8")

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"computed=42\n", b""

            def kill(self):
                pass

            async def wait(self):
                pass

        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    ran = asyncio.run(sb.run("print('computed=42')", [("input.csv", b"a,b\n1,2\n")], seconds=10))
    assert ran.error == ""
    assert "computed=42" in ran.stdout
    assert ran.made == [("summary.txt", b"42")]


def test_places_engine_haversine_ranking_and_intent_routing(tmp_path: Path):
    # Sanity check real Bengaluru coordinates: ARTGarage Jalahalli ~ (13.045, 77.545)
    assert 2.0 < haversine_km(13.045, 77.545, 13.028, 77.529) < 3.5

    class _FakeAsyncResp:
        def __init__(self, status_code: int, data: Any):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    class _FakePlacesHttp:
        async def get(self, url: str, params: dict | None = None, **_kw):
            q = (params or {}).get("q", "")
            if "nominatim" in url:
                if "ARTGarage" in q and "Zolo" not in q:
                    return _FakeAsyncResp(200, [{"lat": "13.0450", "lon": "77.5450", "display_name": "ARTGarage, HMT Estate, Jalahalli, Bengaluru"}])
                return _FakeAsyncResp(200, [
                    {"name": "Zolo Far", "lat": "12.9700", "lon": "77.6400", "display_name": "Indiranagar, Bengaluru"},
                    {"name": "Zolo Platinum City", "lat": "13.0300", "lon": "77.5300", "display_name": "Peenya, Bengaluru"},
                ])
            if "router.project-osrm.org" in url:
                return _FakeAsyncResp(200, {"routes": [{"distance": 3100.0, "duration": 420.0}]})
            return _FakeAsyncResp(404, {})

    journal = Journal(tmp_path / "j.jsonl")
    places = PlacesEngine(journal, http_client=_FakePlacesHttp())
    res = asyncio.run(places.search_nearby("Zolo stays", near="ARTGarage, Jalahalli"))
    # Ranked strictly nearest-first!
    assert [r["name"] for r in res["results"]] == ["Zolo Platinum City", "Zolo Far"]
    assert res["results"][0]["distance_km"] < 3.0

    dist = asyncio.run(places.distance("ARTGarage, Jalahalli", "Zolo Platinum City"))
    assert dist["ok"] is True and dist["drive_km"] == 3.1 and dist["drive_minutes"] == 7.0

    # IntentToolRouter routes 'nearest Zolos to ARTGarage' into places domain
    router = IntentToolRouter(threshold=4, max_tools=10)
    catalog = [
        {"name": "places_nearby", "description": "Find nearby places", "schema": {"type": "object"}},
        {"name": "places_distance", "description": "Compute distance", "schema": {"type": "object"}},
        {"name": "mail_search", "description": "Search Gmail", "schema": {"type": "object"}},
        {"name": "calendar_list", "description": "List events", "schema": {"type": "object"}},
        {"name": "phone_call", "description": "Make a call", "schema": {"type": "object"}},
        {"name": "card_create", "description": "Virtual card", "schema": {"type": "object"}},
    ]
    scoped, dec = router.route("Can you find me the nearest Zolos to ARTGarage and rank them?", catalog)
    assert "places" in dec.domains
    assert {"places_nearby", "places_distance"}.issubset({t["name"] for t in scoped})

    # Verify new config flags
    s = load(env={
        "TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e",
        "GOOGLE_CLIENT_ID": "gcid", "GOOGLE_CLIENT_SECRET": "gcsec",
        "ODYSSEUS_LOCAL_OCR": "on", "ODYSSEUS_SANDBOX": "docker",
    })
    assert s.google_client_id == "gcid" and s.local_ocr is True and s.sandbox_mode == "docker"
