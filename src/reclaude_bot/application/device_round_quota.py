from __future__ import annotations

from datetime import datetime
from decimal import ROUND_DOWN, Decimal

from reclaude_bot.application.device_seats import rescale_seat_limit
from reclaude_bot.infrastructure.db.models import DeviceQuotaCycle, DeviceTaskScope, QuotaTask


def apply_round_quota(
    task: QuotaTask,
    scope: DeviceTaskScope,
    previous: DeviceQuotaCycle | None,
    cycle: DeviceQuotaCycle,
    now: datetime,
) -> None:
    """Apply once, inside the caller's locked round-creation transaction.

    ``task.limit_usd`` is the per-seat amount: the previous round's estimate
    minus a $100 buffer, split over the carpool's total seats. A total scheduled
    for the next round takes effect here, before the split.
    """
    old_seats = scope.total_seats
    if scope.pending_total_seats is not None:
        scope.total_seats = scope.pending_total_seats
        scope.pending_total_seats = None
        scope.updated_at = now
    seats = scope.total_seats

    estimate = previous.estimated_total_usd if previous is not None else None
    cycle.quota_source_cycle_id = previous.id if previous is not None else None
    cycle.quota_reason = "NO_VALID_ESTIMATE"
    if estimate is not None and estimate.is_finite() and Decimal("0") < estimate < Decimal("100000000"):
        amount = (max(Decimal("0"), estimate - Decimal("100")) / Decimal(seats)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        task.limit_usd = amount
        task.updated_at = now
        task.updated_by = None
        cycle.quota_source_estimate_usd = estimate
        cycle.quota_reason = "PREVIOUS_ROUND_ESTIMATE"
    elif seats != old_seats:
        # Without an estimate the carried-over pool is kept and re-split per seat.
        task.limit_usd = rescale_seat_limit(task.limit_usd, old_seats, seats)
        task.updated_at = now
        task.updated_by = None
    cycle.opening_limit_usd = task.limit_usd


def round_quota_summary(cycle: DeviceQuotaCycle) -> dict[str, object]:
    return {
        "opening_limit_usd": str(cycle.opening_limit_usd) if cycle.opening_limit_usd is not None else None,
        "quota_source_cycle_id": cycle.quota_source_cycle_id,
        "quota_source_estimate_usd": str(cycle.quota_source_estimate_usd) if cycle.quota_source_estimate_usd is not None else None,
        "quota_reason": cycle.quota_reason,
    }
