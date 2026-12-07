import asyncio
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from tests.integration.test_device_migration import config_for
from tests.integration.test_device_migration import migration_url as shared_migration_url
from tests.integration.test_fable_billing_migration import ESTIMATE_FIELDS, saved_accounting, upgrade_seeded

migration_url = shared_migration_url
PREVIOUS = "0021_user_binding_expiration"


def upgrade_rate(migration_url, *, fault=None):
    config, _, before = upgrade_seeded(migration_url, fault=fault)
    command.upgrade(config, "head")
    return config, before, asyncio.run(saved_accounting(migration_url))


def test_current_round_is_reweighted_without_changing_raw_fable_endpoints(migration_url):
    config, before, after = upgrade_rate(migration_url)
    segments = after["device_usage_segments"]
    assert (segments[0]["confirmed_used_usd"], segments[0]["baseline_fable_usd"], segments[0]["latest_fable_usd"]) == (
        Decimal("100"), Decimal("80"), Decimal("110"),
    )
    assert (segments[1]["confirmed_used_usd"], segments[1]["baseline_fable_usd"], segments[1]["latest_fable_usd"]) == (
        Decimal("60"), Decimal("0"), Decimal("20"),
    )
    assert all(row["billing_valid"] and row["quality"] == "VERIFIED" for row in segments[:2])
    assert after["device_cycle_ledgers"][0]["confirmed_used_usd"] == Decimal("160")
    assert after["device_cycle_ledgers"][0]["quality"] == "VERIFIED"
    assert after["device_cycle_ledgers"][0]["quota_locked_at"] == before["device_cycle_ledgers"][0]["quota_locked_at"]
    assert after["device_cycle_ledgers"][1] == before["device_cycle_ledgers"][1]
    assert segments[2] == before["device_usage_segments"][2]
    for table in ("quota_tasks", "device_quota_adjustments", "device_usage_snapshots", "device_quota_cycles"):
        assert after[table] == before[table]
    for cycle in after["device_quota_cycles"]:
        assert all(cycle[name] is None for name in ESTIMATE_FIELDS)
    assert after["audit_logs"][-1]["action"] == "DEVICE_FABLE_RATE_MIGRATED"
    assert after["audit_logs"][-1]["parameters_summary"] == {
        "cycle_id": 1,
        "fable_rate": "2.5",
        "old_confirmed_used_usd": "135.0000000000",
        "new_confirmed_used_usd": "160.0000000000",
        "review_segment_ids": [],
    }
    command.upgrade(config, "head")
    assert asyncio.run(saved_accounting(migration_url)) == after


@pytest.mark.parametrize("fault", ["missing_baseline", "missing_models", "conflicting_fable", "conflicting_raw", "regression", "missing_latest_models"])
def test_unrecoverable_segment_is_preserved_while_valid_segments_are_reweighted(migration_url, fault):
    _, _, after = upgrade_rate(migration_url, fault=fault)
    invalid, valid = after["device_usage_segments"][:2]
    assert invalid["confirmed_used_usd"] == Decimal("55")
    assert invalid["quality"] == "NEEDS_REVIEW" and not invalid["billing_valid"]
    assert valid["confirmed_used_usd"] == Decimal("60") and valid["billing_valid"]
    assert after["device_cycle_ledgers"][0]["confirmed_used_usd"] == Decimal("115")
    assert after["device_cycle_ledgers"][0]["quality"] == "NEEDS_REVIEW"
    assert after["audit_logs"][-1]["parameters_summary"]["review_segment_ids"] == [1]


def test_ledger_high_water_mark_and_review_state_are_preserved(migration_url):
    _, before, after = upgrade_rate(migration_url, fault="ledger_high")
    assert after["device_usage_segments"][:2] == before["device_usage_segments"][:2]
    assert after["device_cycle_ledgers"][0]["confirmed_used_usd"] == Decimal("200")
    assert after["device_cycle_ledgers"][0]["quality"] == "NEEDS_REVIEW"
    assert after["audit_logs"][-1]["parameters_summary"] == {
        "cycle_id": 1,
        "fable_rate": "2.5",
        "old_confirmed_used_usd": "200.0000000000",
        "new_confirmed_used_usd": "200.0000000000",
        "review_segment_ids": [1, 2],
    }


