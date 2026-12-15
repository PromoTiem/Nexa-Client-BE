from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException

from app.config import Settings, get_settings
from app.infrastructure.logging import get_logger
from app.infrastructure.payos import verify_data_signature
from app.infrastructure.payos.client import SUCCESS_CODE
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.pocketbase.filters import sanitize_filter_value
from app.interface.dependencies import get_static_pocketbase_client

logger = get_logger("webhooks_payos")

payos_webhook_router = APIRouter(
    prefix="/public/webhooks/payos", tags=["payOS Webhooks"]
)

ACKNOWLEDGED = {"success": True}


@payos_webhook_router.post("", status_code=200)
async def handle_payos_webhook(
    payload: dict[str, Any],
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    data = payload.get("data")
    if not verify_data_signature(
        data, payload.get("signature"), settings.payos.checksum_key
    ):
        logger.warning("payOS webhook signature verification failed")
        raise HTTPException(status_code=400, detail="Invalid HMAC signature")

    order_code = sanitize_filter_value(str(data.get("orderCode", "")))
    try:
        payment = await pb.find_one_by_filter(
            "payments", f'gateway="payos" && request_id="{order_code}"'
        )
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # payOS checks a new webhook URL with a sample order and needs a 2xx.
        logger.info(
            "payOS webhook for unknown order code", extra={"order_code": order_code}
        )
        return ACKNOWLEDGED

    order_id = payment["order_id"]
    order = await pb.find_one_by_filter(
        "orders", f'order_id="{sanitize_filter_value(order_id)}"'
    )
    if order.get("status") == "paid" or payment.get("status") == "completed":
        return ACKNOWLEDGED

    # Only ``data`` is signed, so the outcome is read from it, not the envelope.
    if data.get("code") != SUCCESS_CODE:
        await pb.update_record(
            "payments", payment["id"], {"status": "failed", "raw_payload": data}
        )
        logger.warning("payOS payment failed", extra={"order_id": order_id})
        return ACKNOWLEDGED

    if data.get("amount") != payment.get("amount"):
        logger.warning(
            "payOS webhook amount mismatch",
            extra={"order_id": order_id, "payload_amount": data.get("amount")},
        )
        raise HTTPException(status_code=400, detail="Amount mismatch")

    reference = str(data.get("reference") or f"payos_{uuid4().hex}")
    await pb.update_record(
        "payments",
        payment["id"],
        {"status": "completed", "trans_id": reference, "raw_payload": data},
    )
    await pb.update_record("orders", order["id"], {"status": "paid"})
    logger.info("payOS payment completed", extra={"order_id": order_id})
    return ACKNOWLEDGED
