"""The two endpoints VietQR.vn calls: get a token, then report a transfer."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings, VietQrSettings, get_settings
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.exception_handlers import register_exception_handlers
from app.interface.routes.webhooks_vietqr import vietqr_webhook_router
from tests.fake_pocketbase import FakePocketBase

CODE = "NXABCDEFGHIJK"
BASE = "/public/webhooks/vietqr"
TOKEN_URL = f"{BASE}/api/token_generate"
SYNC_URL = f"{BASE}/bank/api/transaction-sync"
AUTH = ("vietqr-caller", "s3cret-pass")


def store(order_status: str = "pending", payment_status: str = "pending"):
    return FakePocketBase(
        orders=[{"id": "o1", "order_id": "order_1", "status": order_status}],
        payments=[
            {
                "id": "p1",
                "payment_id": "pay_1",
                "order_id": "order_1",
                "gateway": "vietqr",
                "request_id": CODE,
                "amount": 50000,
                "status": payment_status,
            }
        ],
    )


def app_client(pb: FakePocketBase, **config: str) -> httpx.AsyncClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(vietqr_webhook_router)
    app.dependency_overrides[get_static_pocketbase_client] = lambda: pb
    values = {"callback_username": AUTH[0], "callback_password": AUTH[1], **config}
    app.dependency_overrides[get_settings] = lambda: Settings(
        vietqr=VietQrSettings(**values)
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def transfer(**changes: Any) -> dict[str, Any]:
    return {
        "bankaccount": "0852240768",
        "amount": 50000,
        "transType": "C",
        "content": CODE,
        "transactionid": "tx-1",
        "transactiontime": 1757342061000,
        "referencenumber": "FT123",
        "orderId": CODE,
        **changes,
    }


async def sync(pb: FakePocketBase, body: Any, authorization: str | None = None):
    async with app_client(pb) as client:
        if authorization is None:
            token = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
            authorization = f"Bearer {token}"
        return await client.post(
            SYNC_URL, json=body, headers={"Authorization": authorization}
        )


def statuses(pb: FakePocketBase) -> tuple[str, str]:
    return (
        pb.collections["orders"][0]["status"],
        pb.collections["payments"][0]["status"],
    )


@pytest.mark.asyncio
async def test_token_is_issued_for_the_agreed_credentials() -> None:
    async with app_client(store()) as client:
        response = await client.post(TOKEN_URL, auth=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 300
    assert body["access_token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth,config",
    [
        ((AUTH[0], "wrong"), {}),
        (("wrong", AUTH[1]), {}),
        (None, {}),
        # Unconfigured credentials must not match an empty login.
        (("", ""), {"callback_username": "", "callback_password": ""}),
    ],
)
async def test_token_is_refused(auth, config: dict[str, str]) -> None:
    async with app_client(store(), **config) as client:
        response = await client.post(TOKEN_URL, auth=auth)
    assert response.status_code == 400
    assert response.json()["status"] == "FAILED"
    assert "access_token" not in response.text


@pytest.mark.asyncio
async def test_incoming_transfer_completes_payment_and_order() -> None:
    pb = store()
    response = await sync(pb, transfer())
    assert response.status_code == 200, response.text
    assert response.json() == {
        "error": False,
        "errorReason": "",
        "toastMessage": "Transaction processed",
        "object": {"reftransactionid": "pay_1"},
    }
    assert statuses(pb) == ("paid", "completed")
    assert pb.collections["payments"][0]["trans_id"] == "FT123"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authorization",
    ["", "Basic abc", "Bearer junk", "Bearer 9999999999.deadbeef", "Bearer 1.é"],
)
async def test_callback_without_our_token_changes_nothing(authorization: str) -> None:
    pb = store()
    response = await sync(pb, transfer(), authorization.encode("latin-1"))
    assert response.status_code == 401
    assert response.json()["error"] is True
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_expired_token_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.interface.routes import webhooks_vietqr

    pb = store()
    async with app_client(pb) as client:
        token = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
        later = webhooks_vietqr.time.time() + 301
        monkeypatch.setattr(webhooks_vietqr.time, "time", lambda: later)
        response = await client.post(
            SYNC_URL, json=transfer(), headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 401
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [1000, "abc", None])
async def test_wrong_amount_does_not_mark_order_paid(amount: Any) -> None:
    pb = store()
    response = await sync(pb, transfer(amount=amount))
    assert response.status_code == 400
    assert response.json()["errorReason"] == "AMOUNT_MISMATCH"
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes", [{"transType": "D"}, {"orderId": "NXSOMEONEELSE"}, {"orderId": ""}]
)
async def test_unrelated_transactions_are_acknowledged_and_ignored(
    changes: dict[str, str],
) -> None:
    # VietQR reports every movement on the account; only an error makes it retry.
    pb = store()
    response = await sync(pb, transfer(**changes))
    assert response.status_code == 200
    assert response.json()["object"] == {"reftransactionid": "tx-1"}
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_retry_after_success_is_a_no_op() -> None:
    pb = store(order_status="paid", payment_status="completed")
    response = await sync(pb, transfer(referencenumber="FT999"))
    assert response.status_code == 200
    assert pb.updated == []


def test_main_app_has_vietqr_callbacks_registered() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    assert "post" in paths[TOKEN_URL]
    assert "post" in paths[SYNC_URL]