def test_unmeasured_segment_stays_unknown_without_inventing_spend(migration_url):
    _, before, after = upgrade_rate(migration_url, fault="unmeasured")
    assert after["device_usage_segments"][0]["confirmed_used_usd"] == Decimal("100")
    assert after["device_usage_segments"][1] == before["device_usage_segments"][1]
    assert after["device_cycle_ledgers"][0]["confirmed_used_usd"] == Decimal("100")
    assert after["device_cycle_ledgers"][0]["quality"] == "NEEDS_REVIEW"


async def seed_precision_rate(migration_url):
    engine = create_async_engine(migration_url)
    try:
        async with engine.begin() as connection:
            metadata = sa.MetaData()
            await connection.run_sync(lambda conn: metadata.reflect(bind=conn, only=["device_cycle_ledgers", "device_usage_segments"]))
            segments = metadata.tables["device_usage_segments"]
            await connection.execute(segments.update().where(segments.c.id == 1).values(
                baseline_total_usd=Decimal("0"), latest_total_usd=Decimal("0.0000000003"),
                baseline_fable_usd=Decimal("0"), latest_fable_usd=Decimal("0.0000000003"),
                imported_used_usd=Decimal("0"), confirmed_used_usd=Decimal("0.0000000006"),
            ))
            await connection.execute(segments.update().where(segments.c.id == 2).values(
                latest_total_usd=Decimal("0"), latest_fable_usd=Decimal("0"), confirmed_used_usd=Decimal("0"),
            ))
            ledgers = metadata.tables["device_cycle_ledgers"]
            await connection.execute(ledgers.update().where(ledgers.c.id == 1).values(confirmed_used_usd=Decimal("0.0000000006")))
    finally:
        await engine.dispose()


def test_reweighted_amount_is_quantized_to_storage_precision(migration_url):
    config, _, _ = upgrade_seeded(migration_url)
    asyncio.run(seed_precision_rate(migration_url))
    command.upgrade(config, "head")
    after = asyncio.run(saved_accounting(migration_url))
    assert after["device_usage_segments"][0]["confirmed_used_usd"] == Decimal("0.0000000008")
    assert after["device_cycle_ledgers"][0]["confirmed_used_usd"] == Decimal("0.0000000008")
    assert after["device_cycle_ledgers"][0]["quality"] == "VERIFIED"


async def seed_current_estimates(migration_url):
    engine = create_async_engine(migration_url)
    try:
        async with engine.begin() as connection:
            metadata = sa.MetaData()
            await connection.run_sync(lambda conn: metadata.reflect(bind=conn, only=["device_quota_cycles"]))
            cycles = metadata.tables["device_quota_cycles"]
            await connection.execute(cycles.update().values(
                estimated_total_usd=Decimal("2400"), estimate_used_usd=Decimal("135"), estimate_percent=Decimal("5"),
            ))
    finally:
        await engine.dispose()


def test_estimates_created_after_the_fable_migration_are_invalidated(migration_url):
    config, _, _ = upgrade_seeded(migration_url)
    asyncio.run(seed_current_estimates(migration_url))
    assert all(cycle["estimated_total_usd"] == Decimal("2400") for cycle in asyncio.run(saved_accounting(migration_url))["device_quota_cycles"])
    command.upgrade(config, "head")
    cycles = asyncio.run(saved_accounting(migration_url))["device_quota_cycles"]
    for cycle in cycles:
        assert all(cycle[name] is None for name in ESTIMATE_FIELDS)
        assert cycle["estimate_blocked"] and cycle["opening_limit_usd"] == Decimal("700")


def test_empty_migration_can_be_downgraded(migration_url):
    config = config_for(migration_url)
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    assert all(row["action"] != "DEVICE_FABLE_RATE_MIGRATED" for row in asyncio.run(saved_accounting(migration_url))["audit_logs"])


def test_downgrade_refuses_to_mix_corrected_balances_with_the_old_rate(migration_url):
    config, _, after = upgrade_rate(migration_url)
    with pytest.raises(RuntimeError, match="subscription billing is migrated"):
        command.downgrade(config, PREVIOUS)
    assert asyncio.run(saved_accounting(migration_url)) == after
