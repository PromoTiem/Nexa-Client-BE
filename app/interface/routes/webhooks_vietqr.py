"""Endpoints VietQR.vn calls on us.

VietQR.vn is configured with ``<client-be>/public/webhooks/vietqr`` as the base
URL, then calls ``api/token_generate`` with the Basic credentials we gave it and
``bank/api/transaction-sync`` with the token from that call.
"""

import hashlib
import hmac
import math
import secrets
import time
from collections.abc import Callable, Coroutine
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import Settings, VietQrSettings, get_settings
from app.infrastructure.logging import get_logger
from app.infrastructure.operation_lock import operation_lock
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.pocketbase.filters import sanitize_filter_value
from app.infrastructure.vietqr.client import CREDIT
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.rate_limits import (
    vietqr_webhook_sync_limit,
    vietqr_webhook_token_limit,
)

logger = get_logger("webhooks_vietqr")

TOKEN_TTL_SECONDS = 300
_TOKEN_DOMAIN = "vietqr-cb"
basic_auth = HTTPBasic(auto_error=False)


class _VietQrWebhookError(Exception):
    """Short-circuit webhook dependencies with a VietQR-formatted JSON response."""

    def __init__(self, response: JSONResponse) -> None:
        self.response = response


class _VietQrWebhookRoute(APIRoute):
    """Catch webhook dependency rejections before PocketBase auth runs."""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except _VietQrWebhookError as exc:
                return exc.response

        return custom_route_handler


vietqr_webhook_router = APIRouter(
    prefix="/public/webhooks/vietqr",
    tags=["VietQR Callbacks"],
    route_class=_VietQrWebhookRoute,
)


