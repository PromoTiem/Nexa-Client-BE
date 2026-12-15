"""payOS (VietQR) gateway client: https://payos.vn/docs/api/"""

import hashlib
import hmac
import json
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

logger = get_logger("payos")

SUCCESS_CODE = "00"


class PayosGatewayError(Exception):
    """payOS rejected the call or could not be reached."""


class _PayosServerError(PayosGatewayError):
    """Retryable 5xx from payOS."""


def _hmac(message: str, checksum_key: str) -> str:
    return hmac.new(
        checksum_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _stringify(value: Any) -> str:
    if value is None or value in ("null", "undefined"):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        items = [
            dict(sorted(item.items())) if isinstance(item, dict) else item
            for item in value
        ]
        return json.dumps(items, separators=(",", ":"), ensure_ascii=False)
    return str(value)


def sign_data(data: dict[str, Any], checksum_key: str) -> str:
    """Signature payOS puts on webhook and response ``data`` objects."""
    message = "&".join(f"{key}={_stringify(data[key])}" for key in sorted(data))
    return _hmac(message, checksum_key)


def verify_data_signature(data: Any, signature: Any, checksum_key: str) -> bool:
    if not checksum_key or not isinstance(data, dict):
        return False
    if not isinstance(signature, str):
        return False
    return hmac.compare_digest(
        sign_data(data, checksum_key).encode(), signature.encode()
    )


def sign_payment_request(
    *,
    amount: int,
    cancel_url: str,
    description: str,
    order_code: int,
    return_url: str,
    checksum_key: str,
) -> str:
    """Only these five fields are signed when creating a payment link."""
    return _hmac(
        f"amount={amount}&cancelUrl={cancel_url}&description={description}"
        f"&orderCode={order_code}&returnUrl={return_url}",
        checksum_key,
    )


class PayosClient:
    def __init__(
        self,
        client_id: str | None = None,
        api_key: str | None = None,
        checksum_key: str | None = None,
        endpoint: str | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        config = get_settings().payos
        self.client_id = client_id or config.client_id
        self.api_key = api_key or config.api_key
        self.checksum_key = checksum_key or config.checksum_key
        self.endpoint = (endpoint or config.endpoint).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._client = client

    async def create_payment(
        self,
        *,
        order_code: int,
        amount: int,
        description: str,
        return_url: str,
        cancel_url: str,
        expired_at: int,
    ) -> dict[str, Any]:
        """Create a dynamic VietQR payment link and return its ``data`` object."""
        body = {
            "orderCode": order_code,
            "amount": amount,
            "description": description,
            "returnUrl": return_url,
            "cancelUrl": cancel_url,
            "expiredAt": expired_at,
            "signature": sign_payment_request(
                amount=amount,
                cancel_url=cancel_url,
                description=description,
                order_code=order_code,
                return_url=return_url,
                checksum_key=self.checksum_key,
            ),
        }
        logger.info("Creating payOS payment link", extra={"order_code": order_code})
        return await self._request("POST", "/v2/payment-requests", json=body)

    async def get_payment(self, order_code: int) -> dict[str, Any]:
        return await self._request("GET", f"/v2/payment-requests/{order_code}")

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = {"x-client-id": self.client_id, "x-api-key": self.api_key}
        url = f"{self.endpoint}{path}"
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.max_retries),
                wait=wait_exponential_jitter(initial=self.retry_backoff, max=2.0),
                retry=retry_if_exception_type((httpx.RequestError, _PayosServerError)),
                reraise=True,
            ):
                with attempt:
                    if self._client is not None:
                        response = await self._client.request(
                            method, url, headers=headers, **kwargs
                        )
                    else:
                        async with httpx.AsyncClient(timeout=self.timeout) as client:
                            response = await client.request(
                                method, url, headers=headers, **kwargs
                            )
                    if response.status_code >= 500:
                        raise _PayosServerError(
                            f"payOS upstream error HTTP {response.status_code}"
                        )
        except httpx.RequestError as exc:
            raise PayosGatewayError(f"payOS request failed: {exc}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise PayosGatewayError("payOS response is not JSON") from exc

        data = payload.get("data") if isinstance(payload, dict) else None
        if (
            response.status_code >= 400
            or not isinstance(data, dict)
            or payload.get("code") != SUCCESS_CODE
        ):
            code = payload.get("code") if isinstance(payload, dict) else None
            raise PayosGatewayError(
                f"payOS rejected the request: HTTP {response.status_code} code {code}"
            )
        return data
