"""VietQR.vn API client: https://api.vietqr.vn/vi/api-vietqr-callback"""

import hashlib
import time
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.config import get_settings
from app.infrastructure.logging import get_logger

logger = get_logger("vietqr")

QR_DYNAMIC = 0
CREDIT = "C"

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 15.0
DEFAULT_WRITE_TIMEOUT = 10.0
DEFAULT_POOL_TIMEOUT = 5.0
DEFAULT_TOKEN_TTL_SECONDS = 300.0
DEFAULT_TOKEN_EXPIRY_MARGIN_SECONDS = 30.0

_SAFE_PRESEND_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)

_shared_http_client: httpx.AsyncClient | None = None
_TOKEN_CACHE: dict[tuple[int, str, str, str], tuple[str, float]] = {}


def _build_timeout(timeout: float | httpx.Timeout) -> httpx.Timeout:
    if isinstance(timeout, httpx.Timeout):
        return timeout
    read = float(timeout)
    return httpx.Timeout(
        connect=min(DEFAULT_CONNECT_TIMEOUT, read),
        read=read,
        write=min(DEFAULT_WRITE_TIMEOUT, read),
        pool=min(DEFAULT_POOL_TIMEOUT, read),
    )


def get_shared_vietqr_http_client(
    timeout: float | httpx.Timeout | None = None,
) -> httpx.AsyncClient:
    """Return a reusable AsyncClient for VietQR requests."""
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        resolved = _build_timeout(DEFAULT_READ_TIMEOUT if timeout is None else timeout)
        _shared_http_client = httpx.AsyncClient(timeout=resolved)
    return _shared_http_client


async def close_shared_vietqr_http_client() -> None:
    """Close the shared VietQR AsyncClient and evict its cached tokens."""
    global _shared_http_client
    client = _shared_http_client
    _shared_http_client = None
    if client is not None:
        client_id = id(client)
        for key in [k for k in _TOKEN_CACHE if k[0] == client_id]:
            _TOKEN_CACHE.pop(key, None)
        if not client.is_closed:
            await client.aclose()


def clear_token_cache() -> None:
    """Clear all cached VietQR access tokens (primarily for tests)."""
    _TOKEN_CACHE.clear()


def _parse_expires_in(raw: Any, default: float = DEFAULT_TOKEN_TTL_SECONDS) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


class VietQrGatewayError(Exception):
    """VietQR.vn rejected the call or could not be reached."""


class _VietQrServerError(VietQrGatewayError):
    """Retryable 5xx from VietQR.vn."""


class _VietQrAuthError(VietQrGatewayError):
    """HTTP 401 indicating an expired or invalidated VietQR access token."""


