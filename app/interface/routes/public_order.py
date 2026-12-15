import secrets
import time
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException

from app.application.services.ecommerce_pricing import (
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
from app.infrastructure.payos import PayosClient, PayosGatewayError
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.pocketbase.filters import sanitize_filter_value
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


def get_payos_client() -> PayosClient:
    return PayosClient()


def payos_checkout_configured(settings: Settings) -> bool:
    """payOS needs credentials and both pages it can send the shopper back to."""
    payos = settings.payos
    return bool(
        payos.enabled
        and payos.client_id
        and payos.api_key
        and payos.checksum_key
        and payos.return_url
        and payos.cancel_url
    )


def new_order_code() -> int:
    """Unique payOS ``orderCode``; stays within JavaScript's safe integer range."""
    return int(time.time() * 1000) * 1000 + secrets.randbelow(1000)


def transfer_content(order_code: int) -> str:
    """Nine characters, the payOS limit for accounts not linked through it."""
    return f"NX{order_code % 10**7:07d}"


def static_qr_url(settings: Settings, amount: int, content: str) -> str | None:
    """VietQR image for a fixed account; nothing confirms this transfer."""
    account = settings.vietqr
    if not (account.bank_bin and account.account_number):
        return None
    query = urlencode(
        {"amount": amount, "addInfo": content, "accountName": account.account_name}
    )
    return (
        "https://img.vietqr.io/image/"
        f"{account.bank_bin}-{account.account_number}-compact2.png?{query}"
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

    if not order_record_id:
        return
    try:
        await pb.update_record("orders", order_record_id, {"status": "cancelled"})
    except Exception as exc:
        logger.error(
            "Failed to cancel rejected VietQR order",
            extra={"order_id": order_id, "error": str(exc)},
        )


@public_order_router.post(
    "/sites/{site_id}/orders",
    dependencies=[Depends(public_submission_limit)],
    response_model=PublicOrderResponse,
    status_code=201,
)
async def create_public_order(
    site_id: str,
    body: PublicOrderCreateRequest,
    pb: PocketBaseClient = Depends(get_static_pocketbase_client),
    payos_client: PayosClient = Depends(get_payos_client),
    settings: Settings = Depends(get_settings),
) -> PublicOrderResponse:
    validate_id(site_id, "site_id")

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

    payment_method = (body.payment_method or "cod").strip().lower()
    if payment_method not in {"vietqr", "cod", "bank"}:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported payment method: {payment_method}",
        )
    if payment_method == "vietqr" and not payos_checkout_configured(settings):
        logger.warning(
            "VietQR checkout is disabled or incomplete",
            extra={"site_id": site_id},
        )
        raise HTTPException(
            status_code=503,
            detail="VietQR payments are not available",
        )

    order_id = f"order_{uuid4().hex}"
    order_payload = {
        "order_id": order_id,
        "site_id": site_id,
        "customer_name": body.customer_name,
        "customer_email": str(body.customer_email) if body.customer_email else "",
        "customer_phone": body.customer_phone or "",
        "status": "pending",
        "total": order_total,
        "currency": "VND",
        "notes": body.notes or "",
        "metadata": {
            **(body.metadata or {}),
            "shipping_address": body.shipping_address,
            "payment_method": payment_method,
            "subtotal": pricing.subtotal,
            "shipping_fee": pricing.shipping_fee,
        },
    }
    created_order = await pb.create_record("orders", order_payload)
    order_record_id = (
        created_order.get("id") if isinstance(created_order, dict) else None
    )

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

    payment_id = f"pay_{uuid4().hex}"
    order_code = new_order_code()
    content = transfer_content(order_code)
    response = PublicOrderResponse(
        order_id=order_id,
        status="pending",
        total=order_total,
        currency="VND",
        payment_method=payment_method,
        payment_id=payment_id,
        customer_name=body.customer_name,
        customer_phone=body.customer_phone,
        customer_email=str(body.customer_email) if body.customer_email else None,
    )
    payment_record = {
        "payment_id": payment_id,
        "order_id": order_id,
        "gateway": "payos" if payment_method == "vietqr" else payment_method,
        "method": payment_method,
        "status": "pending",
        "amount": order_total,
        "currency": "VND",
    }

    if payment_method == "vietqr":
        payment_record["request_id"] = str(order_code)
        try:
            link = await payos_client.create_payment(
                order_code=order_code,
                amount=order_total,
                description=content,
                return_url=settings.payos.return_url,
                cancel_url=settings.payos.cancel_url,
                expired_at=int(time.time()) + settings.payos.order_expire_minutes * 60,
            )
            if not link.get("checkoutUrl") or not link.get("qrCode"):
                raise PayosGatewayError("payOS response has no checkout URL or QR")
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
            if not isinstance(exc, PayosGatewayError):
                raise
            raise HTTPException(
                status_code=502,
                detail="VietQR payment could not be initiated",
            ) from exc

        payment_record["raw_payload"] = link
        response.pay_url = link["checkoutUrl"]
        response.qr_code = link["qrCode"]
        response.bank_bin = link.get("bin")
        response.account_number = link.get("accountNumber")
        response.account_name = link.get("accountName")
        response.transfer_content = content
    else:
        payment_record["notes"] = f"Payment method: {payment_method.upper()}"
        if payment_method == "bank":
            qr_url = static_qr_url(settings, order_total, content)
            if qr_url:
                response.qr_code_url = qr_url
                response.bank_bin = settings.vietqr.bank_bin
                response.account_number = settings.vietqr.account_number
                response.account_name = settings.vietqr.account_name
                response.transfer_content = content
                payment_record["notes"] += f", content {content}"

    await pb.create_record("payments", payment_record)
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
    # Same read as the payOS webhook handler: the newest payment for the order.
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
