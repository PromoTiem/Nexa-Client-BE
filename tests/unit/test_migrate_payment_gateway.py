"""Unit tests for scripts/migrate_payment_gateway.py index matching and idempotency."""

from scripts.migrate_payment_gateway import (
    NEW_FIELDS,
    NEW_INDEXES,
    ORDERS_NEW_FIELDS,
    ORDERS_NEW_INDEXES,
    extract_index_name,
    plan_migration,
    plan_orders_migration,
)


def test_extract_index_name_handles_bare_and_quoted_sqlite_ddl() -> None:
    assert (
        extract_index_name(
            "CREATE INDEX idx_payments_request_id ON payments (request_id)"
        )
        == "idx_payments_request_id"
    )
    assert (
        extract_index_name(
            "CREATE INDEX `idx_payments_request_id` ON `payments` (`request_id`)"
        )
        == "idx_payments_request_id"
    )
    assert (
        extract_index_name(
            'CREATE UNIQUE INDEX IF NOT EXISTS "idx_orders_site_idempotency_key" ON "orders" ("site_id", "idempotency_key")'
        )
        == "idx_orders_site_idempotency_key"
    )
    assert extract_index_name("not valid sql") is None


def test_plan_migration_is_idempotent_with_backtick_quoted_pocketbase_indexes() -> None:
    initial = {"id": "col_pay", "fields": [], "indexes": []}
    updated, added_fields, added_indexes = plan_migration(initial)
    assert len(added_fields) == len(NEW_FIELDS)
    assert added_indexes == NEW_INDEXES

    # PocketBase returns backtick-quoted DDL after applying the migration.
    pocketbase_normalized = {
        "id": "col_pay",
        "fields": updated["fields"],
        "indexes": [
            "CREATE INDEX `idx_payments_request_id` ON `payments` (`request_id`)",
            "CREATE INDEX `idx_payments_trans_id` ON `payments` (`trans_id`)",
        ],
    }
    _, rerun_fields, rerun_indexes = plan_migration(pocketbase_normalized)
    assert rerun_fields == []
    assert rerun_indexes == []


def test_plan_orders_migration_adds_idempotency_key_and_index_idempotently() -> None:
    initial = {"id": "col_orders", "fields": [], "indexes": []}
    updated, added_fields, added_indexes = plan_orders_migration(initial)
    assert added_fields == ORDERS_NEW_FIELDS
    assert added_indexes == ORDERS_NEW_INDEXES
    assert any("idx_orders_site_idempotency_key" in idx for idx in updated["indexes"])

    pocketbase_normalized = {
        "id": "col_orders",
        "fields": updated["fields"],
        "indexes": [
            "CREATE INDEX `idx_orders_site_idempotency_key` ON `orders` (`site_id`, `idempotency_key`)"
        ],
    }
    _, rerun_fields, rerun_indexes = plan_orders_migration(pocketbase_normalized)
    assert rerun_fields == []
    assert rerun_indexes == []
