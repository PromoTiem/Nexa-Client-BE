"""VietQR.vn API client: https://api.vietqr.vn/vi/api-vietqr-callback"""

import hashlib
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


class VietQrGatewayError(Exception):
    """VietQR.vn rejected the call or could not be reached."""


class _VietQrServerError(VietQrGatewayError):
    """Retryable 5xx from VietQR.vn."""


class VietQrClient:
    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        endpoint: str | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        config = get_settings().vietqr
        self.username = username or config.username
        self.password = password or config.password
        self.endpoint = (endpoint or config.endpoint).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._client = client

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
        )
        if not isinstance(data, list):
            raise VietQrGatewayError("VietQR check-order response is not a list")
        return data

    async def _post_authorised(self, path: str, body: dict[str, Any]) -> Any:
        login = await self._post(
            "/vqr/api/token_generate",
            auth=httpx.BasicAuth(self.username, self.password),
        )
        token = login.get("access_token") if isinstance(login, dict) else None
        if not token:
            raise VietQrGatewayError("VietQR login returned no token")
        return await self._post(
            path, json=body, headers={"Authorization": f"Bearer {token}"}
        )

    async def _post(self, path: str, **kwargs: Any) -> Any:
        url = f"{self.endpoint}{path}"
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.max_retries),
                wait=wait_exponential_jitter(initial=self.retry_backoff, max=2.0),
                retry=retry_if_exception_type((httpx.RequestError, _VietQrServerError)),
                reraise=True,
            ):
                with attempt:
                    if self._client is not None:
                        response = await self._client.post(url, **kwargs)
                    else:
                        async with httpx.AsyncClient(timeout=self.timeout) as client:
                            response = await client.post(url, **kwargs)
                    if response.status_code >= 500:
                        raise _VietQrServerError(
                            f"VietQR upstream error HTTP {response.status_code}"
                        )
        except httpx.RequestError as exc:
            raise VietQrGatewayError(f"VietQR request failed: {exc}") from exc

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
