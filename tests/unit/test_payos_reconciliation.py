"""Manual reconciliation asks payOS when a webhook never arrived."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.application.services.transactional_service import TransactionalService
from app.infrastructure.payos import PayosClient, PayosGatewayError


def order_store(status: str = "pending") -> AsyncMock:
    pb = AsyncMock()

    def find_one(collection, filter_str, token=None):
        if collection == "orders":
            return {
                "id": "order_rec",
                "order_id": "ORD-1",
                "site_id": "site_1",
                "status": status,
                "total": 50000,
            }
        return {"id": "site_rec", "site_id": "site_1", "status": "active"}

    pb.find_one_by_filter.side_effect = find_one
    return pb


def payos_payment(**extra: Any) -> dict[str, Any]:
    return {
        "id": "pay_rec",
        "order_id": "ORD-1",
        "gateway": "payos",
        "method": "vietqr",
        "status": "pending",
        "request_id": "42",
        "amount": 50000,
        **extra,
    }


async def reconcile(
    pb: AsyncMock, payments: list, gateway: AsyncMock
) -> dict[str, Any]:
    service = TransactionalService()
    service._order_children = AsyncMock(return_value=payments)
    service.get_order = AsyncMock(return_value={"order_id": "ORD-1"})
    return await service.reconcile_payos_payment(
        pb, "token", "ORD-1", "user_1", payos_client=gateway
    )


def gateway_reporting(status: str, amount_paid: int = 0) -> AsyncMock:
    gateway = AsyncMock(spec=PayosClient)
    gateway.get_payment.return_value = {"status": status, "amountPaid": amount_paid}
    return gateway


@pytest.mark.asyncio
async def test_paid_in_full_marks_payment_and_order() -> None:
    pb, gateway = order_store(), gateway_reporting("PAID", 50000)
    await reconcile(pb, [payos_payment()], gateway)
    gateway.get_payment.assert_awaited_once_with(42)
    pb.update_record.assert_any_await(
        "payments",
        "pay_rec",
        {"status": "completed"},
        token="token",
        user_id="user_1",
    )
    pb.update_record.assert_any_await(
        "orders", "order_rec", {"status": "paid"}, token="token", user_id="user_1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELLED", "EXPIRED", "FAILED"])
async def test_dead_link_fails_payment_only(status: str) -> None:
    pb = order_store()
    await reconcile(pb, [payos_payment()], gateway_reporting(status))
    pb.update_record.assert_awaited_once_with(
        "payments", "pay_rec", {"status": "failed"}, token="token", user_id="user_1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,amount_paid",
    [("PENDING", 0), ("PROCESSING", 0), ("UNDERPAID", 1000), ("PAID", 1000)],
)
async def test_unfinished_or_short_payment_changes_nothing(
    status: str, amount_paid: int
) -> None:
    pb = order_store()
    await reconcile(pb, [payos_payment()], gateway_reporting(status, amount_paid))
    pb.update_record.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_error_changes_nothing() -> None:
    pb, gateway = order_store(), AsyncMock(spec=PayosClient)
    gateway.get_payment.side_effect = PayosGatewayError("down")
    await reconcile(pb, [payos_payment()], gateway)
    pb.update_record.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_status,payments",
    [
        ("paid", [payos_payment()]),
        ("pending", []),
        ("pending", [payos_payment(gateway="cod", method="cod", request_id="")]),
    ],
)
async def test_nothing_to_reconcile_skips_the_gateway(
    order_status: str, payments: list
) -> None:
    pb, gateway = order_store(order_status), gateway_reporting("PAID", 50000)
    await reconcile(pb, payments, gateway)
    gateway.get_payment.assert_not_called()
    pb.update_record.assert_not_called()
