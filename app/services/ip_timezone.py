from __future__ import annotations

import ipaddress

import httpx
from fastapi import Request


def get_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "")
    candidate = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "")
    if not candidate:
        return None

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None

    if address.is_private or address.is_loopback or address.is_reserved or address.is_unspecified:
        return None
    return candidate


async def get_timezone_from_ip(request: Request) -> str | None:
    client_ip = get_client_ip(request)
    if not client_ip:
        return None

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"https://ipapi.co/{client_ip}/timezone/")
        if response.is_success:
            timezone_name = response.text.strip()
            if timezone_name and len(timezone_name) <= 64 and "/" in timezone_name:
                return timezone_name
    except (httpx.HTTPError, ValueError):
        pass

    return None
