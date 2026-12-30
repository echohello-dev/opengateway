"""Database migration and schema compatibility CLI.

Usage::

    python -m opengateway.migrate migrate   # apply idempotent schema/migrations
    python -m opengateway.migrate check     # fail if schema is incompatible

The chart runs ``migrate`` in a Helm hook (single-replica / early installs)
or as a manual Job (recommended for multi-replica upgrades), and runs
``check`` in an initContainer on every gateway pod. ``check`` never mutates
the database: it fails the pod before startup if required columns are
missing, so an old binary cannot serve against a newer schema and a new
binary cannot serve against an unmigrated schema.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence

from opengateway.control_plane.store import ensure_control_plane_schema
from opengateway.mojo_bridge.db import PostgresVirtualKeyStore

DATABASE_URL_ENV = "DATABASE_URL"

# Columns this release's queries and migrations depend on. Keep in sync
# with opengateway.mojo_bridge.db._SCHEMA and _SCHEMA_MIGRATIONS.
REQUIRED_VIRTUAL_KEY_COLUMNS = frozenset(
    {
        "key_id",
        "key_hash",
        "name",
        "team_id",
        "org_id",
        "is_admin",
        "models",
        "max_budget",
        "budget_used",
        "max_cost_usd",
        "tpm_limit",
        "rpm_limit",
        "workspace_id",
        "user_id",
        "groups",
        "role",
        "created_at",
        "revoked_at",
    }
)


async def _inspect_columns(database_url: str) -> set[str]:
    """Return the column names present on ``virtual_keys``."""
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        rows = await conn.fetch(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'virtual_keys'
            """
        )
    finally:
        await conn.close()
    return {str(row["column_name"]) for row in rows}


async def _check_schema(database_url: str) -> list[str]:
    present = await _inspect_columns(database_url)
    if not present:
        return ["table virtual_keys is missing"]
    return [
        f"virtual_keys.{column} is missing"
        for column in sorted(REQUIRED_VIRTUAL_KEY_COLUMNS - present)
    ]


def migrate(database_url: str) -> None:
    """Apply the idempotent schema and migrations."""
    store = PostgresVirtualKeyStore(database_url)
    asyncio.run(store.ensure_schema())
    asyncio.run(ensure_control_plane_schema(database_url))


def check(database_url: str) -> list[str]:
    """Return a list of schema compatibility problems (empty means OK)."""
    return asyncio.run(_check_schema(database_url))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m opengateway.migrate",
        description="Apply or verify OpenGateway Postgres schema migrations.",
    )
    parser.add_argument(
        "command",
        choices=("migrate", "check"),
        help="migrate: apply schema/migrations; check: verify compatibility without writes",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    database_url = os.environ.get(DATABASE_URL_ENV, "").strip()
    if not database_url:
        print(f"error: {DATABASE_URL_ENV} is required", file=sys.stderr)
        return 2

    try:
        if args.command == "migrate":
            migrate(database_url)
            print("migrations applied")
            return 0
        problems = check(database_url)
    except Exception as exc:  # pragma: no cover - exercised by integration/DB runs
        print(f"error: schema {args.command} failed: {exc}", file=sys.stderr)
        return 1

    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    print("schema check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