def _sign(expires_at: str, jti: str, config: VietQrSettings) -> str:
    message = f"{_TOKEN_DOMAIN}:{expires_at}:{jti}"
    return hmac.new(
        config.callback_password.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _valid_token(authorization: str, config: VietQrSettings) -> bool:
    scheme, sep, token = authorization.strip().partition(" ")
    if not sep or scheme.lower() != "bearer" or not config.callback_password:
        return False
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    expires_at, jti, signature = parts
    if not (expires_at.isdigit() and jti and signature):
        return False
    if not _same(_sign(expires_at, jti, config), signature):
        return False
    return int(expires_at) > time.time()


def _parse_int_amount(value: Any) -> int | None:
    """Strictly parse a whole-number amount; reject booleans and malformed values."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = Decimal(stripped)
        except InvalidOperation:
            return None
        if not parsed.is_finite() or parsed != int(parsed):
            return None
        return int(parsed)
    return None


def _result(
    status_code: int, message: str, reason: str = "", reference: str | None = None
) -> JSONResponse:
    """The response body VietQR.vn expects from transaction-sync."""
    return JSONResponse(
        status_code=status_code,
        content={
            "error": status_code != 200,
            "errorReason": reason,
            "toastMessage": message,
            "object": None if reference is None else {"reftransactionid": reference},
        },
    )


async def require_vietqr_enabled_for_token(
    settings: Settings = Depends(get_settings),
) -> None:
    if not settings.vietqr.enabled:
        raise _VietQrWebhookError(
            JSONResponse(
                status_code=503,
                content={"status": "FAILED", "message": "VIETQR_DISABLED"},
            )
        )


async def require_vietqr_enabled(
    settings: Settings = Depends(get_settings),
) -> None:
    if not settings.vietqr.enabled:
        raise _VietQrWebhookError(
            _result(503, "VietQR webhooks are disabled", "VIETQR_DISABLED")
        )


async def require_vietqr_callback_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Validate Bearer callback token BEFORE resolving PocketBase admin auth."""
    if not _valid_token(request.headers.get("authorization", ""), settings.vietqr):
        logger.warning("VietQR callback without a valid token")
        raise _VietQrWebhookError(
            _result(401, "Invalid or expired token", "INVALID_TOKEN")
        )


@vietqr_webhook_router.post(
    "/api/token_generate",
    dependencies=[
        Depends(vietqr_webhook_token_limit),
        Depends(require_vietqr_enabled_for_token),
    ],
)
async def issue_callback_token(
    credentials: HTTPBasicCredentials | None = Depends(basic_auth),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    config = settings.vietqr
    if not (
        credentials
        and config.callback_username
        and config.callback_password
        and _same(credentials.username, config.callback_username)
        and _same(credentials.password, config.callback_password)
    ):
        logger.warning("VietQR token request with wrong credentials")
        return JSONResponse(
            status_code=400,
            content={"status": "FAILED", "message": "INVALID_CREDENTIALS"},
        )
    expires_at = str(int(time.time()) + TOKEN_TTL_SECONDS)
    jti = secrets.token_hex(16)
    return JSONResponse(
        content={
            "access_token": f"{expires_at}.{jti}.{_sign(expires_at, jti, config)}",
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL_SECONDS,
        }
    )


@vietqr_webhook_router.post(
    "/bank/api/transaction-sync",
    dependencies=[
        Depends(vietqr_webhook_sync_limit),
        Depends(require_vietqr_enabled),
        Depends(require_vietqr_callback_token),
    ],
)
async def sync_transaction(
    payload: dict[str, Any],
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    # VietQR reports every movement on the account and retries errors, so
    # transactions that are not for one of our orders are acknowledged.
    transaction_id = str(payload.get("transactionid") or "")
    ignored = _result(200, "Transaction ignored", reference=transaction_id)
    order_code = str(payload.get("orderId") or "")
    if payload.get("transType") != CREDIT or not order_code:
        return ignored

    configured_account = settings.vietqr.bank_account.strip()
    if configured_account:
        payload_account = str(payload.get("bankaccount") or "").strip()
        if payload_account != configured_account:
            logger.warning(
                "VietQR transfer bank account mismatch",
                extra={"order_code": order_code, "payload_account": payload_account},
            )
            return _result(
                400,
                "Bank account does not match configuration",
                "BANK_ACCOUNT_MISMATCH",
            )

    payment_filter = (
        f'gateway="vietqr" && request_id="{sanitize_filter_value(order_code)}"'
    )
    found = await pb.list_records("payments", filter=payment_filter, per_page=1)
    initial_payment = next(iter(found.get("items") or []), None)
    if initial_payment is None:
        logger.info(
            "VietQR transfer for unknown order code", extra={"order_code": order_code}
        )
        return ignored

    order_id = initial_payment["order_id"]
    async with operation_lock(f"order:{order_id}"):
        refreshed = await pb.list_records("payments", filter=payment_filter, per_page=1)
        payment = next(iter(refreshed.get("items") or []), None)
        if payment is None:
            return ignored

        try:
            order = await pb.find_one_by_filter(
                "orders", f'order_id="{sanitize_filter_value(order_id)}"'
            )
        except HTTPException as exc:
            if exc.status_code == 404:
                logger.warning(
                    "VietQR transfer references missing order",
                    extra={"order_id": order_id, "order_code": order_code},
                )
                return ignored
            raise

        if order.get("deleted_at"):
            logger.warning(
                "VietQR transfer received for soft-deleted order",
                extra={"order_id": order_id, "order_code": order_code},
            )
            return ignored

        order_status = order.get("status")
        payment_status = payment.get("status")
        reference = payment.get("payment_id") or transaction_id
        processed = _result(200, "Transaction processed", reference=reference)

        if order_status in {"cancelled", "fulfilled"}:
            logger.warning(
                "VietQR transfer ignored for terminal order status",
                extra={
                    "order_id": order_id,
                    "order_status": order_status,
                    "payment_status": payment_status,
                },
            )
            return ignored

        if payment_status in {"failed", "refunded"}:
            logger.warning(
                "VietQR transfer ignored for terminal payment status",
                extra={
                    "order_id": order_id,
                    "order_status": order_status,
                    "payment_status": payment_status,
                },
            )
            return ignored

        if payment_status == "completed":
            if order_status == "pending":
                await pb.update_record("orders", order["id"], {"status": "paid"})
                logger.info(
                    "Repaired pending order for already-completed VietQR payment",
                    extra={"order_id": order_id},
                )
            return processed

        if order_status == "paid":
            return processed

        payload_amount = _parse_int_amount(payload.get("amount"))
        expected_amount = _parse_int_amount(payment.get("amount"))
        if (
            payload_amount is None
            or expected_amount is None
            or payload_amount != expected_amount
        ):
            logger.warning(
                "VietQR transfer amount mismatch",
                extra={"order_id": order_id, "payload_amount": payload.get("amount")},
            )
            return _result(400, "Amount does not match the order", "AMOUNT_MISMATCH")

        await pb.update_record(
            "payments",
            payment["id"],
            {
                "status": "completed",
                "trans_id": str(payload.get("referencenumber") or transaction_id),
                "raw_payload": payload,
            },
        )
        await pb.update_record("orders", order["id"], {"status": "paid"})
        logger.info("VietQR payment completed", extra={"order_id": order_id})
        return processed
