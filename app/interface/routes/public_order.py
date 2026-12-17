import hashlib
import json
import secrets
import string
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException

from app.application.access import assert_site_active
from app.application.services.ecommerce_pricing import (
    OrderPricing,
    OrderTotalMismatchError,
    UnknownProductError,
    price_order,
    site_catalogue_prices,
)
from app.application.services.order_policy import public_order_status
from app.application.services.public_submission_service import (
    require_vietnamese_phone,
)
from app.config import Settings, get_settings
from app.infrastructure.logging import get_logger
from app.infrastructure.operation_lock import operation_lock
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.pocketbase.filters import sanitize_filter_value
from app.infrastructure.vietqr import VietQrClient, VietQrGatewayError
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.dto.public_order import (
    PublicOrderCreateRequest,
    PublicOrderResponse,
    PublicOrderStatusResponse,
)
from app.interface.rate_limits import (
    public_order_status_limit,
    public_submission_limit,
)
from app.interface.route_helpers import validate_id

logger = get_logger("public_orders")

public_order_router = APIRouter(prefix="/public", tags=["Public Orders"])

MAX_IDEMPOTENCY_KEY_LENGTH = 128


def get_vietqr_client() -> VietQrClient:
    return VietQrClient()


def vietqr_checkout_configured(settings: Settings) -> bool:
    """A QR payment needs our API login, VietQR's callback login and an account."""
    config = settings.vietqr
    return config.enabled and all(
        (
            config.username,
            config.password,
            config.callback_username,
            config.callback_password,
            config.bank_code,
            config.bank_account,
            config.account_name,
        )
    )


def new_payment_code() -> str:
    """Unique code within VietQR.vn's 13-character ``orderId`` limit."""
    alphabet = string.ascii_uppercase + string.digits
    return "NX" + "".join(secrets.choice(alphabet) for _ in range(11))


def static_qr_url(settings: Settings, amount: int, content: str) -> str | None:
    """VietQR image for a fixed account; nothing confirms this transfer."""
    account = settings.vietqr
    if not (account.bank_code and account.bank_account):
        return None
    query = urlencode(
        {"amount": amount, "addInfo": content, "accountName": account.account_name}
    )
    return (
        "https://img.vietqr.io/image/"
        f"{account.bank_code}-{account.bank_account}-compact2.png?{query}"
    )


