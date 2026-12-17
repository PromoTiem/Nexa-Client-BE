from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.config import (
    EcommerceSettings,
    Settings,
    VietQrSettings,
    get_settings,
)
from app.infrastructure.pocketbase.client import PocketBaseClient
from app.infrastructure.rate_limits import get_limiter
from app.infrastructure.vietqr import VietQrClient, VietQrGatewayError
from app.interface.dependencies import get_static_pocketbase_client
from app.interface.exception_handlers import register_exception_handlers
from app.interface.routes.public_order import get_vietqr_client, public_order_router

SITE_ID = "site_alpha_123"


def configured_vietqr(**overrides: object) -> VietQrSettings:
    values: dict[str, object] = {
        "enabled": True,
        "username": "api-user",
        "password": "api-pass",
        "callback_username": "vietqr-caller",
        "callback_password": "s3cret-pass",
        "bank_code": "MB",
        "bank_account": "0852240768",
        "account_name": "NEXA SHOP",
    }
    values.update(overrides)
    return VietQrSettings(**values)


def vietqr_mock(**qr: object) -> AsyncMock:
    client = AsyncMock(spec=VietQrClient)
    client.create_qr.return_value = {
        "qrCode": "00020101021238EMVQR",
        "qrLink": "https://pro.vietqr.test/qr-generated?token=abc",
        "bankCode": "MB",
        "bankAccount": "0852240768",
        "userBankName": "NEXA SHOP",
        "content": "NXCONTENT",
        "vaAccount": "",
        **qr,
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
    mock_vietqr: AsyncMock | None = None,
    vietqr: VietQrSettings | None = None,
    ecommerce: EcommerceSettings | None = None,
    **extra_settings: object,
) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(public_order_router)

    app.dependency_overrides[get_static_pocketbase_client] = lambda: mock_pb
    app.dependency_overrides[get_vietqr_client] = lambda: mock_vietqr or vietqr_mock()
    app.dependency_overrides[get_settings] = lambda: Settings(
        rate_limit_storage_uri="memory://",
        vietqr=vietqr or configured_vietqr(),
        ecommerce=ecommerce or test_ecommerce(),
        **extra_settings,
    )
    get_limiter("memory://").storage.reset()
    return app


@pytest.fixture
def mock_pb() -> AsyncMock:
    pb = AsyncMock(spec=PocketBaseClient)
    pb.find_one_by_filter.return_value = {
        "id": "site_rec_1",
        "site_id": SITE_ID,
        "config": {},
    }
    pb.create_record.return_value = {
        "id": "rec_test_123",
        "created_at": "2026-11-16T12:00:00Z",
    }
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
    vietqr = vietqr_mock()
    app = create_test_app(mock_pb, mock_vietqr=vietqr)

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["payment_method"] == "vietqr"
    assert body["total"] == 250000
    assert body["pay_url"] == "https://pro.vietqr.test/qr-generated?token=abc"
    assert body["qr_code"] == "00020101021238EMVQR"
    assert body["bank_code"] == "MB"
    assert body["account_number"] == "0852240768"
    assert body["account_name"] == "NEXA SHOP"
    # What VietQR put in the QR, which the bank may have prefixed.
    assert body["transfer_content"] == "NXCONTENT"

    sent = vietqr.create_qr.await_args.kwargs
    assert sent["amount"] == 250000
    assert sent["bank_account"] == "0852240768"
    # VietQR.vn caps orderId at 13 characters, no special characters.
    assert len(sent["order_code"]) == 13 and sent["order_code"].isalnum()

    [record] = created(mock_pb, "payments")
    assert record["gateway"] == "vietqr"
    assert record["method"] == "vietqr"
    assert record["status"] == "pending"
    assert record["amount"] == 250000
    # The callback finds the payment by this value.
    assert record["request_id"] == sent["order_code"]


@pytest.mark.asyncio
async def test_virtual_account_is_the_one_shown(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb, mock_vietqr=vietqr_mock(vaAccount="VQRQ123"))
    response = await place_order(app, one_item_order("vietqr"))
    assert response.json()["account_number"] == "VQRQ123"


