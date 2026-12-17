"""PocketBase schema migration script for external payment gateway tracking.

Adds external payment gateway tracking fields to the `payments` collection:
- gateway (text, required=False)
- partner_code (text, required=False)
- request_id (text, required=False, indexed)
- trans_id (text, required=False, indexed)
- pay_type (text, required=False)
- raw_payload (json, required=False)

And adds idempotency tracking to the `orders` collection:
- idempotency_key (text, required=False, indexed with site_id)

Additive and idempotent. Supports --dry-run.
"""

import argparse
import asyncio
import copy
import re
import sys
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import get_settings

COLLECTION_NAME = "payments"
ORDERS_COLLECTION_NAME = "orders"

NEW_FIELDS: list[dict[str, Any]] = [
    {"name": "gateway", "type": "text", "required": False},
    {"name": "partner_code", "type": "text", "required": False},
    {"name": "request_id", "type": "text", "required": False},
    {"name": "trans_id", "type": "text", "required": False},
    {"name": "pay_type", "type": "text", "required": False},
    {"name": "raw_payload", "type": "json", "required": False},
]

NEW_INDEXES: list[str] = [
    "CREATE INDEX idx_payments_request_id ON payments (request_id)",
    "CREATE INDEX idx_payments_trans_id ON payments (trans_id)",
]

ORDERS_NEW_FIELDS: list[dict[str, Any]] = [
    {"name": "idempotency_key", "type": "text", "required": False},
]

ORDERS_NEW_INDEXES: list[str] = [
    "CREATE INDEX idx_orders_site_idempotency_key ON orders (site_id, idempotency_key)",
]

_INDEX_NAME_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"[`\"\[]?([A-Za-z0-9_]+)[`\"\]]?",
    re.IGNORECASE,
)


def extract_index_name(ddl: str) -> str | None:
    """Parse the SQLite index name from CREATE [UNIQUE] INDEX DDL (quoted or bare)."""
    if not isinstance(ddl, str):
        return None
    match = _INDEX_NAME_RE.match(ddl)
    return match.group(1).lower() if match else None


