"""POST /public/webhooks/payos: the only proof that a QR transfer arrived."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.config import PayosSettings, Settings, get_settings
from app.infrastructure.payos import sign_data
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.exception_handlers import register_exception_handlers
from app.interface.routes.webhooks_payos import payos_webhook_router
from tests.fake_pocketbase import FakePocketBase

KEY = "test-checksum-key"
ORDER_CODE = 1700000000000123
URL = "/public/webhooks/payos"


def webhook(
    amount: int = 50000, code: str = "00", order_code: int = ORDER_CODE
) -> dict[str, Any]:
    data = {
        "orderCode": order_code,
        "amount": amount,
        "description": "NX0000123",
        "reference": "FT123",
        "code": code,
        "desc": "ok",
    }
    return {
        "code": "00",
        "desc": "success",
        "success": True,
        "data": data,
        "signature": sign_data(data, KEY),
    }


def store(order_status: str = "pending", payment_status: str = "pending"):
    return FakePocketBase(
        orders=[{"id": "o1", "order_id": "order_1", "status": order_status}],
        payments=[
            {
                "id": "p1",
                "order_id": "order_1",
                "gateway": "payos",
                "request_id": str(ORDER_CODE),
                "amount": 50000,
                "status": payment_status,
            }
        ],
    )


async def post(pb: FakePocketBase, body: Any, checksum_key: str = KEY):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(payos_webhook_router)
    app.dependency_overrides[get_static_pocketbase_client] = lambda: pb
    app.dependency_overrides[get_settings] = lambda: Settings(
        payos=PayosSettings(checksum_key=checksum_key)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(URL, json=body)


def statuses(pb: FakePocketBase) -> tuple[str, str]:
    return (
        pb.collections["orders"][0]["status"],
        pb.collections["payments"][0]["status"],
    )


@pytest.mark.asyncio
async def test_paid_webhook_completes_payment_and_order() -> None:
    pb = store()
    response = await post(pb, webhook())
    assert response.status_code == 200
    assert response.json() == {"success": True}
    assert statuses(pb) == ("paid", "completed")
    assert pb.collections["payments"][0]["trans_id"] == "FT123"


@pytest.mark.asyncio
async def test_tampered_payload_changes_nothing() -> None:
    pb = store()
    body = webhook()
    body["data"]["amount"] = 1
    assert (await post(pb, body)).status_code == 400
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_unconfigured_checksum_key_rejects_everything() -> None:
    pb = store()
    assert (await post(pb, webhook(), checksum_key="")).status_code == 400
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_underpayment_does_not_mark_order_paid() -> None:
    pb = store()
    assert (await post(pb, webhook(amount=1000))).status_code == 400
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_unknown_order_code_is_acknowledged() -> None:
    # payOS validates a webhook URL by sending a sample order it expects 2xx for.
    pb = store()
    assert (await post(pb, webhook(order_code=123))).status_code == 200
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_failed_transfer_leaves_order_pending() -> None:
    pb = store()
    assert (await post(pb, webhook(code="01"))).status_code == 200
    assert statuses(pb) == ("pending", "failed")


@pytest.mark.asyncio
async def test_replay_after_success_is_a_no_op() -> None:
    pb = store(order_status="paid", payment_status="completed")
    assert (await post(pb, webhook(code="01"))).status_code == 200
    assert statuses(pb) == ("paid", "completed")


def test_main_app_has_payos_webhook_registered() -> None:
    from app.main import app

    assert "post" in app.openapi()["paths"][URL]
