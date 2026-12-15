"""Manual reconciliation asks VietQR.vn when a callback never arrived."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.application.services.transactional_service import TransactionalService
from app.config import Settings, VietQrSettings
from app.infrastructure.vietqr import VietQrClient, VietQrGatewayError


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


def vietqr_payment(**extra: Any) -> dict[str, Any]:
    return {
        "id": "pay_rec",
        "order_id": "ORD-1",
        "gateway": "vietqr",
        "method": "vietqr",
        "status": "pending",
        "request_id": "NX1",
        "amount": 50000,
        **extra,
    }


async def reconcile(
    pb: AsyncMock, payments: list, gateway: AsyncMock
) -> dict[str, Any]:
    service = TransactionalService()
    service._order_children = AsyncMock(return_value=payments)
    service.get_order = AsyncMock(return_value={"order_id": "ORD-1"})
    return await service.reconcile_vietqr_payment(
        pb, "token", "ORD-1", "user_1", vietqr_client=gateway
    )


@pytest.fixture(autouse=True)
def configured_account(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(vietqr=VietQrSettings(bank_account="0852240768"))
    monkeypatch.setattr(
        "app.application.services.transactional_service.get_settings",
        lambda: settings,
    )


def gateway_reporting(*rows: tuple[int, int]) -> AsyncMock:
    """``(status, amount)`` rows: 0 waiting, 1 paid, 2 expired."""
    gateway = AsyncMock(spec=VietQrClient)
    gateway.check_order.return_value = [
        {"orderId": "NX1", "status": status, "amount": amount, "transType": "C"}
        for status, amount in rows
    ]
    return gateway


@pytest.mark.asyncio
async def test_paid_in_full_marks_payment_and_order() -> None:
    pb, gateway = order_store(), gateway_reporting((2, 50000), (1, 50000))
    await reconcile(pb, [vietqr_payment()], gateway)
    gateway.check_order.assert_awaited_once_with("NX1", "0852240768")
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
async def test_expired_qr_fails_payment_only() -> None:
    pb = order_store()
    await reconcile(pb, [vietqr_payment()], gateway_reporting((2, 50000)))
    pb.update_record.assert_awaited_once_with(
        "payments", "pay_rec", {"status": "failed"}, token="token", user_id="user_1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [(0, 50000)], [(1, 1000)], [(0, 1), (2, 1)]])
async def test_unfinished_or_short_payment_changes_nothing(rows: list) -> None:
    pb = order_store()
    await reconcile(pb, [vietqr_payment()], gateway_reporting(*rows))
    pb.update_record.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_error_changes_nothing() -> None:
    pb, gateway = order_store(), AsyncMock(spec=VietQrClient)
    gateway.check_order.side_effect = VietQrGatewayError("down")
    await reconcile(pb, [vietqr_payment()], gateway)
    pb.update_record.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_status,payments",
    [
        ("paid", [vietqr_payment()]),
        ("pending", []),
        ("pending", [vietqr_payment(gateway="cod", method="cod", request_id="")]),
    ],
)
async def test_nothing_to_reconcile_skips_the_gateway(
    order_status: str, payments: list
) -> None:
    pb, gateway = order_store(order_status), gateway_reporting((1, 50000))
    await reconcile(pb, payments, gateway)
    gateway.check_order.assert_not_called()
    pb.update_record.assert_not_called()