class VietQrClient:
    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        endpoint: str | None = None,
        timeout: float | httpx.Timeout = DEFAULT_READ_TIMEOUT,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        token_expiry_margin: float = DEFAULT_TOKEN_EXPIRY_MARGIN_SECONDS,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        config = get_settings().vietqr
        self.username = username or config.username
        self.password = password or config.password
        self.endpoint = (endpoint or config.endpoint).rstrip("/")
        self.timeout = _build_timeout(timeout)
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.token_expiry_margin = max(0.0, float(token_expiry_margin))
        self._client = client
        self._password_digest = hashlib.sha256(
            self.password.encode("utf-8")
        ).hexdigest()

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        return get_shared_vietqr_http_client(self.timeout)

    def _cache_key(self, http_client: httpx.AsyncClient) -> tuple[int, str, str, str]:
        return (id(http_client), self.endpoint, self.username, self._password_digest)

    async def create_qr(
        self,
        *,
        order_code: str,
        amount: int,
        bank_code: str,
        bank_account: str,
        account_name: str,
    ) -> dict[str, Any]:
        """Create a dynamic VietQR; ``order_code`` comes back in the callback."""
        logger.info("Creating VietQR code", extra={"order_code": order_code})
        data = await self._post_authorised(
            "/vqr/api/qr/generate-customer",
            {
                "qrType": QR_DYNAMIC,
                "transType": CREDIT,
                "amount": amount,
                "orderId": order_code,
                "content": order_code,
                "bankCode": bank_code,
                "bankAccount": bank_account,
                "userBankName": account_name,
            },
            # Never blindly retry after bytes are sent (e.g. ReadTimeout) to avoid duplicate QRs.
            idempotent=False,
        )
        if not isinstance(data, dict):
            raise VietQrGatewayError("VietQR QR response is not an object")
        return data

    async def check_order(
        self, order_code: str, bank_account: str
    ) -> list[dict[str, Any]]:
        """Transactions VietQR knows for an order code."""
        data = await self._post_authorised(
            "/vqr/api/transactions/check-order",
            {
                "bankAccount": bank_account,
                "type": "0",
                "value": order_code,
                # MD5 is the checksum VietQR.vn specifies for this call.
                "checkSum": hashlib.md5(
                    f"{bank_account}{self.username}".encode(), usedforsecurity=False
                ).hexdigest(),
            },
            idempotent=True,
        )
        if not isinstance(data, list):
            raise VietQrGatewayError("VietQR check-order response is not a list")
        return data

    async def _get_access_token(
        self, *, force_refresh: bool = False
    ) -> tuple[str, bool]:
        http_client = self._http_client()
        key = self._cache_key(http_client)
        now = time.monotonic()
        if not force_refresh:
            cached = _TOKEN_CACHE.get(key)
            if cached is not None and cached[1] > now:
                return cached[0], True

        login = await self._post(
            "/vqr/api/token_generate",
            idempotent=True,
            auth=httpx.BasicAuth(self.username, self.password),
        )
        token = login.get("access_token") if isinstance(login, dict) else None
        if not token or not isinstance(token, str):
            raise VietQrGatewayError("VietQR login returned no token")

        ttl = _parse_expires_in(login.get("expires_in"))
        if ttl > self.token_expiry_margin:
            effective_ttl = ttl - self.token_expiry_margin
        elif ttl > 0:
            effective_ttl = ttl * 0.5
        else:
            effective_ttl = 0.0

        if effective_ttl > 0:
            _TOKEN_CACHE[key] = (token, time.monotonic() + effective_ttl)
        else:
            _TOKEN_CACHE.pop(key, None)
        return token, False

    async def _post_authorised(
        self, path: str, body: dict[str, Any], *, idempotent: bool
    ) -> Any:
        token, from_cache = await self._get_access_token(force_refresh=False)
        try:
            return await self._post(
                path,
                idempotent=idempotent,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
        except _VietQrAuthError:
            if not from_cache:
                raise
            # Cached token was rejected before processing; refresh once and retry.
            refreshed, _ = await self._get_access_token(force_refresh=True)
            return await self._post(
                path,
                idempotent=idempotent,
                json=body,
                headers={"Authorization": f"Bearer {refreshed}"},
            )

    async def _post(self, path: str, *, idempotent: bool, **kwargs: Any) -> Any:
        url = f"{self.endpoint}{path}"
        http_client = self._http_client()
        retry_exceptions: tuple[type[BaseException], ...] = (
            (httpx.RequestError, _VietQrServerError)
            if idempotent
            else _SAFE_PRESEND_ERRORS
        )
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.max_retries),
                wait=wait_exponential_jitter(initial=self.retry_backoff, max=2.0),
                retry=retry_if_exception_type(retry_exceptions),
                reraise=True,
            ):
                with attempt:
                    response = await http_client.post(
                        url, timeout=self.timeout, **kwargs
                    )
                    if response.status_code >= 500:
                        raise _VietQrServerError(
                            f"VietQR upstream error HTTP {response.status_code}"
                        )
        except httpx.RequestError as exc:
            raise VietQrGatewayError(f"VietQR request failed: {exc}") from exc

        if response.status_code == 401:
            raise _VietQrAuthError("VietQR rejected the access token (HTTP 401)")

        try:
            data = response.json()
        except ValueError as exc:
            raise VietQrGatewayError("VietQR response is not JSON") from exc

        failed = isinstance(data, dict) and data.get("status") == "FAILED"
        if response.status_code >= 400 or failed:
            message = data.get("message") if isinstance(data, dict) else None
            raise VietQrGatewayError(
                f"VietQR rejected the request: HTTP {response.status_code} {message}"
            )
        return data
