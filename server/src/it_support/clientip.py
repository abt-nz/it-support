# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The one place that decides which IP a request comes from (rate limits, journal, the /mcp network allow-list, later the
OAuth endpoints). X-Forwarded-For is believed only when the socket peer is a trusted proxy."""
from __future__ import annotations

import ipaddress
import logging
from typing import Sequence

from starlette.requests import HTTPConnection

from .config import IPNetwork


def _addr(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return addr.ipv4_mapped or addr if isinstance(addr, ipaddress.IPv6Address) else addr


def in_networks(ip: str, networks: Sequence[IPNetwork]) -> bool:
    """True when ``ip`` parses and lies in one of ``networks`` (an unparsable value is never inside)."""
    addr = _addr(ip)
    return addr is not None and any(addr.version == n.version and addr in n for n in networks)


_LOG = logging.getLogger("support")
_warned_untrusted_xff = False


def _warn_untrusted_xff(peer: str) -> None:
    """One warning per process: a peer outside trusted_proxies sent X-Forwarded-For, so it was ignored. Behind a reverse proxy
    this means trusted_proxies is unset or wrong and every client looks like the proxy (shared rate limits, wrong journal IPs)."""
    global _warned_untrusted_xff
    if _warned_untrusted_xff:
        return
    _warned_untrusted_xff = True
    _LOG.warning("X-Forwarded-For from %r ignored: that peer is not in trusted_proxies. Behind a reverse proxy set trusted_proxies "
                 "(IT_SUPPORT_TRUSTED_PROXIES) to the proxy's address; until then every client is seen as the proxy", peer[:64])


def client_ip(conn: HTTPConnection, trusted_proxies: Sequence[IPNetwork] = ()) -> str:
    """The socket peer, unless it is a trusted proxy: then the nearest X-Forwarded-For hop that is not a trusted proxy
    (right to left; the leftmost entry when every hop is trusted). ``"?"`` when there is no peer."""
    peer = conn.client.host if conn.client else ""
    if not peer:
        return "?"
    if not trusted_proxies or not in_networks(peer, trusted_proxies):
        if "x-forwarded-for" in conn.headers:
            _warn_untrusted_xff(peer)
        return peer[:64]
    hops = [h.strip() for h in ",".join(conn.headers.getlist("x-forwarded-for")).split(",") if h.strip()]
    for hop in reversed(hops):
        if not in_networks(hop, trusted_proxies):
            return hop[:64]
    return (hops[0] if hops else peer)[:64]


def rate_key(ip: str) -> str:
    """The key a rate limiter counts an address under: an IPv4 address as is, an IPv6 one by its /64 (one subscriber holds a whole
    /64, so per-address keys would let it rotate through 2**64 addresses). Anything unparsable is kept as text."""
    addr = _addr(ip)
    if addr is None:
        return ip[:64]
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def normalise_ip(ip: str) -> str:
    """Canonical text of an address (IPv4-mapped IPv6 becomes IPv4); unparsable text is kept, capped."""
    addr = _addr(ip)
    return str(addr) if addr is not None else ip[:64]


def parse_ip_ok(ip: str) -> bool:
    return _addr(ip) is not None


def same_ip(a: str, b: str) -> bool:
    """Exact address match; anything unparsable never matches."""
    x, y = _addr(a), _addr(b)
    return x is not None and y is not None and x == y
