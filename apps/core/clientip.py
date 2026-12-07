"""Client IP resolution for rate limits, lockouts, and audit hashes.

Topology (k3s): Cloudflare -> klipper svclb (SNATs every connection to a
10.42.x.x pod address) -> Traefik (trusts forwarded headers from 10.42/16) ->
gunicorn (REMOTE_ADDR = Traefik pod). Because of the SNAT, neither Traefik nor
the app can tell by source address whether a request came from Cloudflare, so
Cloudflare's headers are trusted only when the request also carries the
origin secret that a Cloudflare Transform Rule injects (see
CloudflareOriginMiddleware). Modes (settings.CLIENT_IP_MODE):

- "cloudflare": CF-Connecting-IP (set by Cloudflare, overwriting any client
  value). Requests without the origin secret never reach views (403).
- "proxy": if REMOTE_ADDR is a trusted proxy, walk X-Forwarded-For from the right, skipping
  settings.TRUSTED_PROXY_CIDRS; the first untrusted hop is the client.
- "direct": REMOTE_ADDR only (dev / no proxy).

The result is always a syntactically valid IP (axes stores it in an inet
column). IPv6 clients collapse to their /64 network address, since one
subscriber usually controls a whole /64.
"""

import ipaddress
from functools import lru_cache

from django.conf import settings
from django.http import HttpRequest

FALLBACK = "0.0.0.0"


def _parse(value: str):
    value = (value or "").strip().strip('"')
    if value.startswith("[") and "]" in value:  # [v6]:port
        value = value[1 : value.index("]")]
    elif value.count(":") == 1:  # v4:port
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


_GLOBAL_V6 = ipaddress.ip_network("2000::/3")


def _canonical(addr) -> str:
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        # Only public (global unicast) v6 collapses to its /64: an ISP hands a
        # subscriber a whole /64. Private ranges keep full addresses — e.g.
        # Tailscale assigns every node its own address inside fd7a:115c:a1e0::/48,
        # so collapsing would merge all tailnet devices into one lockout bucket.
        if addr in _GLOBAL_V6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address)
    return str(addr)


@lru_cache(maxsize=8)
def _networks(cidrs: tuple[str, ...]):
    return tuple(ipaddress.ip_network(c.strip(), strict=False) for c in cidrs if c.strip())


def _trusted(addr) -> bool:
    return any(addr in net for net in _networks(tuple(settings.TRUSTED_PROXY_CIDRS)))


def _from_xff(request: HttpRequest):
    # Anyone can send X-Forwarded-For; honour it only when the TCP peer is a trusted proxy.
    peer = _parse(request.META.get("REMOTE_ADDR", ""))
    if peer is None or not _trusted(peer):
        return None
    hops = [h for h in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if h.strip()]
    for raw in reversed(hops):
        addr = _parse(raw)
        if addr is None:
            return None  # garbage in the trusted part of the chain: don't guess
        if not _trusted(addr):
            return addr
    return None


def resolve(request: HttpRequest) -> str:
    mode = settings.CLIENT_IP_MODE
    addr = None
    if mode == "cloudflare":
        # Only reached for requests that passed CloudflareOriginMiddleware.
        if getattr(request, "via_cloudflare", False):
            addr = _parse(request.META.get("HTTP_CF_CONNECTING_IP", ""))
        if addr is None:
            addr = _from_xff(request)
    elif mode == "proxy":
        addr = _from_xff(request)
    if addr is None:
        addr = _parse(request.META.get("REMOTE_ADDR", ""))
    return _canonical(addr) if addr is not None else FALLBACK
