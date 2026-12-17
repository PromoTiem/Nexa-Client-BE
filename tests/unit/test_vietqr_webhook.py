"""The two endpoints VietQR.vn calls: get a token, then report a transfer."""

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings, VietQrSettings, get_settings
from app.infrastructure.rate_limits import get_limiter
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.exception_handlers import register_exception_handlers
from app.interface.routes.webhooks_vietqr import vietqr_webhook_router
from tests.fake_pocketbase import FakePocketBase

CODE = "NXABCDEFGHIJK"
BASE = "/public/webhooks/vietqr"
TOKEN_URL = f"{BASE}/api/token_generate"
SYNC_URL = f"{BASE}/bank/api/transaction-sync"
AUTH = ("vietqr-caller", "s3cret-pass")


def store(
    order_status: str = "pending",
    payment_status: str = "pending",
    *,
    order_deleted_at: str = "",
    include_order: bool = True,
    payment_amount: int = 50000,
):
    orders = (
        [
            {
                "id": "o1",
                "order_id": "order_1",
                "status": order_status,
                "deleted_at": order_deleted_at,
            }
        ]
        if include_order
        else []
    )
    return FakePocketBase(
        orders=orders,
        payments=[
            {
                "id": "p1",
                "payment_id": "pay_1",
                "order_id": "order_1",
                "gateway": "vietqr",
                "request_id": CODE,
                "amount": payment_amount,
                "status": payment_status,
            }
        ],
    )


def app_client(pb: Any, *, pb_override: Any = None, **config: Any) -> httpx.AsyncClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(vietqr_webhook_router)
    app.dependency_overrides[get_static_pocketbase_client] = (
        pb_override if pb_override is not None else (lambda: pb)
    )
    values: dict[str, Any] = {
        "enabled": True,
        "callback_username": AUTH[0],
        "callback_password": AUTH[1],
        **config,
    }
    app.dependency_overrides[get_settings] = lambda: Settings(
        rate_limit_storage_uri="memory://",
        vietqr=VietQrSettings(**values),
    )
    get_limiter("memory://").storage.reset()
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
    assert "post" in paths["/public/webhooks/momo/ipn"]


@pytest.mark.asyncio
async def test_unauthenticated_callback_never_resolves_pocketbase_admin() -> None:
    """Bearer token validation must run before get_static_pocketbase_client (no DoS)."""
    pb_factory = AsyncMock(
        side_effect=AssertionError("PB admin auth must not be called")
    )
    async with app_client(store(), pb_override=pb_factory) as client:
        response = await client.post(
            SYNC_URL,
            json=transfer(),
            headers={"Authorization": "Bearer invalid.token.sig"},
        )
    assert response.status_code == 401
    assert response.json()["errorReason"] == "INVALID_TOKEN"
    pb_factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_vietqr_returns_503_on_both_webhook_routes() -> None:
    pb_factory = AsyncMock(
        side_effect=AssertionError("PB admin auth must not be called")
    )
    async with app_client(store(), pb_override=pb_factory, enabled=False) as client:
        token_resp = await client.post(TOKEN_URL, auth=AUTH)
        sync_resp = await client.post(
            SYNC_URL,
            json=transfer(),
            headers={"Authorization": "Bearer anything"},
        )
    assert token_resp.status_code == 503
    assert sync_resp.status_code == 503
    pb_factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_uses_domain_separated_jti_and_accepts_case_insensitive_bearer() -> (
    None
):
    pb = store()
    async with app_client(pb) as client:
        t1 = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
        t2 = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
        assert len(t1.split(".")) == 3
        assert t1 != t2  # distinct jti
        response = await client.post(
            SYNC_URL,
            json=transfer(),
            headers={"Authorization": f"bearer {t1}"},
        )
    assert response.status_code == 200
    assert statuses(pb) == ("paid", "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_account", ["9999999999", "", None])
async def test_bankaccount_mismatch_rejected_when_configured(bad_account: Any) -> None:
    pb = store()
    async with app_client(pb, bank_account="0852240768") as client:
        token = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
        response = await client.post(
            SYNC_URL,
            json=transfer(bankaccount=bad_account),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 400
    assert response.json()["errorReason"] == "BANK_ACCOUNT_MISMATCH"
    assert statuses(pb) == ("pending", "pending")


@pytest.mark.asyncio
async def test_amount_parsing_rejects_bool_and_accepts_numeric_string() -> None:
    pb_bool = store(payment_amount=1)
    resp_bool = await sync(pb_bool, transfer(amount=True))
    assert resp_bool.status_code == 400
    assert resp_bool.json()["errorReason"] == "AMOUNT_MISMATCH"
    assert statuses(pb_bool) == ("pending", "pending")

    pb_str = store(payment_amount=50000)
    resp_str = await sync(pb_str, transfer(amount="50000"))
    assert resp_str.status_code == 200
    assert statuses(pb_str) == ("paid", "completed")


@pytest.mark.asyncio
async def test_partial_write_repair_marks_pending_order_paid_on_retry() -> None:
    pb = store(order_status="pending", payment_status="completed")
    response = await sync(pb, transfer())
    assert response.status_code == 200
    assert statuses(pb) == ("paid", "completed")
    assert len(pb.updated) == 1
    assert pb.updated[0][0] == "orders"


@pytest.mark.asyncio
@pytest.mark.parametrize("order_status", ["cancelled", "fulfilled"])
async def test_terminal_order_status_is_not_overwritten(order_status: str) -> None:
    pb = store(order_status=order_status, payment_status="pending")
    response = await sync(pb, transfer())
    assert response.status_code == 200
    assert statuses(pb) == (order_status, "pending")
    assert pb.updated == []


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_status", ["failed", "refunded"])
async def test_terminal_payment_status_is_not_overwritten(payment_status: str) -> None:
    pb = store(order_status="pending", payment_status=payment_status)
    response = await sync(pb, transfer())
    assert response.status_code == 200
    assert statuses(pb) == ("pending", payment_status)
    assert pb.updated == []


@pytest.mark.asyncio
async def test_missing_or_soft_deleted_order_acknowledged_cleanly() -> None:
    pb_missing = store(include_order=False)
    resp_missing = await sync(pb_missing, transfer())
    assert resp_missing.status_code == 200
    assert pb_missing.updated == []

    pb_deleted = store(order_deleted_at="2026-11-10T00:00:00Z")
    resp_deleted = await sync(pb_deleted, transfer())
    assert resp_deleted.status_code == 200
    assert pb_deleted.updated == []


@pytest.mark.asyncio
async def test_webhook_token_endpoint_is_rate_limited() -> None:
    pb = store()
    async with app_client(pb) as client:
        codes = [
            (await client.post(TOKEN_URL, auth=AUTH)).status_code for _ in range(31)
        ]
    assert codes[:30] == [200] * 30
    assert codes[30] == 429


@pytest.mark.asyncio
async def test_webhook_sync_endpoint_is_rate_limited() -> None:
    pb = store()
    async with app_client(pb) as client:
        token = (await client.post(TOKEN_URL, auth=AUTH)).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        codes = [
            (
                await client.post(
                    SYNC_URL, json=transfer(transType="D"), headers=headers
                )
            ).status_code
            for _ in range(121)
        ]
    assert codes[:120] == [200] * 120
    assert codes[120] == 429
