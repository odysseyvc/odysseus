"""Tests for the Unified API Key Expiry & Credit Exhaustion Watchdog."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from odysseus.commands import dispatch_command
from odysseus.config import Settings
from odysseus.journal import Journal, Ledger
from odysseus.kernel.api_health import ApiHealthMonitor, classify_provider_error
from odysseus.ocr import MistralOcr, OcrError, PDF, ReductoOcr
from odysseus.sandbox import CodeRunner, _result
from odysseus.search import make_search_handler
from odysseus.voice import MistralVoice, VoiceError


def test_classify_provider_error_auth_credits_and_non_matching():
    assert classify_provider_error("anthropic", "Error code: 400 - credit balance is too low to access the Anthropic API")[0] == "credits_exhausted"
    assert classify_provider_error("exa", "HTTP 402 Payment Required: credits depleted")[0] == "credits_exhausted"
    assert classify_provider_error("openai", "429 insufficient_quota")[0] == "credits_exhausted"
    assert classify_provider_error("mistral", "401 Unauthorized")[0] == "auth_expired"
    assert classify_provider_error("meta_whatsapp", '{"error": {"message": "Session has expired", "code": 190}}', status_code=403)[0] == "auth_expired"
    assert classify_provider_error("reducto", "HTTP 403: Invalid API key")[0] == "auth_expired"
    # Normal website 403 or Exa archive feature 403 or transient 500 must NOT trip key expiry.
    assert classify_provider_error("exa", "HTTP 403 forbidden by target domain", status_code=403) is None
    assert classify_provider_error("anthropic", "500 Internal Server Error", status_code=500) is None
    assert classify_provider_error("e2b", TimeoutError("timed out")) is None


async def test_api_health_monitor_persistence_cooldown_recovery_and_telegram_failover(tmp_path):
    now = [1000.0]
    primary_sent, tg_sent = [], []
    journal = Journal(tmp_path / "j.jsonl")

    async def send(msg: str) -> None:
        primary_sent.append(msg)

    async def tg(msg: str) -> None:
        tg_sent.append(msg)

    mon = ApiHealthMonitor(tmp_path / "api_health.json", journal, send, fallback_send=tg, clock=lambda: now[0])
    msg1 = mon.report_error("exa", "402 credits depleted")
    await mon.wait()
    assert msg1 and "Exa Web Search credits are exhausted" in msg1
    assert len(primary_sent) == 1 and tg_sent == []

    # Cooldown suppresses duplicate alert within 12h, even across restart.
    now[0] += 600.0
    mon.report_error("exa", "402 credits depleted")
    await mon.wait()
    assert len(primary_sent) == 1

    mon2 = ApiHealthMonitor(tmp_path / "api_health.json", journal, send, fallback_send=tg, clock=lambda: now[0])
    assert mon2.degraded()[0][0] == "exa"
    mon2.report_error("exa", "402 credits depleted")
    await mon2.wait()
    assert len(primary_sent) == 1

    # WhatsApp/Vobiz failures automatically route alerts via Telegram!
    mon2.report_error("vobiz", "HTTP 401 Invalid Auth", status_code=401)
    await mon2.wait()
    assert len(tg_sent) == 1 and "Vobiz WhatsApp" in tg_sent[0]

    # Recovery clears state so a later outage alerts cleanly.
    mon2.report_ok("exa")
    assert all(svc != "exa" for svc, _ in mon2.degraded())
    mon2.report_low_balance("vobiz", 145.5)
    await mon2.wait()
    assert len(tg_sent) == 2 and "145.50" in tg_sent[1]


async def test_probe_all_detects_expired_keys_low_vobiz_balance_and_commands(tmp_path):
    sent, tg_sent = [], []
    journal = Journal(tmp_path / "j.jsonl")
    mon = ApiHealthMonitor(tmp_path / "api_health.json", journal, lambda m: _append(sent, m), fallback_send=lambda m: _append(tg_sent, m))

    class Resp:
        def __init__(self, status_code: int, text: str = "", data: dict | None = None):
            self.status_code, self.text, self._data = status_code, text, data or {}

        def json(self):
            return self._data

    class FakeHttp:
        async def post(self, url, headers=None, json=None):
            return Resp(401, '{"error":{"type":"authentication_error","message":"invalid x-api-key"}}')

        async def get(self, url, headers=None):
            if "mistral.ai" in url:
                return Resp(200, "ok", {"data": []})
            if "api.vobiz.ai" in url:
                return Resp(200, "ok", {"balance": "95.00"})
            if "graph.facebook.com" in url:
                return Resp(200, "ok", {"data": []})
            return Resp(200, "ok", {})

    settings = Settings(
        telegram_token="t", owner_id=1, anthropic_api_key="bad-key", exa_api_key="e",
        mistral_api_key="m", whatsapp_token="wa", vobiz_auth_id="MA1", vobiz_auth_token="vt",
        data_dir=tmp_path,
    )
    res = await mon.probe_all(settings, http_client=FakeHttp())
    await mon.wait()
    assert res["anthropic"] == "degraded" and res["mistral"] == "ok" and res["vobiz"] == "low_balance"
    assert any("Anthropic" in m for m in sent) and any("Vobiz WhatsApp" in m for m in tg_sent)

    class FakeChat:
        def __init__(self):
            self.sent = []

        async def send(self, txt):
            self.sent.append(txt)

    conv = SimpleNamespace(
        busy=False,
        _jobs=lambda: {},
        _bg_waiting=[],
        _watches=None,
        _schedule=None,
        _memory=None,
        _now=lambda: __import__("datetime").datetime(2026, 12, 16, 12, 0),
        _journal=journal,
        api_health=mon,
    )
    chat = FakeChat()
    assert await dispatch_command(conv, "/status", "/status", chat) is True
    assert "API health:" in chat.sent[-1] and "Anthropic" in chat.sent[-1]
    assert await dispatch_command(conv, "/health", "/health", chat) is True
    assert "Vobiz WhatsApp" in chat.sent[-1]


async def _append(lst: list[str], msg: str) -> None:
    lst.append(msg)


async def test_inline_error_surfacing_across_search_ocr_reducto_voice_and_sandbox(tmp_path):
    alerts = []
    journal = Journal(tmp_path / "j.jsonl")
    mon = ApiHealthMonitor(tmp_path / "api_health.json", journal, lambda m: _append(alerts, m))

    class BadSpec:
        description = "d"
        input_schema = {"type": "object"}

        def execute(self, args):
            raise RuntimeError("HTTP 402 Payment Required: credits depleted")

        def format(self, result):
            return ""

    h = make_search_handler(BadSpec(), journal, api_health=mon)
    out = await h({"query": "acme"})
    assert out["is_error"] and "Exa Web Search credits are exhausted" in out["content"][0]["text"]

    ocr = MistralOcr("bad", api_health=mon)
    ocr._client = SimpleNamespace(ocr=SimpleNamespace(process=lambda **kw: (_ for _ in ()).throw(RuntimeError("401 Unauthorized"))))
    with pytest.raises(OcrError, match="Mistral"):
        ocr.read(b"%PDF", PDF)

    # Reducto auth/credit failure records reducto degradation and falls back cleanly.
    reducto = ReductoOcr("bad", fallback=SimpleNamespace(read=lambda d, m: SimpleNamespace(text="ok", pages=1, pictured=())), api_health=mon)
    import httpx
    orig_client = httpx.Client

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            return SimpleNamespace(status_code=402, text="Payment Required: insufficient credits")

    httpx.Client = FakeClient
    try:
        res = reducto.read(b"%PDF", PDF)
        assert res.text == "ok"
        assert any(svc == "reducto" for svc, _ in mon.degraded())
    finally:
        httpx.Client = orig_client

    mv = MistralVoice("bad", api_health=mon)
    mv._client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(complete=lambda **kw: (_ for _ in ()).throw(RuntimeError("402 insufficient credits")))))
    with pytest.raises(VoiceError, match="Mistral"):
        mv.hear(b"ogg", "v.ogg", [])

    class BadBackend:
        documents = False
        lasting = False

        async def run(self, code, files, run_s):
            raise RuntimeError("402 credit balance too low")

    runner = CodeRunner(BadBackend(), journal, Ledger(journal), 100.0, api_health=mon)
    res_code = await runner.handlers(None)["run_code"]({"code": "print(1)"})
    assert res_code["is_error"] and "E2B Code Sandbox" in res_code["content"][0]["text"]
    await mon.wait()


async def test_x_mcpapp_402_reports_to_api_health_and_vobiz_channel_probe(tmp_path):
    from odysseus.mcpapp import McpApp

    sent = []
    journal = Journal(tmp_path / "j.jsonl")

    async def send(msg: str) -> None:
        sent.append(msg)

    mon = ApiHealthMonitor(tmp_path / "api_health.json", journal, send)

    class _X402Backend:
        async def list_tools(self):
            return [{"name": "search_posts_recent", "description": "search", "inputs": {"type": "object"}, "labels": {"read_only_hint": True}}]

        async def call(self, name, arguments):
            raise RuntimeError('{"status":402,"detail":"credits depleted","title":"Payment Required"}')

    xapp = McpApp("x", _X402Backend(), journal)
    xapp.api_health = mon
    h = xapp.handlers()
    await h["x_find"]({})
    err_res = await h["x_run"]({"tool": "search_posts_recent", "arguments": {"query": "robotics"}})
    await mon.wait()
    assert err_res.get("is_error") and "web_search" in err_res["content"][0]["text"]
    assert any(svc == "x" and info.get("status") == "credits_exhausted" for svc, info in mon.degraded())
    assert any("X (Twitter) API credits are exhausted" in m for m in sent)

    # Probe checks Template endpoint when vobiz_channel_id is configured
    seen_urls = []

    class _Resp:
        def __init__(self, status_code: int, data=None):
            self.status_code, self._data, self.text = status_code, data or {}, "ok"

        def json(self):
            return self._data

    class _Http:
        async def post(self, url, headers=None, json=None):
            return _Resp(200)

        async def get(self, url, headers=None):
            seen_urls.append(url)
            return _Resp(200, {"items": []})

    s = Settings(telegram_token="t", owner_id=1, anthropic_api_key="", exa_api_key="", vobiz_auth_id="MA99", vobiz_auth_token="vt", vobiz_channel_id="chan-99", data_dir=tmp_path)
    out = await mon.probe_all(s, http_client=_Http())
    assert out["vobiz"] == "ok" and seen_urls == ["https://api.vobiz.ai/api/v1/Account/MA99/WhatsApp/Channel/chan-99/Template/"]

    # Scorecard computes WhatsApp delivery rate & error buckets cleanly
    from odysseus.kernel.scorecard import compute_journal_scorecard, format_journal_scorecard, generate_regression_stubs
    now = 1_800_000_000.0
    rep = compute_journal_scorecard([
        {"ts": now - 10, "kind": "wa_out", "route": "vobiz"},
        {"ts": now - 9, "kind": "wa_status", "status": "delivered"},
        {"ts": now - 8, "kind": "wa_status", "status": "failed", "code": 131047, "why": "window expired"},
        {"ts": now - 7, "kind": "api_health_alert", "service": "x"},
        {"ts": now - 6, "kind": "error", "where": "vobiz.send", "status": 400, "message": "refused"},
    ], now_ts=now)
    assert rep["wa_delivered"] == 1 and rep["wa_failed"] == 1 and rep["wa_delivery_rate_pct"] == 50.0 and rep["api_health_alerts"] == 1
    formatted = format_journal_scorecard(rep, days=7)
    assert "WhatsApp & Health" in formatted and "Error buckets" in formatted
    assert "test_regression_" in generate_regression_stubs(rep)
