from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.config import (
    EcommerceSettings,
    PayosSettings,
    Settings,
    VietQrSettings,
    get_settings,
)
from app.infrastructure.payos import PayosClient, PayosGatewayError
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.rate_limits import get_limiter
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.exception_handlers import register_exception_handlers
from app.interface.routes.public_order import get_payos_client, public_order_router

SITE_ID = "site_alpha_123"


def configured_payos(**overrides: object) -> PayosSettings:
    values: dict[str, object] = {
        "enabled": True,
        "client_id": "client-1",
        "api_key": "api-1",
        "checksum_key": "test-checksum-key",
        "return_url": "https://admin.test/ecommerce/checkout/success",
        "cancel_url": "https://admin.test/ecommerce/checkout/cancel",
    }
    values.update(overrides)
    return PayosSettings(**values)


def payos_mock(**link: object) -> AsyncMock:
    client = AsyncMock(spec=PayosClient)
    client.create_payment.return_value = {
        "checkoutUrl": "https://pay.payos.test/web/link1",
        "qrCode": "00020101021238EMVQR",
        "bin": "970422",
        "accountNumber": "113366668888",
        "accountName": "NEXA SHOP",
        "paymentLinkId": "link1",
        **link,
    }
    return client


TEST_ECOMMERCE_PRICES: dict[str, int] = {
    "prop_item_1": 50000,
    "prop_item_2": 250000,
    "prop_item_3": 100000,
    "prop_item_cheap": 500,
    "prop_item_valid": 10000,
    "prop_item_expensive": 50000001,
}


def test_ecommerce(**overrides: object) -> EcommerceSettings:
    values: dict[str, object] = {
        "prices": dict(TEST_ECOMMERCE_PRICES),
        "free_shipping_threshold": 0,
        "shipping_fee": 0,
    }
    values.update(overrides)
    return EcommerceSettings(**values)


def create_test_app(
    mock_pb: AsyncMock,
    mock_payos: AsyncMock | None = None,
    payos: PayosSettings | None = None,
    vietqr: VietQrSettings | None = None,
    ecommerce: EcommerceSettings | None = None,
) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(public_order_router)

    app.dependency_overrides[get_static_pocketbase_client] = lambda: mock_pb
    app.dependency_overrides[get_payos_client] = lambda: mock_payos or payos_mock()
    app.dependency_overrides[get_settings] = lambda: Settings(
        rate_limit_storage_uri="memory://",
        payos=payos or configured_payos(),
        vietqr=vietqr or VietQrSettings(),
        ecommerce=ecommerce or test_ecommerce(),
    )
    get_limiter("memory://").storage.reset()
    return app


@pytest.fixture
def mock_pb() -> AsyncMock:
    pb = AsyncMock(spec=PocketBaseClient)
    pb.create_record.return_value = {"id": "rec_test_123"}
    # No product records: these tests price from the configured demo catalogue.
    pb.list_records.return_value = {"items": [], "totalPages": 1}
    pb._static_token = "static-token"
    return pb


@pytest.mark.asyncio
async def test_create_order_cod_success(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Nguyen Van A",
        "customer_phone": "0901234567",
        "customer_email": "nguyenvana@example.com",
        "shipping_address": "123 Le Loi, District 1, Ho Chi Minh City",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "prop_item_1",
                "quantity": 2,
                "unit_price": 50000,
            }
        ],
        "notes": "Please call before delivery",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["order_id"].startswith("order_")
    assert data["status"] == "pending"
    assert data["total"] == 100000
    assert data["currency"] == "VND"
    assert data["payment_method"] == "cod"
    assert data["payment_id"].startswith("pay_")
    assert data["pay_url"] is None
    assert data["qr_code"] is None
    assert data["customer_name"] == "Nguyen Van A"
    assert data["customer_phone"] == "0901234567"
    assert data["customer_email"] == "nguyenvana@example.com"

    # Verify orders collection insert
    order_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "orders"
    ]
    assert len(order_calls) == 1
    order_data = order_calls[0].args[1]
    assert order_data["site_id"] == SITE_ID
    assert order_data["status"] == "pending"
    assert order_data["total"] == 100000
    assert order_data["currency"] == "VND"
    assert order_data["metadata"]["payment_method"] == "cod"
    assert (
        order_data["metadata"]["shipping_address"]
        == "123 Le Loi, District 1, Ho Chi Minh City"
    )

    # Verify order_items collection insert
    item_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "order_items"
    ]
    assert len(item_calls) == 1
    item_data = item_calls[0].args[1]
    assert item_data["property_id"] == "prop_item_1"
    assert item_data["quantity"] == 2
    assert item_data["unit_price"] == 50000
    assert item_data["total_price"] == 100000

    # Verify payments collection insert
    payment_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "payments"
    ]
    assert len(payment_calls) == 1
    payment_data = payment_calls[0].args[1]
    assert payment_data["method"] == "cod"
    assert payment_data["status"] == "pending"
    assert payment_data["amount"] == 100000
    assert payment_data["currency"] == "VND"