def plan_collection_migration(
    collection_data: dict[str, Any],
    new_fields: list[dict[str, Any]],
    new_indexes: list[str],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Compute the planned updated collection payload and diffs.

    Handles both PocketBase v0.23+ ("fields") and v0.22 ("schema") structures,
    and matches existing SQLite indexes by parsed index name so backtick-quoted
    PocketBase DDL is treated as already present on re-runs.
    """
    updated = copy.deepcopy(collection_data)

    field_container_key = "fields" if "fields" in updated else "schema"
    current_fields = updated.get(field_container_key, [])
    existing_field_names = {
        f["name"] for f in current_fields if isinstance(f, dict) and "name" in f
    }

    fields_to_add: list[dict[str, Any]] = []
    for field in new_fields:
        if field["name"] not in existing_field_names:
            fields_to_add.append(field)
            current_fields.append(dict(field))

    updated[field_container_key] = current_fields

    current_indexes = updated.get("indexes", [])
    if not isinstance(current_indexes, list):
        current_indexes = []

    existing_index_names = {
        name for ddl in current_indexes if (name := extract_index_name(ddl)) is not None
    }

    indexes_to_add: list[str] = []
    for idx in new_indexes:
        idx_name = extract_index_name(idx)
        already_present = (
            idx_name in existing_index_names
            if idx_name is not None
            else idx in current_indexes
        )
        if not already_present:
            indexes_to_add.append(idx)
            current_indexes.append(idx)
            if idx_name is not None:
                existing_index_names.add(idx_name)

    updated["indexes"] = current_indexes

    return updated, fields_to_add, indexes_to_add


def plan_migration(
    collection_data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Compute planned migration for the `payments` collection."""
    return plan_collection_migration(collection_data, NEW_FIELDS, NEW_INDEXES)


def plan_orders_migration(
    collection_data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Compute planned migration for the `orders` collection."""
    return plan_collection_migration(
        collection_data, ORDERS_NEW_FIELDS, ORDERS_NEW_INDEXES
    )


async def _migrate_single_collection(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    headers: dict[str, str],
    collection_name: str,
    new_fields: list[dict[str, Any]],
    new_indexes: list[str],
    dry_run: bool,
) -> None:
    col_resp = await client.get(
        f"{base_url}/api/collections/{collection_name}",
        headers=headers,
    )
    if col_resp.status_code == 404:
        raise SystemExit(
            f"Error: Collection '{collection_name}' does not exist in PocketBase!"
        )
    col_resp.raise_for_status()

    col_data = col_resp.json()
    col_id = col_data.get("id", collection_name)

    updated_payload, fields_to_add, indexes_to_add = plan_collection_migration(
        col_data, new_fields, new_indexes
    )

    if not fields_to_add and not indexes_to_add:
        print(
            f"\nCollection '{collection_name}' is already up-to-date. No migration needed."
        )
        return

    print(f"\nChanges to apply to '{collection_name}':")
    if fields_to_add:
        print(f"  New Fields ({len(fields_to_add)}):")
        for f in fields_to_add:
            print(f"    + {f['name']} (type={f['type']}, required={f['required']})")
    else:
        print("  Fields: All fields already exist.")

    if indexes_to_add:
        print(f"  New Indexes ({len(indexes_to_add)}):")
        for idx in indexes_to_add:
            print(f"    + {idx}")
    else:
        print("  Indexes: All indexes already exist.")

    if dry_run:
        print(f"\n[Dry Run] No changes written to '{collection_name}'.")
        return

    patch_resp = await client.patch(
        f"{base_url}/api/collections/{col_id}",
        headers=headers,
        json=updated_payload,
    )
    patch_resp.raise_for_status()
    print(
        f"\nSuccessfully migrated '{collection_name}' collection schema in PocketBase!"
    )


async def run_migration(
    pocketbase_url: str | None = None,
    admin_email: str | None = None,
    admin_password: str | None = None,
    dry_run: bool = False,
) -> None:
    settings = get_settings()

    base_url = (pocketbase_url or settings.pocketbase_url or "").rstrip("/")
    email = admin_email or settings.pocketbase_admin_email
    password = admin_password or settings.pocketbase_admin_password

    print("--- Payment Gateway Migration ---")
    print(f"Target URL: {base_url}")
    print(f"Target Collections: {COLLECTION_NAME}, {ORDERS_COLLECTION_NAME}")
    print(f"Dry Run Mode: {dry_run}")

    if dry_run and (not email or not password):
        print(
            "\n[Dry Run Info] Admin credentials not provided; printing planned schema changes based on defaults:"
        )
        for col, fields, indexes in (
            (COLLECTION_NAME, NEW_FIELDS, NEW_INDEXES),
            (ORDERS_COLLECTION_NAME, ORDERS_NEW_FIELDS, ORDERS_NEW_INDEXES),
        ):
            print(f"\nCollection '{col}' planned fields:")
            for f in fields:
                print(f"  - {f['name']} (type: {f['type']}, required: {f['required']})")
            print(f"Collection '{col}' planned indexes:")
            for idx in indexes:
                print(f"  - {idx}")
        print("\nDry run completed successfully (no remote changes made).")
        return

    if not email or not password:
        raise SystemExit(
            "POCKETBASE_ADMIN_EMAIL and POCKETBASE_ADMIN_PASSWORD must be configured in environment, config.yaml, or CLI flags."
        )

    async with httpx.AsyncClient(timeout=30.0) as client:
        # Authenticate as superuser / admin
        auth_url = f"{base_url}/api/collections/_superusers/auth-with-password"
        try:
            auth_resp = await client.post(
                auth_url,
                json={"identity": email, "password": password},
            )
            # PocketBase legacy fallback if _superusers endpoint returns 404
            if auth_resp.status_code == 404:
                auth_resp = await client.post(
                    f"{base_url}/api/admins/auth-with-password",
                    json={"identity": email, "password": password},
                )
            auth_resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise SystemExit(
                f"Failed to authenticate with PocketBase at {base_url}: {exc}"
            ) from exc

        token = auth_resp.json().get("token")
        headers = {"Authorization": token}

        await _migrate_single_collection(
            client,
            base_url=base_url,
            headers=headers,
            collection_name=COLLECTION_NAME,
            new_fields=NEW_FIELDS,
            new_indexes=NEW_INDEXES,
            dry_run=dry_run,
        )
        await _migrate_single_collection(
            client,
            base_url=base_url,
            headers=headers,
            collection_name=ORDERS_COLLECTION_NAME,
            new_fields=ORDERS_NEW_FIELDS,
            new_indexes=ORDERS_NEW_INDEXES,
            dry_run=dry_run,
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate PocketBase payments collection to include external gateway fields."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate migration and print planned schema modifications without modifying live database.",
    )
    parser.add_argument(
        "--pocketbase-url",
        type=str,
        default=None,
        help="PocketBase base URL (overrides POCKETBASE_URL from settings).",
    )
    parser.add_argument(
        "--admin-email",
        type=str,
        default=None,
        help="PocketBase admin email (overrides POCKETBASE_ADMIN_EMAIL from settings).",
    )
    parser.add_argument(
        "--admin-password",
        type=str,
        default=None,
        help="PocketBase admin password (overrides POCKETBASE_ADMIN_PASSWORD from settings).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    asyncio.run(
        run_migration(
            pocketbase_url=args.pocketbase_url,
            admin_email=args.admin_email,
            admin_password=args.admin_password,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