@pytest.mark.asyncio
async def test_two_vietqr_orders_get_different_order_codes(
    mock_pb: AsyncMock,
) -> None:
    vietqr = vietqr_mock()
    app = create_test_app(mock_pb, mock_vietqr=vietqr)

    for _ in range(2):
        await place_order(app, one_item_order("vietqr"))

    codes = [call.kwargs["order_code"] for call in vietqr.create_qr.await_args_list]
    assert codes[0] != codes[1]


@pytest.mark.asyncio
async def test_bank_transfer_returns_static_vietqr_when_account_is_configured(
    mock_pb: AsyncMock,
) -> None:
    # A receiving account is enough; no VietQR.vn API credentials are needed.
    app = create_test_app(
        mock_pb,
        vietqr=VietQrSettings(
            bank_code="970436",
            bank_account="0011002233",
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
        {"side_effect": VietQrGatewayError("VietQR timeout")},
        {"return_value": {"qrLink": "https://pro.vietqr.test/x"}},
    ],
)
async def test_vietqr_failure_returns_502_and_cancels_order(
    mock_pb: AsyncMock, failure: dict
) -> None:
    vietqr = vietqr_mock()
    vietqr.create_qr.configure_mock(**failure)
    app = create_test_app(mock_pb, mock_vietqr=vietqr)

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
    "missing",
    [
        "enabled",
        "username",
        "password",
        "callback_username",
        "callback_password",
        "bank_code",
        "bank_account",
        "account_name",
    ],
)
async def test_vietqr_incomplete_config_returns_503_before_creating_order(
    mock_pb: AsyncMock, missing: str
) -> None:
    vietqr = vietqr_mock()
    empty = False if missing == "enabled" else ""
    app = create_test_app(
        mock_pb, mock_vietqr=vietqr, vietqr=configured_vietqr(**{missing: empty})
    )

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 503
    assert response.json()["detail"] == "VietQR payments are not available"
    vietqr.create_qr.assert_not_awaited()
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


@pytest.mark.asyncio
async def test_momo_payment_method_rejected_in_drain_mode(mock_pb: AsyncMock) -> None:
    app = create_test_app(mock_pb)
    response = await place_order(app, one_item_order("momo"))
    assert response.status_code == 422
    assert "Unsupported payment method" in response.text
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vietqr_cfg",
    [
        VietQrSettings(bank_code="", bank_account="0011002233"),
        VietQrSettings(bank_code="970436", bank_account=""),
    ],
)
async def test_bank_transfer_returns_503_before_writes_when_unconfigured(
    mock_pb: AsyncMock, vietqr_cfg: VietQrSettings
) -> None:
    app = create_test_app(mock_pb, vietqr=vietqr_cfg)
    response = await place_order(app, one_item_order("bank"))
    assert response.status_code == 503
    assert response.json()["detail"] == "Bank transfer payments are not available"
    mock_pb.create_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_payment_write_failure_after_create_qr_cancels_orphan_order(
    mock_pb: AsyncMock,
) -> None:
    from fastapi import HTTPException

    async def create_side_effect(collection: str, data: dict, **kwargs: object) -> dict:
        if collection == "payments":
            raise HTTPException(status_code=502, detail="PB payment write failed")
        return {"id": "rec_order_orphan", "created_at": "2026-11-16T12:00:00Z"}

    mock_pb.create_record.side_effect = create_side_effect
    vietqr = vietqr_mock()
    app = create_test_app(mock_pb, mock_vietqr=vietqr)

    response = await place_order(app, one_item_order("vietqr"))

    assert response.status_code == 502
    vietqr.create_qr.assert_awaited_once()
    mock_pb.update_record.assert_awaited_once_with(
        "orders", "rec_order_orphan", {"status": "cancelled"}
    )