def one_item_order(payment_method: str, property_id: str = "prop_item_2") -> dict:
    return {
        "customer_name": "Tran Thi B",
        "customer_phone": "0987654321",
        "payment_method": payment_method,
        "items": [{"property_id": property_id, "quantity": 1, "unit_price": 1}],
    }


async def place_order(app: FastAPI, payload: dict) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)


def created(mock_pb: AsyncMock, collection: str) -> list[dict]:
    return [
        call.args[1]
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == collection
    ]


@pytest.mark.asyncio
async def test_create_order_vietqr_returns_qr_and_records_order_code(
    mock_pb: AsyncMock,
) -> None:
    payos = payos_mock()
    app = create_test_app(mock_pb, mock_payos=payos)

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["payment_method"] == "vietqr"
    assert body["total"] == 250000
    assert body["pay_url"] == "https://pay.payos.test/web/link1"
    assert body["qr_code"] == "00020101021238EMVQR"
    assert body["bank_bin"] == "970422"
    assert body["account_number"] == "113366668888"
    assert body["account_name"] == "NEXA SHOP"

    sent = payos.create_payment.await_args.kwargs
    assert sent["amount"] == 250000
    # payOS caps transfer content at 9 characters for unlinked bank accounts.
    assert len(sent["description"]) == 9
    assert body["transfer_content"] == sent["description"]
    # JavaScript-safe integer, the largest orderCode payOS accepts.
    assert 0 < sent["order_code"] <= 2**53 - 1

    [record] = created(mock_pb, "payments")
    assert record["gateway"] == "payos"
    assert record["method"] == "vietqr"
    assert record["status"] == "pending"
    assert record["amount"] == 250000
    # The webhook finds the payment by this value.
    assert record["request_id"] == str(sent["order_code"])


@pytest.mark.asyncio
async def test_two_vietqr_orders_get_different_order_codes(
    mock_pb: AsyncMock,
) -> None:
    payos = payos_mock()
    app = create_test_app(mock_pb, mock_payos=payos)

    for _ in range(2):
        await place_order(app, one_item_order("vietqr"))

    codes = [call.kwargs["order_code"] for call in payos.create_payment.await_args_list]
    assert codes[0] != codes[1]


@pytest.mark.asyncio
async def test_bank_transfer_returns_static_vietqr_when_account_is_configured(
    mock_pb: AsyncMock,
) -> None:
    app = create_test_app(
        mock_pb,
        vietqr=VietQrSettings(
            bank_bin="970436",
            account_number="0011002233",
            account_name="NEXA SHOP",
        ),
    )

    response = await place_order(app, one_item_order("bank"))

    assert response.status_code == 201, response.text
    body = response.json()
    url = httpx.URL(body["qr_code_url"])
    assert url.host == "img.vietqr.io"
    assert url.path == "/image/970436-0011002233-compact2.png"
    assert url.params["amount"] == "250000"
    assert url.params["addInfo"] == body["transfer_content"]
    assert url.params["accountName"] == "NEXA SHOP"
    assert body["account_number"] == "0011002233"


