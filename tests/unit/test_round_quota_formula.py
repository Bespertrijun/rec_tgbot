from datetime import UTC, datetime
from decimal import Decimal

import pytest

from reclaude_bot.application.device_round_quota import apply_round_quota
from reclaude_bot.infrastructure.db.models import DeviceQuotaCycle, DeviceTaskScope, QuotaTask


def scope(total=4, pending=None):
    return DeviceTaskScope(task_id=1, org_id=178, total_seats=total, pending_total_seats=pending, seat_change_mode="IMMEDIATE")


@pytest.mark.parametrize("estimate,expected", [
    ("2400", "575"), ("2700", "650"), ("100", "0"), ("50", "0"), ("101.03", "0.25"),
    (None, "700"), ("0", "700"), ("NaN", "700"), ("Infinity", "700"), ("100000000", "700"),
])
def test_round_allocation_uses_total_estimate_with_safe_fallback(estimate, expected):
    task = QuotaTask(limit_usd=Decimal("700"))
    old = DeviceQuotaCycle(id=1, estimated_total_usd=Decimal(estimate) if estimate is not None else None)
    new = DeviceQuotaCycle()
    apply_round_quota(task, scope(), old, new, datetime.now(UTC))
    assert new.opening_limit_usd == task.limit_usd == Decimal(expected)
    assert new.quota_source_cycle_id == 1
    assert new.quota_reason == ("NO_VALID_ESTIMATE" if expected == "700" else "PREVIOUS_ROUND_ESTIMATE")


def test_initial_cycle_preserves_configured_limit():
    task = QuotaTask(limit_usd=Decimal("800"))
    cycle = DeviceQuotaCycle()
    apply_round_quota(task, scope(), None, cycle, datetime.now(UTC))
    assert cycle.opening_limit_usd == 800
    assert cycle.quota_source_cycle_id is None and cycle.quota_reason == "NO_VALID_ESTIMATE"


@pytest.mark.parametrize("total,expected", [(3, "766.66"), (5, "460"), (1, "2300")])
def test_round_allocation_splits_estimate_over_total_seats(total, expected):
    task = QuotaTask(limit_usd=Decimal("700"))
    new = DeviceQuotaCycle()
    apply_round_quota(task, scope(total), DeviceQuotaCycle(id=1, estimated_total_usd=Decimal("2400")), new, datetime.now(UTC))
    assert new.opening_limit_usd == task.limit_usd == Decimal(expected)


def test_scheduled_total_applies_at_the_round_boundary_before_the_split():
    task = QuotaTask(limit_usd=Decimal("575"))
    seats = scope(4, pending=5)
    now = datetime.now(UTC)
    apply_round_quota(task, seats, DeviceQuotaCycle(id=1, estimated_total_usd=Decimal("2400")), DeviceQuotaCycle(), now)
    assert (seats.total_seats, seats.pending_total_seats, seats.updated_at) == (5, None, now)
    assert task.limit_usd == Decimal("460")


def test_scheduled_total_without_estimate_keeps_the_pool_and_resplits_it():
    task = QuotaTask(limit_usd=Decimal("600"))
    seats = scope(4, pending=3)
    cycle = DeviceQuotaCycle()
    apply_round_quota(task, seats, DeviceQuotaCycle(id=1, estimated_total_usd=None), cycle, datetime.now(UTC))
    assert seats.total_seats == 3 and cycle.quota_reason == "NO_VALID_ESTIMATE"
    assert cycle.opening_limit_usd == task.limit_usd == Decimal("800")
