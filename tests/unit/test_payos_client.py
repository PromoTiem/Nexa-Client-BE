"""payOS client: signatures, requests and gateway errors.

Expected signatures were produced with the official ``payos`` 1.1.1 SDK, so these
tests do not grade the implementation with itself.
"""

import json
from typing import Any

import httpx
import pytest

from app.infrastructure.payos import (
    PayosClient,
    PayosGatewayError,
    sign_data,
    sign_payment_request,
    verify_data_signature,
)

KEY = "test-checksum-key"
REQUEST_SIGNATURE = "a9dead596284b1a7fbb3fe51c0c492faa6626c00dfcf67f0c8e52a42b2711ffc"
DATA = {
    "orderCode": 1700000000000123,
    "amount": 50000,
    "description": "NX0000123",
    "reference": "FT123",
    "counterAccountName": None,
    "counterAccountBankId": "",
    "code": "00",
    "desc": "Thành công",
}
DATA_SIGNATURE = "c08b3b929a391a9f70d8a5ebad45240bb783d29823b412b960364921b8191cf5"


def test_payment_request_signature_matches_official_sdk() -> None:
    signature = sign_payment_request(
        amount=50000,
        cancel_url="https://shop.test/cancel",
        description="NX0000123",
        order_code=1700000000000123,
        return_url="https://shop.test/success",
        checksum_key=KEY,
    )
    assert signature == REQUEST_SIGNATURE


def test_data_signature_matches_official_sdk() -> None:
    assert sign_data(DATA, KEY) == DATA_SIGNATURE
    assert verify_data_signature(DATA, DATA_SIGNATURE, KEY)


@pytest.mark.parametrize(
    "data,signature,key",
    [
        ({**DATA, "amount": 1}, DATA_SIGNATURE, KEY),
        (DATA, "0" * 64, KEY),
        (DATA, None, KEY),
        (DATA, "chữ ký", KEY),
        (DATA, DATA_SIGNATURE, ""),
        (None, DATA_SIGNATURE, KEY),
    ],
)
def test_bad_signatures_are_rejected(data: Any, signature: Any, key: str) -> None:
    assert not verify_data_signature(data, signature, key)


def make_client(handler) -> PayosClient:
    return PayosClient(
        client_id="client-1",
        api_key="api-1",
        checksum_key=KEY,
        endpoint="https://payos.test",
        retry_backoff=0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def create(client: PayosClient) -> dict[str, Any]:
    return await client.create_payment(
        order_code=1700000000000123,
        amount=50000,
        description="NX0000123",
        return_url="https://shop.test/success",
        cancel_url="https://shop.test/cancel",
        expired_at=1800000000,
    )


@pytest.mark.asyncio
async def test_create_payment_sends_signed_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"code": "00", "data": {"qrCode": "QR"}})

    assert await create(make_client(handler)) == {"qrCode": "QR"}
    assert str(seen[0].url) == "https://payos.test/v2/payment-requests"
    assert seen[0].headers["x-client-id"] == "client-1"
    assert seen[0].headers["x-api-key"] == "api-1"
    assert json.loads(seen[0].content) == {
        "orderCode": 1700000000000123,
        "amount": 50000,
        "description": "NX0000123",
        "returnUrl": "https://shop.test/success",
        "cancelUrl": "https://shop.test/cancel",
        "expiredAt": 1800000000,
        "signature": REQUEST_SIGNATURE,
    }


@pytest.mark.asyncio
async def test_get_payment_reads_by_order_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v2/payment-requests/42"
        return httpx.Response(200, json={"code": "00", "data": {"status": "PAID"}})

    assert await make_client(handler).get_payment(42) == {"status": "PAID"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"code": "231", "desc": "duplicate"}),
        httpx.Response(200, json={"code": "00", "data": None}),
        httpx.Response(200, text="<html>"),
        httpx.Response(401, json={"code": "401"}),
    ],
)
async def test_rejected_or_malformed_responses_raise(response: httpx.Response) -> None:
    with pytest.raises(PayosGatewayError):
        await create(make_client(lambda request: response))


@pytest.mark.asyncio
async def test_server_errors_are_retried_then_raised() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503)

    with pytest.raises(PayosGatewayError):
        await make_client(handler).get_payment(42)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_network_errors_surface_as_gateway_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(PayosGatewayError):
        await make_client(handler).get_payment(42)
