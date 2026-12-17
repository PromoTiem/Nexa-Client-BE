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
        ("fulfilled", [vietqr_payment()]),
        ("cancelled", [vietqr_payment()]),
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row,should_pay",
    [
        (
            {"orderId": "NX1", "status": 1, "amount": "50000", "transType": "CREDIT"},
            True,
        ),
        ({"orderId": "NX1", "status": 1, "amount": "50000", "transType": "C"}, True),
        ({"orderId": "NX1", "status": 1, "amount": 50000, "transType": "D"}, False),
        ({"orderId": "NX1", "status": 1, "amount": 50000, "transType": "DEBIT"}, False),
        ({"orderId": "NX1", "status": 1, "amount": 50000}, False),
        ({"orderId": "NX1", "status": 1, "amount": None, "transType": "C"}, False),
        (
            {"orderId": "NX1", "status": 1, "amount": "not-a-number", "transType": "C"},
            False,
        ),
        ({"orderId": "NX1", "status": 1, "amount": True, "transType": "C"}, False),
    ],
)
async def test_reconcile_validates_trans_type_and_safely_coerces_amount(
    row: dict[str, Any], should_pay: bool
) -> None:
    pb = order_store()
    gateway = AsyncMock(spec=VietQrClient)
    gateway.check_order.return_value = [row]

    await reconcile(pb, [vietqr_payment()], gateway)

    if should_pay:
        pb.update_record.assert_any_await(
            "orders", "order_rec", {"status": "paid"}, token="token", user_id="user_1"
        )
    else:
        pb.update_record.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_order_payment_dispatches_momo_drain_vs_vietqr() -> None:
    from app.infrastructure.momo.dto import MomoQueryResponse

    pb = order_store()
    service = TransactionalService()
    service.get_order = AsyncMock(return_value={"order_id": "ORD-1", "status": "paid"})

    momo_payments = [
        {
            "id": "pay_momo",
            "order_id": "ORD-1",
            "gateway": "momo",
            "method": "momo",
            "status": "pending",
            "request_id": "req_momo_1",
        }
    ]
    service._order_children = AsyncMock(return_value=momo_payments)
    momo_client = AsyncMock()
    momo_client.query_payment.return_value = MomoQueryResponse(
        partnerCode="MOMO",
        orderId="ORD-1",
        requestId="req_momo_1",
        amount=50000,
        transId=12345,
        resultCode=0,
        message="OK",
    )
    vietqr_client = AsyncMock(spec=VietQrClient)

    await service.reconcile_order_payment(
        pb,
        "token",
        "ORD-1",
        "user_1",
        payments=momo_payments,
        vietqr_client=vietqr_client,
        momo_client=momo_client,
    )

    momo_client.query_payment.assert_awaited_once_with(
        order_id="ORD-1", request_id="req_momo_1"
    )
    vietqr_client.check_order.assert_not_called()
