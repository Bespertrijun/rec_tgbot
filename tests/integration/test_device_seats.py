from decimal import Decimal

import pytest
from sqlalchemy import func, select

from reclaude_bot.application.device_quota import DeviceQuotaService
from reclaude_bot.application.device_seats import NEXT_ROUND, DeviceSeatService
from reclaude_bot.application.device_task_members import DeviceTaskMemberService
from reclaude_bot.application.task import QuotaTaskService
from reclaude_bot.domain.errors import EligibilityError
from reclaude_bot.infrastructure.db.models import AuditLog, DeviceAssociation, DeviceCycleLedger, DeviceTaskScope, DeviceTaskSeat, QuotaTask, User
from tests.fixtures.device_runtime import metered_user, ready_cycle
from tests.integration.test_device_ledger import NOW
from tests.integration.test_device_quota_actions import stack


async def limit_of(factory, user_id=1):
    return (await DeviceQuotaService(factory, 178, clock=lambda: NOW).status(user_id, task_id=1)).effective_limit_usd


async def seat_rows(factory):
    async with factory() as session:
        return list((await session.execute(select(DeviceTaskSeat.user_id, DeviceTaskSeat.seats).order_by(DeviceTaskSeat.user_id))).all())


async def test_user_seats_multiply_the_per_seat_limit_and_keep_adjustments(lifecycle_db):
    factory, _ = lifecycle_db
    cycle_id = await ready_cycle(factory)
    quota = DeviceQuotaService(factory, 178, clock=lambda: NOW)
    await quota.adjust(1, cycle_id, Decimal("50"), "bonus", 999, operation_key="bonus")
    seats = DeviceSeatService(factory, 178)

    assert await limit_of(factory) == Decimal("750")
    change = await seats.set_user_seats(None, 1, 2, 999)
    assert (change.old_seats, change.seats, change.allocated_seats, change.capacity, change.counted) == (1, 2, 3, 4, True)
    status = await quota.status(1, task_id=1)
    assert (status.effective_limit_usd, status.seats) == (Decimal("1450"), 2)
    assert await limit_of(factory, 2) == Decimal("700")
    assert await seat_rows(factory) == [(1, 2)]

    await seats.set_user_seats(None, 1, 1, 999)
    assert await limit_of(factory) == Decimal("750")
    assert await seat_rows(factory) == []
    async with factory() as session:
        actions = (await session.scalars(select(AuditLog.action).where(AuditLog.action == "DEVICE_TASK_USER_SEATS_SET"))).all()
        assert len(actions) == 2


async def test_status_without_cycle_reports_seat_multiplied_limit(lifecycle_db):
    factory, _ = lifecycle_db
    await DeviceSeatService(factory, 178).set_user_seats(None, 1, 3, 999)
    status = await DeviceQuotaService(factory, 178, clock=lambda: NOW).status(1, task_id=1)
    assert (status.cycle_id, status.effective_limit_usd, status.remaining_usd, status.seats) == (None, Decimal("2100"), Decimal("2100"), 3)


async def test_user_seats_cannot_exceed_total_and_rejected_change_is_rolled_back(lifecycle_db):
    factory, _ = lifecycle_db
    seats = DeviceSeatService(factory, 178)
    await seats.set_user_seats(None, 1, 3, 999)
    with pytest.raises(EligibilityError, match="超过总车位 4"):
        await seats.set_user_seats(None, 2, 2, 999)
    assert await seat_rows(factory) == [(1, 3)]
    # Reducing an allocation stays allowed.
    await seats.set_user_seats(None, 1, 2, 999)
    assert (await seats.summary()).allocated_seats == 3


@pytest.mark.parametrize("change", ["unbound", "banned", "excluded"])
async def test_only_bound_active_in_scope_users_count_toward_seats(lifecycle_db, change):
    factory, _ = lifecycle_db
    seats = DeviceSeatService(factory, 178)
    await seats.set_user_seats(None, 2, 3, 999)
    if change == "excluded":
        await DeviceTaskMemberService(factory, 178).delete_members(None, [2], 999)
    else:
        async with factory.begin() as session:
            user = await session.get(User, 2)
            if change == "unbound":
                user.binding_status = "UNBOUND"
            else:
                user.status = "BANNED"
    assert (await seats.summary()).allocated_seats == 1
    change_result = await seats.set_user_seats(None, 2, 4, 999)
    assert change_result.counted is False and change_result.allocated_seats == 1


