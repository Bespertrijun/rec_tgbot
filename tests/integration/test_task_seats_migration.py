import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from tests.integration.test_device_migration import config_for, inspect_database
from tests.integration.test_device_migration import migration_url as shared_migration_url

migration_url = shared_migration_url
SCOPE = "SELECT task_id, org_id, scope_mode FROM device_task_scopes WHERE task_id = 1"


async def execute(url, *statements, fetch=None):
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            for statement in statements:
                await connection.execute(text(statement))
            if fetch is not None:
                return [tuple(row) for row in (await connection.execute(text(fetch))).all()]
            return None
    finally:
        await engine.dispose()


def test_upgrade_defaults_existing_scopes_and_downgrade_refuses_seat_configuration(migration_url):
    config = config_for(migration_url)
    command.upgrade(config, "0019_fable_billing")
    asyncio.run(inspect_database(migration_url, seed=True, populate="scope"))
    before = asyncio.run(execute(migration_url, fetch=SCOPE))
    command.upgrade(config, "0020_task_seats")
    assert asyncio.run(execute(
        migration_url,
        fetch="SELECT total_seats, pending_total_seats, seat_change_mode FROM device_task_scopes WHERE task_id = 1",
    )) == [(4, None, "IMMEDIATE")]

    for statement in (
        "UPDATE device_task_scopes SET total_seats = 0",
        "UPDATE device_task_scopes SET pending_total_seats = 101",
        "UPDATE device_task_scopes SET seat_change_mode = 'LATER'",
        "INSERT INTO device_task_seats (task_id, user_id, seats, updated_at) VALUES (1, 501, 0, '2026-09-28 00:00:00+00:00')",
    ):
        with pytest.raises(IntegrityError):
            asyncio.run(execute(migration_url, statement))

    asyncio.run(execute(
        migration_url,
        "INSERT INTO device_task_seats (task_id, user_id, seats, updated_at) VALUES (1, 501, 2, '2026-09-28 00:00:00+00:00')",
    ))
    with pytest.raises(RuntimeError, match="per-user seat counts"):
        command.downgrade(config, "0019_fable_billing")
    asyncio.run(execute(migration_url, "DELETE FROM device_task_seats", "UPDATE device_task_scopes SET pending_total_seats = 3"))
    with pytest.raises(RuntimeError, match="non-default seat configuration"):
        command.downgrade(config, "0019_fable_billing")

    asyncio.run(execute(migration_url, "UPDATE device_task_scopes SET pending_total_seats = NULL"))
    command.downgrade(config, "0019_fable_billing")
    assert asyncio.run(execute(migration_url, fetch=SCOPE)) == before