@pytest.mark.asyncio
async def test_response_includes_shipping_fee_created_at_and_canonical_bank_code(
    mock_pb: AsyncMock,
) -> None:
    app = create_test_app(
        mock_pb,
        ecommerce=EcommerceSettings(
            prices={"p-ly-gom": 320_000},
            free_shipping_threshold=500_000,
            shipping_fee=30_000,
        ),
    )
    payload = {
        "customer_name": "Contract Buyer",
        "payment_method": "vietqr",
        "total": 350_000,
        "items": [{"property_id": "p-ly-gom", "quantity": 1, "unit_price": 320_000}],
    }
    response = await place_order(app, payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["shipping_fee"] == 30_000
    assert body["created_at"] == "2026-11-16T12:00:00Z"
    assert body["bank_code"] == "MB"


@pytest.mark.asyncio
async def test_idempotency_key_replays_vietqr_order_and_rejects_conflict() -> None:
    from tests.fake_pocketbase import FakePocketBase

    pb = FakePocketBase(
        sites=[
            {"id": "s1", "site_id": SITE_ID, "config": {}},
            {"id": "s2", "site_id": "site_other_999", "config": {}},
        ],
        properties=[],
        orders=[],
        order_items=[],
        payments=[],
    )
    vietqr = vietqr_mock()
    app = create_test_app(pb, mock_vietqr=vietqr)  # type: ignore[arg-type]
    payload = one_item_order("vietqr")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post(
            f"/public/sites/{SITE_ID}/orders",
            json=payload,
            headers={"Idempotency-Key": "checkout-key-1"},
        )
        replay = await client.post(
            f"/public/sites/{SITE_ID}/orders",
            json=payload,
            headers={"Idempotency-Key": "checkout-key-1"},
        )
        conflict = await client.post(
            f"/public/sites/{SITE_ID}/orders",
            json={**payload, "customer_name": "Different Customer"},
            headers={"Idempotency-Key": "checkout-key-1"},
        )
        other_site = await client.post(
            "/public/sites/site_other_999/orders",
            json=payload,
            headers={"Idempotency-Key": "checkout-key-1"},
        )

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert vietqr.create_qr.await_count == 2  # once for SITE_ID, once for other_site
    assert conflict.status_code == 409
    assert other_site.status_code == 201
    assert other_site.json()["order_id"] != first.json()["order_id"]


@pytest.mark.asyncio
async def test_rate_limit_honors_forwarded_ip_only_from_trusted_proxy_or_secret(
    mock_pb: AsyncMock,
) -> None:
    # 1. Untrusted caller spoofing X-Forwarded-For is still rate-limited on peer IP.
    untrusted_app = create_test_app(mock_pb)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=untrusted_app), base_url="http://test"
    ) as client:
        codes = [
            (
                await client.post(
                    f"/public/sites/{SITE_ID}/orders",
                    json=one_item_order("cod"),
                    headers={"X-Forwarded-For": f"198.51.100.{i}"},
                )
            ).status_code
            for i in range(6)
        ]
    assert codes[:5] == [201] * 5
    assert codes[5] == 429

    # 2. Trusted proxy (127.0.0.1) isolates rate-limit buckets per shopper IP.
    trusted_app = create_test_app(mock_pb, trusted_proxies="127.0.0.1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=trusted_app), base_url="http://test"
    ) as client:
        shopper_a = [
            (
                await client.post(
                    f"/public/sites/{SITE_ID}/orders",
                    json=one_item_order("cod"),
                    headers={"X-Forwarded-For": "203.0.113.10"},
                )
            ).status_code
            for _ in range(6)
        ]
        shopper_b = await client.post(
            f"/public/sites/{SITE_ID}/orders",
            json=one_item_order("cod"),
            headers={"CF-Connecting-IP": "203.0.113.20"},
        )
    assert shopper_a[:5] == [201] * 5
    assert shopper_a[5] == 429
    assert shopper_b.status_code == 201

    # 3. Verified server-action proxy secret also isolates buckets per shopper IP.
    secret_app = create_test_app(mock_pb, forwarded_ip_secret="nexa-action-secret-99")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=secret_app), base_url="http://test"
    ) as client:
        shopper_c = [
            (
                await client.post(
                    f"/public/sites/{SITE_ID}/orders",
                    json=one_item_order("cod"),
                    headers={
                        "X-Nexa-Proxy-Secret": "nexa-action-secret-99",
                        "X-Forwarded-For": "198.51.100.50",
                    },
                )
            ).status_code
            for _ in range(6)
        ]
        shopper_d = await client.post(
            f"/public/sites/{SITE_ID}/orders",
            json=one_item_order("cod"),
            headers={
                "X-Nexa-Proxy-Secret": "nexa-action-secret-99",
                "X-Forwarded-For": "198.51.100.51",
            },
        )
    assert shopper_c[:5] == [201] * 5
    assert shopper_c[5] == 429
    assert shopper_d.status_code == 201
