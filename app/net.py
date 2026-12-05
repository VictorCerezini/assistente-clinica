"""Request helpers."""

from __future__ import annotations

import ipaddress

from fastapi import Request


def client_key(request: Request, header: str = "") -> str:
    """Best-effort visitor address for the per-visitor daily limit.

    `header` comes from CLIENT_IP_HEADER. Leave it empty when uvicorn faces the
    internet directly: then any forwarded header could be faked by the visitor.
    Behind a hosting proxy that appends to X-Forwarded-For, the last entry is
    the one the proxy added. IPv6 addresses are grouped by /64, since one
    visitor usually controls a whole /64.
    """
    ip = request.client.host if request.client else "unknown"
    if header:
        value = request.headers.get(header, "")
        if value:
            ip = value.split(",")[-1].strip() if header == "x-forwarded-for" else value.strip()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip[:64]
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)
