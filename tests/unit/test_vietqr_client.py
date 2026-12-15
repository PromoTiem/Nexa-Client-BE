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
