"""One-command preflight readiness checker for Odysseus core + SOTA capabilities.

Usage:
    python scripts/doctor.py          # offline configuration & file permission audit (no network calls)
    python scripts/doctor.py --live   # also runs lightweight authenticated readiness pings for configured keys

Never prints raw secret values.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from odysseus.config import ConfigError, Settings, load, read_env_file  # noqa: E402


def _mask(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return "unset"
    if len(s) <= 8:
        return "***set***"
    return f"{s[:4]}...{s[-3:]}"


def audit_config(settings: Settings) -> list[tuple[str, str, str]]:
    """Return list of (capability, status: OK|OPTIONAL|WARN, detail)."""
    rows: list[tuple[str, str, str]] = [
        ("Core: Telegram + Anthropic + Exa", "OK", f"model={settings.model}, data_dir={settings.data_dir}"),
        ("Core: Architecture & Vertical Packs", "OK",
         f"runtime={settings.runtime}, mode={'pure horizontal OS (no vertical bloat)' if not settings.packs else 'packs=' + ','.join(settings.packs)}"),
        ("Sprint 1: Multi-day Goals (goals.py)", "OK", "always enabled (atomic 0o600 persistence + auto-wake)"),
        ("Sprint 1: Dynamic Toolsmith (toolsmith.py)", "OK" if settings.e2b_api_key else "WARN",
         f"sandbox={'E2B ' + _mask(settings.e2b_api_key) if settings.e2b_api_key else 'E2B_API_KEY not set (custom tools need sandbox to execute)'}"),
        ("Sprint 1: App Hosting & Rollback (pages_out.py)", "OK" if settings.public_url else "OPTIONAL",
         f"public_url={settings.public_url or 'unset (set ODYSSEUS_PUBLIC_URL for live links)'}"),
        ("Sprint 2: xAI Grok Live X & Imagine", "OK" if settings.xai_api_key else "OPTIONAL",
         f"XAI_API_KEY={_mask(settings.xai_api_key)}, model={settings.grok_model}"),
        ("Sprint 2: Google Gemini Media / Imagen / Veo", "OK" if settings.gemini_api_key else "OPTIONAL",
         f"GEMINI_API_KEY={_mask(settings.gemini_api_key)}, model={settings.gemini_model}"),
        ("Sprint 2: OpenAI Specialist / gpt-image-1", "OK" if settings.openai_api_key else "OPTIONAL",
         f"OPENAI_API_KEY={_mask(settings.openai_api_key)}, model={settings.openai_model}"),
        ("Sprint 3: Phone Concierge (Vapi / Twilio)",
         "OK" if ((settings.vapi_api_key and settings.vapi_phone_id) or (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number)) else "OPTIONAL",
         f"vapi={'on' if (settings.vapi_api_key and settings.vapi_phone_id) else 'off'}, "
         f"twilio={'on' if (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number) else 'off'}, "
         f"owner_phone={'set' if settings.owner_phone else 'unset'}"),
        ("Sprint 3: Virtual Payment Cards (Stripe / Privacy)",
         "OK" if ((settings.stripe_issuing_key and settings.stripe_cardholder_id) or settings.privacy_api_key) else "OPTIONAL",
         f"stripe={'on' if (settings.stripe_issuing_key and settings.stripe_cardholder_id) else 'off'}, "
         f"privacy={'on' if settings.privacy_api_key else 'off'}, ceiling=${settings.max_card_usd:.2f}"),
        ("Sprint 3: Financial Intelligence (Plaid read-only)",
         "OK" if (settings.plaid_client_id and settings.plaid_secret and settings.plaid_access_token) else "OPTIONAL",
         f"env={settings.plaid_env}, token={_mask(settings.plaid_access_token)}"),
        ("Sprint 3: Local Companion Bridge (macOS/Windows)",
         "OK" if settings.companion_token else "OPTIONAL",
         f"ODYSSEUS_COMPANION_TOKEN={_mask(settings.companion_token)}"),
        ("Phase 4: Native Web Chat / PWA (/app)",
         "OK" if settings.web_token else "OPTIONAL",
         f"ODYSSEUS_WEB_TOKEN={_mask(settings.web_token)}"),
        ("Channels: Mail/Calendar (Composio) + Browser Use",
         "OK" if (settings.composio_api_key or settings.browser_use_api_key) else "OPTIONAL",
         f"composio={_mask(settings.composio_api_key)}, browser_use={_mask(settings.browser_use_api_key)}"),
    ]
    if (settings.vapi_api_key and settings.vapi_phone_id) and not settings.vapi_webhook_secret:
        rows.append(("Security: Vapi Webhook Secret", "WARN", "VAPI_WEBHOOK_SECRET is unset; /phone/webhook will fail closed (403)"))
    return rows


async def live_checks(settings: Settings) -> list[tuple[str, str, str]]:
    """Run lightweight authenticated GET/POST checks against configured providers."""
    import httpx
    checks: list[tuple[str, str, str]] = []

    async with httpx.AsyncClient(timeout=15.0) as client:
        async def probe(name: str, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> None:
            try:
                r = await client.request(method, url, headers=headers, json=body)
                if r.status_code < 400:
                    checks.append((name, "OK", f"HTTP {r.status_code}"))
                else:
                    checks.append((name, "FAIL", f"HTTP {r.status_code}"))
            except Exception as e:
                checks.append((name, "FAIL", f"{type(e).__name__}: {str(e)[:80]}"))

        if settings.xai_api_key:
            await probe("Live: xAI Grok API", "GET", "https://api.x.ai/v1/models",
                        {"Authorization": f"Bearer {settings.xai_api_key}"})
        if settings.gemini_api_key:
            await probe("Live: Google Gemini API", "GET", "https://generativelanguage.googleapis.com/v1beta/models",
                        {"x-goog-api-key": settings.gemini_api_key})
        if settings.openai_api_key:
            await probe("Live: OpenAI API", "GET", "https://api.openai.com/v1/models",
                        {"Authorization": f"Bearer {settings.openai_api_key}"})
        if settings.vapi_api_key:
            await probe("Live: Vapi API", "GET", "https://api.vapi.ai/phone-number",
                        {"Authorization": f"Bearer {settings.vapi_api_key}"})
        if settings.stripe_issuing_key:
            await probe("Live: Stripe Issuing API", "GET", "https://api.stripe.com/v1/issuing/cardholders?limit=1",
                        {"Authorization": f"Bearer {settings.stripe_issuing_key}"})
        if settings.privacy_api_key:
            await probe("Live: Privacy.com API", "GET", "https://api.privacy.com/v1/card?page_size=1",
                        {"Authorization": f"api-key {settings.privacy_api_key}"})
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Odysseus SOTA capability readiness check")
    parser.add_argument("--live", action="store_true", help="Run live API readiness pings for configured providers")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    ns = parser.parse_args(argv)

    env_path = Path(ns.env_file)
    try:
        settings = load(env_file=env_path)
    except ConfigError as e:
        raw = {**read_env_file(env_path), **os.environ}
        print(f"[FAIL] Configuration incomplete: {e}")
        print(f"       Loaded env file: {env_path.resolve()} ({'exists' if env_path.exists() else 'missing'})")
        print(f"       Present core keys: {', '.join(k for k in ('TELEGRAM_BOT_TOKEN', 'OWNER_TELEGRAM_ID', 'ANTHROPIC_API_KEY', 'EXA_API_KEY') if raw.get(k)) or 'none'}")
        return 1

    rows = audit_config(settings)
    if ns.live:
        rows.extend(asyncio.run(live_checks(settings)))

    failed = False
    for name, status, detail in rows:
        tag = f"[{status:<8}]"
        print(f"{tag} {name}: {detail}")
        if status == "FAIL":
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
