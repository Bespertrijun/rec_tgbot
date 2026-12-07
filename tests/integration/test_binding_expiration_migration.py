import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from reclaude_bot.domain.quota import ensure_utc
from tests.integration.test_device_migration import config_for, inspect_database, schema_diff
from tests.integration.test_device_migration import migration_url as shared_migration_url

migration_url = shared_migration_url
EXPECTED = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)


async def fetch_expiry(url):
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            return await connection.scalar(text("SELECT expires_at FROM users WHERE id = 501"))
    finally:
        await engine.dispose()


async def fetch_columns_and_indexes(url):
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            columns = await connection.run_sync(lambda sync: inspect(sync).get_columns("users"))
            indexes = await connection.run_sync(lambda sync: inspect(sync).get_indexes("users"))
            return columns, indexes
    finally:
        await engine.dispose()


async def reject_null_expiry(url):
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE users SET expires_at = NULL WHERE id = 501"))
    finally:
        await engine.dispose()


def test_user_expiration_migration_sets_fixed_beijing_deadline(migration_url):
    config = config_for(migration_url)
    command.upgrade(config, "0020_task_seats")
    asyncio.run(inspect_database(migration_url, seed=True))
    command.upgrade(config, "0021_user_binding_expiration")

    value = asyncio.run(fetch_expiry(migration_url))
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    assert ensure_utc(parsed) == EXPECTED
    columns, indexes = asyncio.run(fetch_columns_and_indexes(migration_url))
    assert next(column for column in columns if column["name"] == "expires_at")["nullable"] is False
    assert any(index["name"] == "ix_users_binding_expiry" for index in indexes)
    assert asyncio.run(schema_diff(migration_url)) == []

    with pytest.raises(IntegrityError):
        asyncio.run(reject_null_expiry(migration_url))

    command.downgrade(config, "0020_task_seats")
    columns, indexes = asyncio.run(fetch_columns_and_indexes(migration_url))
    assert all(column["name"] != "expires_at" for column in columns)
    assert all(index["name"] != "ix_users_binding_expiry" for index in indexes)
