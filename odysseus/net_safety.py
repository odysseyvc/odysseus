"""Unified SSRF, WHATWG URL-ambiguity, and connect-time IP pinning utilities."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})

METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("169.254.169.253"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
})

_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")
_RFC2765_XLATE = ipaddress.ip_network("::ffff:0:0/96")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_SPECIAL_V6_NETWORKS = (
    ipaddress.ip_network("100::/64"),      # Discard-only
    ipaddress.ip_network("2001:2::/48"),   # Benchmarking
    ipaddress.ip_network("2001:20::/28"),  # ORCHIDv2
    ipaddress.ip_network("fec0::/10"),     # Deprecated site-local
)
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")
_IDNA_DOTS = ("\u3002", "\uff0e", "\uff61")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_OCTAL_PART_RE = re.compile(r"^0[0-7]+$")


class URLSafetyError(ValueError):
    """Raised when a URL or resolved endpoint violates SSRF or syntax safety policy."""


def _rfc6052_ipv4(addr: ipaddress.IPv6Address, prefix_len: int) -> ipaddress.IPv4Address | None:
    """Extract embedded IPv4 from RFC 6052 NAT64 IPv6 addresses across /48, /56, /64, /96."""
    val = int(addr)
    if prefix_len == 96:
        return ipaddress.IPv4Address(val & 0xFFFFFFFF)
    if prefix_len == 64:
        return ipaddress.IPv4Address((val >> 24) & 0xFFFFFFFF)
    if prefix_len == 56:
        b = addr.packed
        return ipaddress.IPv4Address(bytes([b[7], b[9], b[10], b[11]]))
    if prefix_len == 48:
        b = addr.packed
        return ipaddress.IPv4Address(bytes([b[6], b[7], b[9], b[10]]))
    return None


def is_public_ip(ip_str: str) -> bool:
    """Return True iff `ip_str` is a routable public unicast IP (blocking CGNAT, metadata, and IPv6 tunnels)."""
    raw = str(ip_str or "").strip().split("%", 1)[0].strip("[]")
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr in METADATA_IPS:
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in _CGNAT_V4:
            return False
    elif isinstance(addr, ipaddress.IPv6Address):
        for net in _SPECIAL_V6_NETWORKS:
            if addr in net:
                return False
        if addr.ipv4_mapped is not None:
            return is_public_ip(str(addr.ipv4_mapped))
        if addr in _RFC2765_XLATE:
            return is_public_ip(str(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)))
        if addr.sixtofour is not None:
            return is_public_ip(str(addr.sixtofour))
        if addr.teredo is not None:
            srv, cli = addr.teredo
            return is_public_ip(str(srv)) and is_public_ip(str(cli))
        if addr in _NAT64_WELL_KNOWN:
            v4 = _rfc6052_ipv4(addr, 96)
            return v4 is not None and is_public_ip(str(v4))
        if addr in _NAT64_LOCAL:
            for plen in (48, 56, 64, 96):
                v4 = _rfc6052_ipv4(addr, plen)
                if v4 is not None and not is_public_ip(str(v4)):
                    return False
    return (
        addr.is_global
        and not addr.is_multicast
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _parse_inet_part(part: str) -> int:
    if part.startswith("0x"):
        return int(part, 16)
    if len(part) > 1 and part.startswith("0"):
        return int(part, 8)
    return int(part, 10)


def _is_obfuscated_ipv4_literal(host: str) -> ipaddress.IPv4Address | None:
    """Detect decimal, hex, or octal IPv4 forms (e.g. 2130706433, 0x7f000001, 0177.0.0.1)."""
    h = host.strip().lower()
    if not h:
        return None
    # Single integer or hex/octal literal
    if re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)", h):
        try:
            n = _parse_inet_part(h)
            if 0 <= n <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(n)
        except ValueError:
            pass
    # Dotted with hex/octal segments or <4 segments (e.g. 0177.0.0.1, 0x7f.0.0.1, 127.1)
    parts = h.split(".")
    if 2 <= len(parts) <= 4 and all(re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)", p) for p in parts):
        if any(p.startswith("0x") or _OCTAL_PART_RE.match(p) for p in parts) or len(parts) < 4:
            try:
                vals = [_parse_inet_part(p) for p in parts]
                last_max = 1 << (8 * (5 - len(vals)))
                if all(0 <= v <= 255 for v in vals[:-1]) and 0 <= vals[-1] < last_max:
                    ip_int = 0
                    for v in vals[:-1]:
                        ip_int = (ip_int << 8) | v
                    ip_int = (ip_int << (8 * (5 - len(vals)))) | vals[-1]
                    return ipaddress.IPv4Address(ip_int)
            except ValueError:
                pass
    return None


def check_authority_ambiguity(url: str) -> str | None:
    """Reject WHATWG vs urlsplit parser-differential tricks, userinfo, control chars, and dot spoofing."""
    raw = str(url or "")
    if not raw.strip():
        return "Empty URL."
    if _CONTROL_RE.search(raw):
        return "URL contains control characters."
    scheme_sep = raw.find("://")
    if scheme_sep <= 0:
        return "URL must include scheme:// authority."
    after_scheme = raw[scheme_sep + 3:]
    auth_end = len(after_scheme)
    for sep in ("/", "?", "#"):
        idx = after_scheme.find(sep)
        if 0 <= idx < auth_end:
            auth_end = idx
    authority = after_scheme[:auth_end]
    if not authority:
        return "URL authority cannot be empty."
    if "\\" in authority:
        return "URL authority contains backslash (parser differential)."
    if "@" in authority:
        return "URL userinfo (@) is not permitted."
    if "%" in authority:
        return "Percent-encoding in URL authority is not permitted."
    if any(ch.isspace() for ch in authority):
        return "Whitespace in URL authority is not permitted."
    if any(dot in authority for dot in _IDNA_DOTS):
        return "Unicode IDNA dot separator in hostname is not permitted."
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return "Malformed port in URL."
    return None


def validate_public_url(url: str, *, allow_http: bool = True, strict_dns: bool = False) -> str:
    """Validate URL syntax and enforce public-only non-metadata targets."""
    raw = str(url or "").strip()
    issue = check_authority_ambiguity(raw)
    if issue:
        raise URLSafetyError(issue)
    parsed = urlsplit(raw)
    allowed_schemes = ("http", "https") if allow_http else ("https",)
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        raise URLSafetyError(f"URL must begin with {'http:// or https://' if allow_http else 'https://'} and include a valid hostname.")

    host = parsed.hostname.lower().rstrip(".")
    if not host or host == "localhost" or host in METADATA_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise URLSafetyError(f"Blocked internal/private host: {host or raw}")

    obf = _is_obfuscated_ipv4_literal(host)
    if obf is not None:
        if not is_public_ip(str(obf)):
            raise URLSafetyError(f"Blocked non-public IP address: {host}")
        return raw

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not is_public_ip(host):
            raise URLSafetyError(f"Blocked non-public IP address: {host}")
        return raw

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if strict_dns:
            raise URLSafetyError(f"DNS resolution failed for {host}: {exc}") from exc
        return raw

    if strict_dns and not infos:
        raise URLSafetyError(f"No public addresses resolved for {host}")
    for info in infos:
        candidate = str(info[4][0])
        if not is_public_ip(candidate):
            raise URLSafetyError(f"Blocked hostname resolving to non-public IP: {host}")
    return raw


def redirect_target_from_response(response: httpx.Response) -> str | None:
    """Resolve redirect target from Location header cleanly even when next_request is None."""
    loc = response.headers.get("location")
    if not loc:
        nxt = getattr(response, "next_request", None)
        return str(nxt.url) if nxt is not None else None
    return urljoin(str(response.url), str(loc).strip())


class _SSRFGuardedAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve DNS at connect time, vet every IP, and dial the validated IP directly (no DNS TOCTOU)."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None):
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        clean_host = str(host or "").strip().lower().rstrip(".")
        if not clean_host or clean_host == "localhost" or clean_host in METADATA_HOSTS or clean_host.endswith(_BLOCKED_HOST_SUFFIXES):
            raise URLSafetyError(f"Blocked internal/private host at connect: {host}")

        # Literal or obfuscated IP
        obf = _is_obfuscated_ipv4_literal(clean_host)
        if obf is not None:
            if not is_public_ip(str(obf)):
                raise URLSafetyError(f"Blocked non-public IP at connect: {host}")
            return await self._inner.connect_tcp(str(obf), port, timeout=timeout, local_address=local_address, socket_options=socket_options)

        try:
            ipaddress.ip_address(clean_host.split("%", 1)[0])
            if not is_public_ip(clean_host):
                raise URLSafetyError(f"Blocked non-public IP at connect: {host}")
            return await self._inner.connect_tcp(clean_host, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
        except ValueError:
            pass

        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise URLSafetyError(f"No addresses resolved for {clean_host}")
        vetted: list[str] = []
        for info in infos:
            addr = str(info[4][0])
            if not is_public_ip(addr):
                raise URLSafetyError(f"Blocked hostname resolving to non-public IP: {clean_host}")
            if addr not in vetted:
                vetted.append(addr)

        last_exc: Exception | None = None
        for dial_ip in vetted[:8]:
            try:
                return await self._inner.connect_tcp(
                    dial_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except OSError as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise URLSafetyError(f"Failed to connect to vetted addresses for {clean_host}")

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        raise URLSafetyError("Unix domain socket connections are disabled by SSRF policy.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def create_ssrf_safe_async_client(**kwargs: Any) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` pinned to vetted public IPs at TCP connect time."""
    client = httpx.AsyncClient(**kwargs)
    transport = getattr(client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    if pool is not None and hasattr(pool, "_network_backend"):
        pool._network_backend = _SSRFGuardedAsyncNetworkBackend(pool._network_backend)
    return client
