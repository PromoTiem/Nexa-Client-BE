"""Endpoints VietQR.vn calls on us.

VietQR.vn is configured with ``<client-be>/public/webhooks/vietqr`` as the base
URL, then calls ``api/token_generate`` with the Basic credentials we gave it and
``bank/api/transaction-sync`` with the token from that call.
"""

import hashlib
import hmac
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import Settings, VietQrSettings, get_settings
from app.infrastructure.logging import get_logger
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.pocketbase.filters import sanitize_filter_value
from app.infrastructure.vietqr.client import CREDIT
from app.interface.dependencies import get_static_pocketbase_client

logger = get_logger("webhooks_vietqr")

vietqr_webhook_router = APIRouter(
    prefix="/public/webhooks/vietqr", tags=["VietQR Callbacks"]
)

TOKEN_TTL_SECONDS = 300
basic_auth = HTTPBasic(auto_error=False)


def _sign(expires_at: str, config: VietQrSettings) -> str:
    return hmac.new(
        config.callback_password.encode("utf-8"),
        expires_at.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _valid_token(authorization: str, config: VietQrSettings) -> bool:
    scheme, _, token = authorization.partition(" ")
    expires_at, _, signature = token.partition(".")
    if scheme != "Bearer" or not config.callback_password:
        return False
    if not _same(_sign(expires_at, config), signature):
        return False
    return int(expires_at) > time.time()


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


@vietqr_webhook_router.post("/api/token_generate")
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
    return JSONResponse(
        content={
            "access_token": f"{expires_at}.{_sign(expires_at, config)}",
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL_SECONDS,
        }
    )


@vietqr_webhook_router.post("/bank/api/transaction-sync")
async def sync_transaction(
    request: Request,
    payload: dict[str, Any],
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    if not _valid_token(request.headers.get("authorization", ""), settings.vietqr):
        logger.warning("VietQR callback without a valid token")
        return _result(401, "Invalid or expired token", "INVALID_TOKEN")

    # VietQR reports every movement on the account and retries errors, so
    # transactions that are not for one of our orders are acknowledged.
    transaction_id = str(payload.get("transactionid") or "")
    ignored = _result(200, "Transaction ignored", reference=transaction_id)
    order_code = str(payload.get("orderId") or "")
    if payload.get("transType") != CREDIT or not order_code:
        return ignored

    found = await pb.list_records(
        "payments",
        filter=(
            f'gateway="vietqr" && request_id="{sanitize_filter_value(order_code)}"'
        ),
        per_page=1,
    )
    payment = next(iter(found.get("items") or []), None)
    if payment is None:
        logger.info(
            "VietQR transfer for unknown order code", extra={"order_code": order_code}
        )
        return ignored

    order_id = payment["order_id"]
    order = await pb.find_one_by_filter(
        "orders", f'order_id="{sanitize_filter_value(order_id)}"'
    )
    reference = payment.get("payment_id") or transaction_id
    processed = _result(200, "Transaction processed", reference=reference)
    if order.get("status") == "paid" or payment.get("status") == "completed":
        return processed

    if payload.get("amount") != payment.get("amount"):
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
