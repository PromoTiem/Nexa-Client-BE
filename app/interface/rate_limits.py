import hmac
import ipaddress
from collections.abc import Callable
from functools import lru_cache

from fastapi import Depends, HTTPException, Request

from app.config import Settings, get_settings
from app.infrastructure.rate_limits import allow_request
from app.interface.dependencies import TenantContext, get_tenant_context

PROXY_SECRET_HEADER = "x-nexa-proxy-secret"

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@lru_cache(maxsize=64)
def _parse_trusted_networks(raw: str) -> tuple[_Network, ...]:
    networks: list[_Network] = []
    for entry in raw.split(","):
        candidate = entry.strip()
        if not candidate:
            continue
        try:
            networks.append(ipaddress.ip_network(candidate, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _parse_ip(raw: str) -> _Address | None:
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_trusted_proxy(host: str, networks: tuple[_Network, ...]) -> bool:
    if not networks:
        return False
    addr = _parse_ip(host)
    if addr is None:
        return False
    return any(addr in net for net in networks)


def _has_valid_proxy_secret(request: Request, settings: Settings) -> bool:
    expected = settings.forwarded_ip_secret.strip()
    if not expected:
        return False
    provided = (request.headers.get(PROXY_SECRET_HEADER) or "").strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def extract_client_ip(request: Request, settings: Settings) -> str:
    """Resolve the shopper/caller IP safely behind trusted proxies or Next Server Actions.

    Forwarded headers are honored ONLY when the immediate peer is in
    ``settings.trusted_proxies`` or presents a valid ``X-Nexa-Proxy-Secret``.
    Untrusted callers cannot spoof ``X-Forwarded-For`` / ``CF-Connecting-IP``.
    """
    peer_host = request.client.host if request.client else ""
    trusted_networks = _parse_trusted_networks(settings.trusted_proxies)
    is_trusted = _has_valid_proxy_secret(request, settings) or _is_trusted_proxy(
        peer_host, trusted_networks
    )
    if is_trusted:
        cf_ip = _parse_ip(request.headers.get("cf-connecting-ip", ""))
        if cf_ip is not None:
            return str(cf_ip)

        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parsed_hops = [
                ip for part in xff.split(",") if (ip := _parse_ip(part)) is not None
            ]
            if parsed_hops:
                for hop in reversed(parsed_hops):
                    if not any(hop in net for net in trusted_networks):
                        return str(hop)
                return str(parsed_hops[0])

    return peer_host or "unknown"


async def _check(settings: Settings, quota: str, scope: str, identity: str) -> None:
    try:
        allowed = await allow_request(
            settings.rate_limit_storage_uri, quota, scope, identity
        )
    except Exception:
        raise HTTPException(status_code=503, detail="Rate limiter unavailable")
    if not allowed:
        raise HTTPException(
            status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"}
        )


def tenant_limit(scope: str, quota: str) -> Callable:
    async def check(
        ctx: TenantContext = Depends(get_tenant_context),
        settings: Settings = Depends(get_settings),
    ) -> None:
        await _check(settings, quota, scope, ctx.tenant_id)

    return check


async def public_submission_limit(
    request: Request, settings: Settings = Depends(get_settings)
) -> None:
    site_id = request.path_params.get("site_id", "")
    address = extract_client_ip(request, settings)
    await _check(settings, "5/minute", "public-submission-ip", address)
    await _check(settings, "100/minute", "public-submission-site", site_id)


async def public_order_status_limit(
    request: Request, settings: Settings = Depends(get_settings)
) -> None:
    # The storefront polls every 3 s while VietQR confirms; reuse the per-IP
    # public analytics quota rather than the 5/minute submission quota.
    address = extract_client_ip(request, settings)
    await _check(settings, "100/minute", "public-order-status-ip", address)


async def public_analytics_limit(
    request: Request, settings: Settings = Depends(get_settings)
) -> None:
    # Same quota as the authenticated /analytics/events/track endpoint, keyed by visitor IP.
    address = extract_client_ip(request, settings)
    await _check(settings, "100/minute", "public-analytics-ip", address)


async def vietqr_webhook_token_limit(
    request: Request, settings: Settings = Depends(get_settings)
) -> None:
    address = extract_client_ip(request, settings)
    await _check(settings, "30/minute", "vietqr-webhook-token-ip", address)


async def vietqr_webhook_sync_limit(
    request: Request, settings: Settings = Depends(get_settings)
) -> None:
    address = extract_client_ip(request, settings)
    await _check(settings, "120/minute", "vietqr-webhook-sync-ip", address)
