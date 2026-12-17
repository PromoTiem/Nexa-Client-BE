"""VietQR.vn client: the calls we make to api.vietqr.org."""

import base64
import hashlib
import json

import httpx
import pytest

from app.infrastructure.vietqr import VietQrClient, VietQrGatewayError


def make_client(handler) -> VietQrClient:
    return VietQrClient(
        username="api-user",
        password="api-pass",
        endpoint="https://vietqr.test",
        retry_backoff=0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def gateway(reply: httpx.Response, seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/vqr/api/token_generate":
            return httpx.Response(200, json={"access_token": "vqr-token"})
        if seen is not None:
            seen.append(request)
        return reply

    return handler


async def create(client: VietQrClient) -> dict:
    return await client.create_qr(
        order_code="NXABCDEFGHIJK",
        amount=50000,
        bank_code="MB",
        bank_account="0852240768",
        account_name="NEXA SHOP",
    )


@pytest.mark.asyncio
async def test_dynamic_qr_logs_in_then_generates() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/vqr/api/token_generate":
            return httpx.Response(200, json={"access_token": "vqr-token"})
        return httpx.Response(200, json={"qrCode": "000201", "qrLink": "https://q"})

    assert await create(make_client(handler)) == {
        "qrCode": "000201",
        "qrLink": "https://q",
    }
    login, generate = requests
    basic = base64.b64encode(b"api-user:api-pass").decode()
    assert login.headers["authorization"] == f"Basic {basic}"
    assert generate.url.path == "/vqr/api/qr/generate-customer"
    assert generate.headers["authorization"] == "Bearer vqr-token"
    assert json.loads(generate.content) == {
        "qrType": 0,
        "transType": "C",
        "amount": 50000,
        "orderId": "NXABCDEFGHIJK",
        "content": "NXABCDEFGHIJK",
        "bankCode": "MB",
        "bankAccount": "0852240768",
        "userBankName": "NEXA SHOP",
    }


@pytest.mark.asyncio
async def test_check_order_signs_account_and_username() -> None:
    seen: list[httpx.Request] = []
    reply = httpx.Response(200, json=[{"orderId": "NX1", "status": 1}])

    result = await make_client(gateway(reply, seen)).check_order("NX1", "0852240768")

    assert result == [{"orderId": "NX1", "status": 1}]
    assert seen[0].url.path == "/vqr/api/transactions/check-order"
    assert json.loads(seen[0].content) == {
        "bankAccount": "0852240768",
        "type": "0",
        "value": "NX1",
        "checkSum": hashlib.md5(b"0852240768api-user").hexdigest(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(400, json={"status": "FAILED", "message": "E34"}),
        httpx.Response(200, json={"status": "FAILED", "message": "E34"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(503),
    ],
)
async def test_rejected_or_malformed_answers_raise(reply: httpx.Response) -> None:
    with pytest.raises(VietQrGatewayError):
        await create(make_client(gateway(reply)))


@pytest.mark.asyncio
async def test_login_without_token_raises() -> None:
    client = make_client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(VietQrGatewayError):
        await create(client)


@pytest.mark.asyncio
async def test_network_errors_surface_as_gateway_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(VietQrGatewayError):
        await create(make_client(handler))


@pytest.mark.asyncio
async def test_access_token_is_cached_and_refreshed_after_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.infrastructure.vietqr import client as vqr_mod

    now = [1000.0]
    monkeypatch.setattr(vqr_mod.time, "monotonic", lambda: now[0])

    login_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls
        if request.url.path == "/vqr/api/token_generate":
            login_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"tok-{login_calls}", "expires_in": 300},
            )
        return httpx.Response(200, json={"qrCode": "000201"})

    client = make_client(handler)
    await create(client)
    await create(client)
    assert login_calls == 1

    # Advance past (300 - 30)s expiry margin -> triggers refresh.
    now[0] += 275.0
    await create(client)
    assert login_calls == 2


@pytest.mark.asyncio
async def test_cached_token_refreshes_once_on_401() -> None:
    login_calls = 0
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls
        if request.url.path == "/vqr/api/token_generate":
            login_calls += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{login_calls}", "expires_in": 300}
            )
        seen_auth.append(request.headers["authorization"])
        if len(seen_auth) == 2:
            return httpx.Response(401, json={"status": "FAILED", "message": "EXPIRED"})
        return httpx.Response(200, json={"qrCode": "000201"})

    client = make_client(handler)
    await create(client)
    await create(client)
    assert login_calls == 2
    assert seen_auth == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2"]


@pytest.mark.asyncio
async def test_create_qr_does_not_retry_on_read_timeout() -> None:
    generate_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal generate_attempts
        if request.url.path == "/vqr/api/token_generate":
            return httpx.Response(200, json={"access_token": "vqr-token"})
        generate_attempts += 1
        raise httpx.ReadTimeout("slow upstream", request=request)

    with pytest.raises(VietQrGatewayError):
        await create(make_client(handler))
    assert generate_attempts == 1


@pytest.mark.asyncio
async def test_create_qr_retries_pre_send_connect_timeout_and_check_order_retries_read_timeout() -> (
    None
):
    qr_attempts = 0

    def qr_handler(request: httpx.Request) -> httpx.Response:
        nonlocal qr_attempts
        if request.url.path == "/vqr/api/token_generate":
            return httpx.Response(200, json={"access_token": "vqr-token"})
        qr_attempts += 1
        if qr_attempts == 1:
            raise httpx.ConnectTimeout("connect timeout", request=request)
        return httpx.Response(200, json={"qrCode": "000201"})

    assert (await create(make_client(qr_handler)))["qrCode"] == "000201"
    assert qr_attempts == 2

    check_attempts = 0

    def check_handler(request: httpx.Request) -> httpx.Response:
        nonlocal check_attempts
        if request.url.path == "/vqr/api/token_generate":
            return httpx.Response(200, json={"access_token": "vqr-token"})
        check_attempts += 1
        if check_attempts == 1:
            raise httpx.ReadTimeout("read timeout", request=request)
        return httpx.Response(200, json=[{"status": 1}])

    assert await make_client(check_handler).check_order("NX1", "0852240768") == [
        {"status": 1}
    ]
    assert check_attempts == 2


@pytest.mark.asyncio
async def test_shared_http_client_reused_and_closed_cleanly() -> None:
    from app.infrastructure.vietqr import (
        close_shared_vietqr_http_client,
        get_shared_vietqr_http_client,
    )

    c1 = get_shared_vietqr_http_client()
    c2 = get_shared_vietqr_http_client()
    assert c1 is c2
    assert c1.timeout.connect == 5.0
    assert c1.timeout.read == 15.0
    await close_shared_vietqr_http_client()
    assert c1.is_closed
    c3 = get_shared_vietqr_http_client()
    assert c3 is not c1
    await close_shared_vietqr_http_client()