@pytest.mark.asyncio
async def test_create_order_bank_transfer_success(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Le Van C",
        "customer_phone": "0912345678",
        "payment_method": "bank",
        "items": [
            {
                "property_id": "prop_item_3",
                "quantity": 3,
                "unit_price": 100000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["payment_method"] == "bank"
    assert data["total"] == 300000
    assert data["pay_url"] is None

    payment_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "payments"
    ]
    assert len(payment_calls) == 1
    assert payment_calls[0].args[1]["method"] == "bank"


@pytest.mark.asyncio
async def test_rejection_on_amount_less_than_1000(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "prop_item_cheap",
                "quantity": 1,
                "unit_price": 500,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    data = response.json()
    assert data["detail"] == "Order amount must be at least 1,000 VND"
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_explicit_total_less_than_1000(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "total": 999,
        "items": [
            {
                "property_id": "prop_item_valid",
                "quantity": 1,
                "unit_price": 10000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    assert "Order amount must be at least 1,000 VND" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_amount_greater_than_50_million(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Big Spender",
        "payment_method": "cod",
        "total": 50000001,
        "items": [
            {
                "property_id": "prop_item_expensive",
                "quantity": 1,
                "unit_price": 50000001,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    assert "Order amount must not exceed 50,000,000 VND" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_empty_line_items(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "items": [],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_zero_quantity(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "prop_item_1",
                "quantity": 0,
                "unit_price": 50000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_invalid_site_id(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "prop_item_1",
                "quantity": 1,
                "unit_price": 50000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/public/sites/invalid%20site%20id/orders", json=payload
        )

    assert response.status_code == 400
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_unsupported_payment_method(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "crypto",
        "items": [
            {
                "property_id": "prop_item_1",
                "quantity": 1,
                "unit_price": 50000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    assert "Unsupported payment method" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_on_negative_unit_price(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    payload = {
        "customer_name": "Test User",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "prop_item_1",
                "quantity": 1,
                "unit_price": -100,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": PayosGatewayError("payOS timeout")},
        {"return_value": {"checkoutUrl": "https://pay.payos.test/web/x"}},
    ],
)
async def test_vietqr_failure_returns_502_and_cancels_order(
    mock_pb: AsyncMock, failure: dict
) -> None:
    payos = payos_mock()
    payos.create_payment.configure_mock(**failure)
    app = create_test_app(mock_pb, mock_payos=payos)

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 502
    assert response.json()["detail"] == "VietQR payment could not be initiated"
    [record] = created(mock_pb, "payments")
    assert record["status"] == "failed"
    mock_pb.update_record.assert_awaited_once_with(
        "orders", "rec_test_123", {"status": "cancelled"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", ["enabled", "client_id", "api_key", "checksum_key", "return_url"]
)
async def test_vietqr_incomplete_config_returns_503_before_creating_order(
    mock_pb: AsyncMock, missing: str
) -> None:
    payos = payos_mock()
    empty = False if missing == "enabled" else ""
    app = create_test_app(
        mock_pb, mock_payos=payos, payos=configured_payos(**{missing: empty})
    )

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 503
    assert response.json()["detail"] == "VietQR payments are not available"
    payos.create_payment.assert_not_awaited()
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_order_keeps_shipping_fee_in_persisted_total(mock_pb: AsyncMock) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320000},
            free_shipping_threshold=500000,
            shipping_fee=30000,
        ),
    )
    payload = {
        "customer_name": "Shipping Customer",
        "payment_method": "cod",
        "total": 350000,
        "items": [
            {
                "property_id": "p-ly-gom",
                "quantity": 1,
                "unit_price": 320000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 201
    assert response.json()["total"] == 350000

    order_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "orders"
    ]
    assert len(order_calls) == 1
    order_data = order_calls[0].args[1]
    assert order_data["total"] == 350000
    assert order_data["metadata"]["subtotal"] == 320000
    assert order_data["metadata"]["shipping_fee"] == 30000

    item_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "order_items"
    ]
    assert len(item_calls) == 1
    assert item_calls[0].args[1]["unit_price"] == 320000
    assert item_calls[0].args[1]["total_price"] == 320000

    payment_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "payments"
    ]
    assert len(payment_calls) == 1
    assert payment_calls[0].args[1]["amount"] == 350000


@pytest.mark.asyncio
async def test_tampered_total_is_rejected(mock_pb: AsyncMock) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320000},
            free_shipping_threshold=500000,
            shipping_fee=30000,
        ),
    )
    payload = {
        "customer_name": "Tampered Total",
        "payment_method": "cod",
        "total": 1000,
        "items": [
            {
                "property_id": "p-ly-gom",
                "quantity": 1,
                "unit_price": 1000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    assert "Order total does not match current prices" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_tampered_unit_price_is_ignored(mock_pb: AsyncMock) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320000},
            free_shipping_threshold=500000,
            shipping_fee=30000,
        ),
    )
    payload = {
        "customer_name": "Tampered Price",
        "payment_method": "cod",
        "total": 350000,
        "items": [
            {
                "property_id": "p-ly-gom",
                "quantity": 1,
                "unit_price": 1000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 201
    assert response.json()["total"] == 350000

    item_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "order_items"
    ]
    assert len(item_calls) == 1
    assert item_calls[0].args[1]["unit_price"] == 320000
    assert item_calls[0].args[1]["total_price"] == 320000
    payment_calls = [
        call
        for call in mock_pb.create_record.call_args_list
        if call.args[0] == "payments"
    ]
    assert len(payment_calls) == 1
    assert payment_calls[0].args[1]["amount"] == 350000


@pytest.mark.asyncio
async def test_total_omitted_still_uses_server_price(mock_pb: AsyncMock) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320000},
            free_shipping_threshold=500000,
            shipping_fee=30000,
        ),
    )
    payload = {
        "customer_name": "No Total",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "p-ly-gom",
                "quantity": 1,
                "unit_price": 1000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 201
    assert response.json()["total"] == 350000


@pytest.mark.asyncio
async def test_unknown_product_is_rejected(mock_pb: AsyncMock) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320000},
            free_shipping_threshold=500000,
            shipping_fee=30000,
        ),
    )
    payload = {
        "customer_name": "Unknown Product",
        "payment_method": "cod",
        "total": 350000,
        "items": [
            {
                "property_id": "p-not-in-catalogue",
                "quantity": 1,
                "unit_price": 1000,
            }
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)

    assert response.status_code == 422
    assert "Unknown product" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_main_app_has_public_order_route_registered(
    client: httpx.AsyncClient, mock_pb: AsyncMock
) -> None:
    from app.main import app

    app.dependency_overrides[get_static_pocketbase_client] = lambda: mock_pb
    payload = {
        "customer_name": "End to End",
        "payment_method": "cod",
        "items": [
            {
                "property_id": "p-ly-gom",
                "quantity": 1,
                "unit_price": 320000,
            }
        ],
    }

    response = await client.post(f"/public/sites/{SITE_ID}/orders", json=payload)
    assert response.status_code == 201
    assert response.json()["status"] == "pending"