async def _require_active_site(pb: PocketBaseClient, site_id: str) -> dict[str, Any]:
    """Ensure the target site exists and has not been soft-deleted."""
    try:
        site = await pb.find_one_by_filter(
            "sites", f'site_id="{sanitize_filter_value(site_id)}"'
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Site not found") from exc
        raise
    assert_site_active(site)
    return site


async def _cancel_orphan_order(
    pb: PocketBaseClient,
    *,
    order_record_id: str | None,
    order_id: str,
    reason: str,
) -> None:
    """Compensate an order whose items/payment failed to persist."""
    if not order_record_id:
        return
    try:
        await pb.update_record("orders", order_record_id, {"status": "cancelled"})
    except Exception as exc:
        logger.error(
            reason,
            extra={"order_id": order_id, "error": str(exc)},
        )


async def record_failed_vietqr_attempt(
    pb: PocketBaseClient,
    *,
    order_record_id: str | None,
    order_id: str,
    payment_record: dict[str, object],
) -> None:
    """Persist a rejected attempt and cancel the order that can no longer be paid.

    Audit writes must never hide the gateway error from the caller, so failures
    here are logged and swallowed.
    """
    try:
        await pb.create_record("payments", {**payment_record, "status": "failed"})
    except Exception as exc:
        logger.error(
            "Failed to record rejected VietQR payment",
            extra={"order_id": order_id, "error": str(exc)},
        )

    await _cancel_orphan_order(
        pb,
        order_record_id=order_record_id,
        order_id=order_id,
        reason="Failed to cancel rejected VietQR order",
    )


def _request_fingerprint(
    site_id: str,
    body: PublicOrderCreateRequest,
    payment_method: str,
    pricing: OrderPricing,
) -> str:
    canonical = {
        "site_id": site_id,
        "customer_name": body.customer_name,
        "customer_phone": body.customer_phone or "",
        "customer_email": str(body.customer_email) if body.customer_email else "",
        "shipping_address": body.shipping_address,
        "payment_method": payment_method,
        "total": pricing.total,
        "notes": body.notes or "",
        "items": [
            {
                "property_id": item.property_id,
                "quantity": item.quantity,
                "variation": item.variation or {},
                "metadata": item.metadata or {},
            }
            for item in body.items
        ],
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _reconstruct_order_response(
    order: dict[str, Any],
    payment: dict[str, Any] | None,
    settings: Settings,
) -> PublicOrderResponse:
    metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
    payment_method = str(
        metadata.get("payment_method") or (payment or {}).get("method") or "cod"
    )
    shipping_fee_raw = metadata.get("shipping_fee", 0)
    shipping_fee = (
        int(shipping_fee_raw) if isinstance(shipping_fee_raw, (int, float)) else 0
    )
    total = int(order.get("total", 0))
    response = PublicOrderResponse(
        order_id=order["order_id"],
        status=order.get("status", "pending"),
        total=total,
        shipping_fee=shipping_fee,
        currency=order.get("currency", "VND"),
        payment_method=payment_method,
        payment_id=payment.get("payment_id") if payment else None,
        customer_name=order.get("customer_name"),
        customer_phone=order.get("customer_phone") or None,
        customer_email=order.get("customer_email") or None,
        created_at=order.get("created_at"),
    )

    if payment_method == "vietqr" and payment:
        qr = (
            payment.get("raw_payload")
            if isinstance(payment.get("raw_payload"), dict)
            else {}
        )
        account = settings.vietqr
        order_code = str(payment.get("request_id") or "")
        response.pay_url = qr.get("qrLink")
        response.qr_code = qr.get("qrCode")
        response.bank_code = qr.get("bankCode") or account.bank_code or None
        response.account_number = (
            qr.get("vaAccount") or qr.get("bankAccount") or account.bank_account or None
        )
        response.account_name = qr.get("userBankName") or account.account_name or None
        response.transfer_content = qr.get("content") or order_code or None
    elif payment_method == "bank" and payment:
        order_code = str(payment.get("request_id") or "")
        if order_code:
            qr_url = static_qr_url(settings, total, order_code)
            if qr_url:
                response.qr_code_url = qr_url
                response.bank_code = settings.vietqr.bank_code
                response.account_number = settings.vietqr.bank_account
                response.account_name = settings.vietqr.account_name
                response.transfer_content = order_code

    return response


@asynccontextmanager
async def _optional_lock(name: str | None):
    if name is None:
        yield
        return
    async with operation_lock(name):
        yield


@public_order_router.post(
    "/sites/{site_id}/orders",
    dependencies=[Depends(public_submission_limit)],
    response_model=PublicOrderResponse,
    status_code=201,
)
async def create_public_order(
    site_id: str,
    body: PublicOrderCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
    vietqr_client: VietQrClient = Depends(get_vietqr_client),
    settings: Settings = Depends(get_settings),
) -> PublicOrderResponse:
    validate_id(site_id, "site_id")

    normalized_key = idempotency_key.strip() if idempotency_key else None
    if normalized_key and len(normalized_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key must not exceed {MAX_IDEMPOTENCY_KEY_LENGTH} characters",
        )

    if not body.items:
        raise HTTPException(
            status_code=422,
            detail="An order requires at least one item",
        )

    for item in body.items:
        if item.quantity <= 0:
            raise HTTPException(
                status_code=422,
                detail="Item quantity must be greater than zero",
            )
        if item.unit_price < 0:
            raise HTTPException(
                status_code=422,
                detail="Item unit price cannot be negative",
            )

    require_vietnamese_phone(body.customer_phone)

    if body.total is not None:
        if body.total < 1_000:
            raise HTTPException(
                status_code=422,
                detail="Order amount must be at least 1,000 VND",
            )
        if body.total > 50_000_000:
            raise HTTPException(
                status_code=422,
                detail="Order amount must not exceed 50,000,000 VND",
            )

    payment_method = (body.payment_method or "cod").strip().lower()
    if payment_method not in {"vietqr", "cod", "bank"}:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported payment method: {payment_method}",
        )

    # B4: Reject unknown or soft-deleted sites before pricing or any write.
    await _require_active_site(pb, site_id)

    prices = await site_catalogue_prices(
        pb,
        site_id,
        (item.property_id for item in body.items),
        fallback=settings.ecommerce.prices,
    )
    try:
        pricing = price_order(
            ((item.property_id, item.quantity) for item in body.items),
            prices=prices,
            free_shipping_threshold=settings.ecommerce.free_shipping_threshold,
            shipping_fee=settings.ecommerce.shipping_fee,
            requested_total=body.total,
        )
    except UnknownProductError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown product: {exc.product_id}",
        ) from exc
    except OrderTotalMismatchError as exc:
        raise HTTPException(
            status_code=422,
            detail="Order total does not match current prices. Please refresh the cart.",
        ) from exc

    order_total = pricing.total
    if order_total < 1_000:
        raise HTTPException(
            status_code=422,
            detail="Order amount must be at least 1,000 VND",
        )
    if order_total > 50_000_000:
        raise HTTPException(
            status_code=422,
            detail="Order amount must not exceed 50,000,000 VND",
        )

    if payment_method == "vietqr" and not vietqr_checkout_configured(settings):
        logger.warning(
            "VietQR checkout is disabled or incomplete",
            extra={"site_id": site_id},
        )
        raise HTTPException(
            status_code=503,
            detail="VietQR payments are not available",
        )
    if payment_method == "bank" and not (
        settings.vietqr.bank_code and settings.vietqr.bank_account
    ):
        logger.warning(
            "Bank transfer receiving account is not configured",
            extra={"site_id": site_id},
        )
        raise HTTPException(
            status_code=503,
            detail="Bank transfer payments are not available",
        )

    fingerprint = (
        _request_fingerprint(site_id, body, payment_method, pricing)
        if normalized_key
        else None
    )
    order_id = (
        "order_"
        + hashlib.sha256(f"{site_id}:{normalized_key}".encode()).hexdigest()[:32]
        if normalized_key
        else f"order_{uuid4().hex}"
    )
    lock_name = f"public-order:{site_id}:{normalized_key}" if normalized_key else None

    async with _optional_lock(lock_name):
        if normalized_key:
            existing_orders = await pb.list_records(
                "orders",
                filter=(
                    f'order_id="{sanitize_filter_value(order_id)}"'
                    f' && site_id="{sanitize_filter_value(site_id)}" && deleted_at=""'
                ),
                per_page=1,
            )
            existing = next(iter(existing_orders.get("items") or []), None)
            if existing is not None:
                existing_meta = (
                    existing.get("metadata")
                    if isinstance(existing.get("metadata"), dict)
                    else {}
                )
                idem = existing_meta.get("_idempotency")
                stored_fp = idem.get("fingerprint") if isinstance(idem, dict) else None
                if stored_fp != fingerprint:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency key was already used with a different order request",
                    )
                if existing.get("status") == "cancelled":
                    raise HTTPException(
                        status_code=409,
                        detail="Previous order attempt with this Idempotency-Key was cancelled",
                    )
                existing_payments = await pb.list_records(
                    "payments",
                    filter=f'order_id="{sanitize_filter_value(order_id)}"',
                    sort="-created_at",
                    page=1,
                    per_page=1,
                )
                latest_payment = next(iter(existing_payments.get("items") or []), None)
                return _reconstruct_order_response(existing, latest_payment, settings)

        order_metadata: dict[str, Any] = {
            **(body.metadata or {}),
            "shipping_address": body.shipping_address,
            "payment_method": payment_method,
            "subtotal": pricing.subtotal,
            "shipping_fee": pricing.shipping_fee,
        }
        if normalized_key:
            order_metadata["_idempotency"] = {
                "key": normalized_key,
                "fingerprint": fingerprint,
            }

        order_payload: dict[str, Any] = {
            "order_id": order_id,
            "site_id": site_id,
            "customer_name": body.customer_name,
            "customer_email": str(body.customer_email) if body.customer_email else "",
            "customer_phone": body.customer_phone or "",
            "status": "pending",
            "total": order_total,
            "currency": "VND",
            "notes": body.notes or "",
            "metadata": order_metadata,
        }
        if normalized_key:
            order_payload["idempotency_key"] = normalized_key

        created_order = await pb.create_record("orders", order_payload)
        order_record_id = (
            created_order.get("id") if isinstance(created_order, dict) else None
        )
        created_at = (
            created_order.get("created_at") if isinstance(created_order, dict) else None
        )

        try:
            for item, priced in zip(body.items, pricing.lines, strict=True):
                item_id = f"item_{uuid4().hex}"
                item_record = {
                    "item_id": item_id,
                    "order_id": order_id,
                    "property_id": priced.product_id,
                    "quantity": priced.quantity,
                    "unit_price": priced.unit_price,
                    "total_price": priced.total_price,
                    "variation": item.variation or {},
                    "metadata": item.metadata or {},
                }
                await pb.create_record("order_items", item_record)
        except Exception as exc:
            logger.error(
                "Failed to persist order items; cancelling orphan order",
                extra={"order_id": order_id, "error": str(exc)},
            )
            await _cancel_orphan_order(
                pb,
                order_record_id=order_record_id,
                order_id=order_id,
                reason="Failed to cancel order after order_items write failure",
            )
            raise

        payment_id = f"pay_{uuid4().hex}"
        order_code = new_payment_code()
        response = PublicOrderResponse(
            order_id=order_id,
            status="pending",
            total=order_total,
            shipping_fee=pricing.shipping_fee,
            currency="VND",
            payment_method=payment_method,
            payment_id=payment_id,
            customer_name=body.customer_name,
            customer_phone=body.customer_phone,
            customer_email=str(body.customer_email) if body.customer_email else None,
            created_at=created_at,
        )
        payment_record: dict[str, Any] = {
            "payment_id": payment_id,
            "order_id": order_id,
            "gateway": payment_method,
            "method": payment_method,
            "status": "pending",
            "amount": order_total,
            "currency": "VND",
        }

        if payment_method == "vietqr":
            payment_record["request_id"] = order_code
            account = settings.vietqr
            try:
                qr = await vietqr_client.create_qr(
                    order_code=order_code,
                    amount=order_total,
                    bank_code=account.bank_code,
                    bank_account=account.bank_account,
                    account_name=account.account_name,
                )
                if not qr.get("qrCode"):
                    raise VietQrGatewayError("VietQR response has no QR code")
            except Exception as exc:
                logger.error(
                    "VietQR payment initiation failed",
                    extra={"error": str(exc), "order_id": order_id},
                )
                await record_failed_vietqr_attempt(
                    pb,
                    order_record_id=order_record_id,
                    order_id=order_id,
                    payment_record=payment_record,
                )
                if not isinstance(exc, VietQrGatewayError):
                    raise
                raise HTTPException(
                    status_code=502,
                    detail="VietQR payment could not be initiated",
                ) from exc

            payment_record["raw_payload"] = qr
            response.pay_url = qr.get("qrLink")
            response.qr_code = qr["qrCode"]
            response.bank_code = qr.get("bankCode") or account.bank_code
            # Some banks route the QR through a virtual account.
            response.account_number = (
                qr.get("vaAccount") or qr.get("bankAccount") or account.bank_account
            )
            response.account_name = qr.get("userBankName") or account.account_name
            response.transfer_content = qr.get("content") or order_code
        else:
            payment_record["notes"] = f"Payment method: {payment_method.upper()}"
            if payment_method == "bank":
                qr_url = static_qr_url(settings, order_total, order_code)
                if qr_url:
                    payment_record["request_id"] = order_code
                    response.qr_code_url = qr_url
                    response.bank_code = settings.vietqr.bank_code
                    response.account_number = settings.vietqr.bank_account
                    response.account_name = settings.vietqr.account_name
                    response.transfer_content = order_code
                    payment_record["notes"] += f", content {order_code}"

        try:
            await pb.create_record("payments", payment_record)
        except Exception as exc:
            logger.error(
                "Failed to persist payment record; cancelling orphan order",
                extra={"order_id": order_id, "error": str(exc)},
            )
            await _cancel_orphan_order(
                pb,
                order_record_id=order_record_id,
                order_id=order_id,
                reason="Failed to cancel orphan order after payment persistence failure",
            )
            raise

        return response


@public_order_router.get(
    "/sites/{site_id}/orders/{order_id}",
    dependencies=[Depends(public_order_status_limit)],
    response_model=PublicOrderStatusResponse,
)
async def get_public_order_status(
    site_id: str,
    order_id: str,
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
) -> PublicOrderStatusResponse:
    """Payment progress for the storefront poll. Returns no customer data."""
    validate_id(site_id, "site_id")
    validate_id(order_id, "order_id")
    order_filter = f'order_id="{sanitize_filter_value(order_id)}"'
    try:
        order = await pb.find_one_by_filter(
            "orders",
            f'{order_filter} && site_id="{sanitize_filter_value(site_id)}" && deleted_at=""',
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Order not found") from exc
        raise
    # Same read as the VietQR callback: the newest payment for the order.
    payments = await pb.list_records(
        "payments", filter=order_filter, sort="-created_at", page=1, per_page=1
    )
    latest = next(iter(payments.get("items") or []), None)
    return PublicOrderStatusResponse(
        order_id=order["order_id"],
        status=public_order_status(order, latest),
        payment_status=latest.get("status") if latest else None,
        total=order.get("total", 0),
        currency=order.get("currency"),
    )