async def test_immediate_total_change_keeps_the_round_pool_and_resplits_it(lifecycle_db):
    factory, _ = lifecycle_db
    seats = DeviceSeatService(factory, 178)
    await seats.set_user_seats(None, 1, 2, 999)

    result = await seats.set_total(None, 3, 999)

    assert (result.mode, result.old_total_seats, result.total_seats, result.pending_total_seats) == ("IMMEDIATE", 4, 3, None)
    assert (result.old_limit_usd, result.limit_usd, result.allocated_seats) == (Decimal("700"), Decimal("933.33"), 3)
    assert await limit_of(factory) == Decimal("1866.66")
    async with factory() as session:
        assert (await session.get(DeviceTaskScope, 1)).total_seats == 3
        assert (await session.get(QuotaTask, 1)).limit_usd == Decimal("933.33")
    with pytest.raises(EligibilityError, match="共占 3 坑"):
        await seats.set_total(None, 2, 999)
    async with factory() as session:
        assert (await session.get(DeviceTaskScope, 1)).total_seats == 3


async def test_next_round_total_is_scheduled_and_constrains_new_allocations(lifecycle_db):
    factory, _ = lifecycle_db
    seats = DeviceSeatService(factory, 178)
    assert (await seats.set_mode(None, NEXT_ROUND, 999)).seat_change_mode == NEXT_ROUND

    result = await seats.set_total(None, 3, 999)

    assert (result.total_seats, result.pending_total_seats, result.limit_usd) == (4, 3, Decimal("700"))
    assert await limit_of(factory) == Decimal("700")
    await seats.set_user_seats(None, 1, 2, 999)
    with pytest.raises(EligibilityError, match="下一轮待生效"):
        await seats.set_user_seats(None, 1, 3, 999)
    assert (await seats.set_total(None, 4, 999)).pending_total_seats is None


async def test_adding_members_beyond_total_seats_is_rejected(lifecycle_db):
    factory, _ = lifecycle_db
    members = DeviceTaskMemberService(factory, 178)
    seats = DeviceSeatService(factory, 178)
    await members.add_members(None, [1], 999)
    await seats.set_user_seats(None, 1, 4, 999)

    with pytest.raises(EligibilityError, match="超过总车位"):
        await members.add_members(None, [2], 999)
    with pytest.raises(EligibilityError, match="超过总车位"):
        await members.reset_all(None, 999)

    snapshot = await members.snapshot()
    assert (snapshot.scope_mode, snapshot.member_ids) == ("ALLOWLIST", (1,))
    await seats.set_user_seats(None, 1, 3, 999)
    await members.add_members(None, [2], 999)
    assert (await seats.summary()).allocated_seats == 4


async def test_seat_count_validation(lifecycle_db):
    factory, _ = lifecycle_db
    seats = DeviceSeatService(factory, 178)
    for value in (0, 101, True):
        with pytest.raises(EligibilityError):
            await seats.set_user_seats(None, 1, value, 999)
        with pytest.raises(EligibilityError):
            await seats.set_total(None, value, 999)
    with pytest.raises(EligibilityError, match="本地用户不存在"):
        await seats.set_user_seats(None, 99999, 2, 999)
    with pytest.raises(EligibilityError):
        await seats.set_mode(None, "SOMETIMES", 999)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 0


async def test_deleting_an_empty_task_removes_its_seat_rows(lifecycle_db):
    factory, _ = lifecycle_db
    await DeviceSeatService(factory, 178).set_user_seats(None, 1, 2, 999)
    await QuotaTaskService(factory, org_id=178).delete_task("task-1", 999)
    assert await seat_rows(factory) == []


@pytest.mark.parametrize("lifecycle_db", ["postgresql"], indirect=True)
async def test_enforcement_uses_the_seat_multiplied_limit(lifecycle_db):
    factory, _ = lifecycle_db
    cycle_id = await ready_cycle(factory)
    association_id, ledger_id = await metered_user(factory, cycle_id, "1000")
    await DeviceSeatService(factory, 178).set_user_seats(None, 1, 2, 999)
    runtime = stack(factory)

    await runtime.actions.run_once()

    runtime.gateway.revoke_device.assert_not_called()
    async with factory() as session:
        assert (await session.get(DeviceAssociation, association_id)).state == "ACTIVE"
        assert (await session.get(DeviceCycleLedger, ledger_id)).quota_locked_at is None
