"""Shared process-wide HTTP/2-capable AsyncClient pool."""
from __future__ import annotations

import asyncio
import importlib.util
from typing import Any

_HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None
_SHARED_HTTP_CLIENT: Any = None
DEFAULT_WARM_URLS: tuple[str, ...] = (
    "https://api.anthropic.com",
    "https://api.openai.com",
    "https://api.exa.ai",
    "https://api.telegram.org",
)


def get_shared_http_client() -> Any:
    """Process-wide pooled HTTP/2+keepalive AsyncClient shared across providers and workers."""
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is None or getattr(_SHARED_HTTP_CLIENT, "is_closed", False):
        import httpx
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=120.0,
            http2=_HTTP2_AVAILABLE,
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=128, keepalive_expiry=120.0),
        )
    return _SHARED_HTTP_CLIENT


async def warm_http_pools(
    urls: tuple[str, ...] = DEFAULT_WARM_URLS,
    *,
    client: Any = None,
    timeout_s: float = 3.0,
) -> dict[str, bool]:
    """Best-effort concurrent TLS/HTTP2 handshake pre-warming for hot API origins."""
    target = client if client is not None else get_shared_http_client()
    timeout = max(0.2, float(timeout_s))

    async def _probe(url: str) -> tuple[str, bool]:
        try:
            await asyncio.wait_for(target.head(url), timeout)
            return url, True
        except Exception:
            return url, False

    results = await asyncio.gather(*(_probe(u) for u in urls), return_exceptions=False)
    return dict(results)


async def close_shared_http_client() -> None:
    """Close and reset the process-wide pooled AsyncClient."""
    global _SHARED_HTTP_CLIENT
    client, _SHARED_HTTP_CLIENT = _SHARED_HTTP_CLIENT, None
    if client is not None and hasattr(client, "aclose"):
        try:
            await client.aclose()
        except Exception:
            pass
