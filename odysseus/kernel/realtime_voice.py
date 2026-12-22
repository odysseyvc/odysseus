"""Realtime Bidirectional Voice Broker (`RealtimeVoiceBroker`).

Manages low-latency full-duplex voice sessions across OpenAI WebRTC Realtime,
Gemini Native Audio signed relay, xAI Grok Voice signed relay, and universal
WebSocket STT/TTS fallback — with instant server-side barge-in cancellation
and streaming sentence chunking:

  * Zero raw key exposure  NEVER returns API keys to clients; issues either
                           short-lived provider ephemeral secrets or HMAC-signed
                           server relay tokens (300s TTL)
  * Instant barge-in       `handle_barge_in(voice_sid)` cancels any running
                           asyncio turn task immediately and resets session state
  * Bounded audio ingress  enforces `MAX_AUDIO_BYTES` (4 MB) fail-closed
  * Clean TTS chunking     `split_spoken_sentences(...)` strips code blocks,
                           URLs, and markdown noise for natural speech output
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any, Awaitable, Callable

from ..gate import ALLOW
from ..journal import Journal
from .registry import READ, CapabilityRegistry, CapabilitySpec

MAX_AUDIO_BYTES = 4 * 1024 * 1024
VOICE_PROVIDERS = ("openai", "gemini", "xai", "duplex_ws")
RELAY_TTL_S = 300

_FENCE_RE = re.compile(r"```[\s\S]*?```", re.M)
_URL_RE = re.compile(r"https?://\S+", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_INLINE_MD_RE = re.compile(r"[*_`#>]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")

PROMPT = (
    "Realtime Bidirectional Voice & Desktop Co-Pilot. Use `voice_copilot_status` to inspect active full-duplex "
    "voice sessions, configured realtime audio providers, barge-in metrics, and connected 1-hotkey laptop co-pilot devices."
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def split_spoken_sentences(text: str, *, max_chars: int = 900) -> list[str]:
    """Strip markdown/code/URLs and split text into streaming TTS sentence chunks."""
    raw = str(text or "")
    if not raw.strip():
        return []
    cleaned = _FENCE_RE.sub(" ", raw)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _INLINE_MD_RE.sub("", cleaned)
    raw_parts = _SENTENCE_SPLIT_RE.split(cleaned)
    out: list[str] = []
    used = 0
    cap = max(1, int(max_chars or 900))
    for part in raw_parts:
        sent = " ".join(part.split()).strip()
        if not sent:
            continue
        if used + len(sent) > cap:
            remaining = cap - used
            if remaining > 20 and not out:
                out.append(sent[:remaining].rsplit(" ", 1)[0].strip())
            break
        out.append(sent)
        used += len(sent) + 1
    return out


class RealtimeVoiceBroker:
    """Negotiates ephemeral/signed full-duplex voice sessions and manages barge-in."""

    def __init__(
        self,
        journal: Journal,
        *,
        openai_api_key: str = "",
        gemini_api_key: str = "",
        xai_api_key: str = "",
        voice_backend: Any = None,
        http_post: Callable[..., Awaitable[tuple[int, dict[str, Any]]]] | None = None,
        signing_secret: str = "",
        clock: Callable[[], float] = time.time,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._journal = journal
        self._openai_key = str(openai_api_key or "").strip()
        self._gemini_key = str(gemini_api_key or "").strip()
        self._xai_key = str(xai_api_key or "").strip()
        self._voice_backend = voice_backend
        self._http_post = http_post
        self._signing_key = (str(signing_secret or "").strip() or secrets.token_hex(32)).encode("utf-8")
        self._clock = clock
        self._now = now
        self._sessions: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._total_barge_ins = 0

    def available_providers(self) -> list[str]:
        providers: list[str] = []
        if self._openai_key:
            providers.append("openai")
        if self._gemini_key:
            providers.append("gemini")
        if self._xai_key:
            providers.append("xai")
        providers.append("duplex_ws")
        return providers

    def _mint_relay_token(self, voice_sid: str, provider: str) -> str:
        exp = int(self._clock()) + RELAY_TTL_S
        payload = json.dumps(
            {"sid": voice_sid, "provider": provider, "exp": exp},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
        sig = hmac.new(self._signing_key, b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    def verify_relay_token(self, token: str) -> dict[str, Any] | None:
        raw = str(token or "").strip()
        if "." not in raw:
            return None
        b64, sig = raw.split(".", 1)
        expected = hmac.new(self._signing_key, b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        try:
            pad = "=" * ((4 - len(b64) % 4) % 4)
            data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict) or int(data.get("exp") or 0) < int(self._clock()):
            return None
        return data

    async def _default_post(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        import httpx
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(url, headers=headers, json=body)
            try:
                data = r.json()
            except ValueError:
                data = {}
            return r.status_code, data if isinstance(data, dict) else {}

    async def create_session(
        self,
        *,
        preferred_provider: str = "auto",
        voice: str = "verse",
        instructions: str = "",
    ) -> dict[str, Any]:
        voice_sid = "vs_" + secrets.token_hex(8)
        avail = self.available_providers()
        pref = str(preferred_provider or "auto").strip().lower()
        if pref in avail:
            order = [pref] + [p for p in avail if p != pref]
        else:
            order = list(avail)

        session_info: dict[str, Any] | None = None
        for prov in order:
            if prov == "openai" and self._openai_key:
                post = self._http_post or self._default_post
                body: dict[str, Any] = {
                    "model": "gpt-4o-realtime-preview",
                    "voice": voice or "verse",
                    "turn_detection": {"type": "server_vad", "silence_duration_ms": 500},
                }
                if instructions:
                    body["instructions"] = str(instructions)[:2000]
                try:
                    code, data = await post(
                        "https://api.openai.com/v1/realtime/sessions",
                        {"Authorization": f"Bearer {self._openai_key}", "Content-Type": "application/json"},
                        body,
                    )
                    secret = str(((data.get("client_secret") or {}).get("value")) or "").strip()
                    if code < 400 and secret:
                        session_info = {
                            "mode": "webrtc_realtime",
                            "provider": "openai",
                            "ephemeral_token": secret,
                            "voice_sid": voice_sid,
                            "barge_in": True,
                            "realtime_ready": True,
                            "turn_detection": {"type": "server_vad", "silence_duration_ms": 500},
                        }
                        break
                    self._journal.write("realtime_voice", action="mint_fallback", provider="openai", status=code)
                except Exception as e:
                    self._journal.write("realtime_voice", action="mint_fallback", provider="openai", error=type(e).__name__)
            elif prov == "gemini" and self._gemini_key:
                relay = self._mint_relay_token(voice_sid, "gemini")
                session_info = {
                    "mode": "duplex_ws_relay",
                    "provider": "gemini",
                    "model": "gemini-2.5-flash-native-audio-preview",
                    "ws_url": "/app/ws",
                    "voice_sid": voice_sid,
                    "relay_token": relay,
                    "barge_in": True,
                    "realtime_ready": True,
                }
                break
            elif prov == "xai" and self._xai_key:
                relay = self._mint_relay_token(voice_sid, "xai")
                session_info = {
                    "mode": "duplex_ws_relay",
                    "provider": "xai",
                    "model": "grok-voice",
                    "ws_url": "/app/ws",
                    "voice_sid": voice_sid,
                    "relay_token": relay,
                    "barge_in": True,
                    "realtime_ready": True,
                }
                break
            elif prov == "duplex_ws":
                session_info = {
                    "mode": "duplex_ws_speech",
                    "provider": "duplex_ws",
                    "ws_url": "/app/ws",
                    "voice_sid": voice_sid,
                    "barge_in": True,
                    "realtime_ready": True,
                    "stt_ready": self._voice_backend is not None and hasattr(self._voice_backend, "hear"),
                }
                break

        if session_info is None:
            session_info = {
                "mode": "duplex_ws_speech",
                "provider": "duplex_ws",
                "ws_url": "/app/ws",
                "voice_sid": voice_sid,
                "barge_in": True,
                "realtime_ready": True,
                "stt_ready": self._voice_backend is not None and hasattr(self._voice_backend, "hear"),
            }

        now_ts = self._clock()
        self._sessions[voice_sid] = {
            "voice_sid": voice_sid,
            "provider": session_info["provider"],
            "mode": session_info["mode"],
            "voice": voice or "verse",
            "state": "listening",
            "active_turn_id": "",
            "turns_count": 0,
            "interrupted_count": 0,
            "started_at": self._now().replace(microsecond=0).isoformat(),
            "last_activity_at": now_ts,
        }
        self._journal.write(
            "realtime_voice",
            action="session_start",
            voice_sid=voice_sid,
            provider=session_info["provider"],
            mode=session_info["mode"],
        )
        return session_info

    def mark_turn_started(self, voice_sid: str, turn_id: str = "") -> None:
        sess = self._sessions.get(voice_sid)
        if sess is not None:
            sess["state"] = "thinking"
            sess["active_turn_id"] = turn_id or secrets.token_hex(4)
            sess["turns_count"] = int(sess.get("turns_count") or 0) + 1
            sess["last_activity_at"] = self._clock()

    def bind_turn_task(self, voice_sid: str, task: asyncio.Task[Any]) -> None:
        prev = self._tasks.get(voice_sid)
        if prev is not None and prev is not task and not prev.done():
            prev.cancel()
        self._tasks[voice_sid] = task
        sess = self._sessions.get(voice_sid)
        if sess is not None:
            sess["state"] = "speaking"
            sess["last_activity_at"] = self._clock()

    def handle_barge_in(self, voice_sid: str) -> dict[str, Any]:
        sid = str(voice_sid or "").strip()
        task = self._tasks.pop(sid, None)
        cancelled = False
        if task is not None and not task.done():
            task.cancel()
            cancelled = True
        sess = self._sessions.get(sid)
        interrupted_count = 0
        if sess is not None:
            sess["state"] = "interrupted"
            sess["interrupted_count"] = int(sess.get("interrupted_count") or 0) + 1
            interrupted_count = sess["interrupted_count"]
            sess["active_turn_id"] = ""
            sess["state"] = "listening"
            sess["last_activity_at"] = self._clock()
        self._total_barge_ins += 1
        self._journal.write("realtime_voice", action="barge_in", voice_sid=sid, cancelled=cancelled)
        return {
            "ok": True,
            "voice_sid": sid,
            "cancelled_task": cancelled,
            "interrupted_count": interrupted_count,
            "state": "listening",
        }

    async def transcribe_audio_chunk(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.webm",
        vocabulary: list[str] | None = None,
    ) -> tuple[bool, str]:
        if not audio_bytes:
            return False, "Audio chunk is empty."
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            return False, f"Audio chunk exceeds maximum allowed size ({MAX_AUDIO_BYTES} bytes)."
        if self._voice_backend is None or not hasattr(self._voice_backend, "hear"):
            return False, "No server STT backend configured; use browser speech recognition."
        try:
            text = await asyncio.to_thread(self._voice_backend.hear, audio_bytes, filename, list(vocabulary or []))
            return True, str(text or "").strip()
        except Exception as e:
            self._journal.write("realtime_voice", action="stt_error", error=type(e).__name__)
            return False, f"Transcription failed ({type(e).__name__})."

    async def synthesize_sentence(self, text: str) -> bytes | None:
        clean = " ".join(str(text or "").split()).strip()
        if not clean or self._voice_backend is None or not hasattr(self._voice_backend, "say"):
            return None
        try:
            audio = await asyncio.to_thread(self._voice_backend.say, clean)
            return bytes(audio) if audio else None
        except Exception as e:
            self._journal.write("realtime_voice", action="tts_error", error=type(e).__name__)
            return None

    def end_session(self, voice_sid: str) -> dict[str, Any]:
        sid = str(voice_sid or "").strip()
        task = self._tasks.pop(sid, None)
        if task is not None and not task.done():
            task.cancel()
        removed = self._sessions.pop(sid, None)
        self._journal.write("realtime_voice", action="session_end", voice_sid=sid, existed=removed is not None)
        return {"ok": True, "voice_sid": sid, "ended": removed is not None}

    def status_snapshot(self, companion: Any = None) -> dict[str, Any]:
        snap: dict[str, Any] = {
            "active_sessions": len(self._sessions),
            "available_providers": self.available_providers(),
            "total_barge_ins": self._total_barge_ins,
            "stt_ready": self._voice_backend is not None and hasattr(self._voice_backend, "hear"),
            "tts_ready": self._voice_backend is not None and hasattr(self._voice_backend, "say"),
            "sessions": [
                {
                    "voice_sid": s["voice_sid"],
                    "provider": s["provider"],
                    "mode": s["mode"],
                    "state": s["state"],
                    "turns_count": s["turns_count"],
                    "interrupted_count": s["interrupted_count"],
                }
                for s in list(self._sessions.values())[-10:]
            ],
        }
        if companion is not None and hasattr(companion, "hotkey_stats"):
            snap["desktop_copilot"] = companion.hotkey_stats()
        return snap

    def register_into(self, reg: CapabilityRegistry, *, companion: Any = None) -> None:
        async def _status(_args: dict[str, Any]) -> dict[str, Any]:
            return _ok(json.dumps(self.status_snapshot(companion=companion), ensure_ascii=False, indent=2))

        reg.register(CapabilitySpec(
            name="voice_copilot_status",
            description="Check live realtime bidirectional voice sessions, configured audio providers, barge-in metrics, and connected 1-hotkey laptop co-pilot devices.",
            schema={"type": "object", "properties": {}},
            handler=_status,
            risk=READ,
            decide=ALLOW,
        ))
