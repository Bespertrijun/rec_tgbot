"""Carpool seats: the task's total seats and how many seats each local user occupies.

The round allocation divides the account estimate by the total seats, so
``task.limit_usd`` is the per-seat amount. A user's effective limit is that
amount times the seats they occupy (one by default) plus cycle adjustments.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reclaude_bot.application.audit import audit, utcnow
from reclaude_bot.application.device_context import SingleOrgTaskService
from reclaude_bot.application.task import ALL, ALLOWLIST, EXCLUDE
from reclaude_bot.domain.enums import BindingStatus, UserStatus
from reclaude_bot.domain.errors import EligibilityError
from reclaude_bot.domain.quota import as_decimal
from reclaude_bot.infrastructure.db.models import DeviceTaskMember, DeviceTaskScope, DeviceTaskSeat, QuotaTask, User

DEFAULT_TOTAL_SEATS = 4
MAX_SEATS = 100
IMMEDIATE = "IMMEDIATE"
NEXT_ROUND = "NEXT_ROUND"
SEAT_CHANGE_MODES = (IMMEDIATE, NEXT_ROUND)
_CENT = Decimal("0.01")


def rescale_seat_limit(limit: Decimal, old_total: int, new_total: int) -> Decimal:
    """Keep the pool (per-seat limit x seats) and split it over ``new_total`` seats."""
    if old_total == new_total:
        return as_decimal(limit)
    return (as_decimal(limit) * old_total / new_total).quantize(_CENT, rounding=ROUND_DOWN)


def seat_capacity(scope: DeviceTaskScope) -> int:
    """Seats that may be allocated now; a scheduled smaller total already applies."""
    if scope.pending_total_seats is None:
        return scope.total_seats
    return min(scope.total_seats, scope.pending_total_seats)


async def user_seats(session: AsyncSession, task_id: int, user_id: int) -> int:
    value = await session.scalar(
        select(DeviceTaskSeat.seats).where(DeviceTaskSeat.task_id == task_id, DeviceTaskSeat.user_id == user_id)
    )
    return value if value is not None else 1


async def allocated_seats(session: AsyncSession, scope: DeviceTaskScope) -> int:
    """Seats held by bound, active users that the task scope currently covers."""
    query = (
        select(func.coalesce(func.sum(func.coalesce(DeviceTaskSeat.seats, 1)), 0))
        .select_from(User)
        .outerjoin(DeviceTaskSeat, and_(DeviceTaskSeat.task_id == scope.task_id, DeviceTaskSeat.user_id == User.id))
        .where(User.binding_status == BindingStatus.BOUND.value, User.status == UserStatus.ACTIVE.value)
    )
    members = select(DeviceTaskMember.user_id).where(DeviceTaskMember.task_id == scope.task_id)
    if scope.scope_mode == ALLOWLIST:
        query = query.where(User.id.in_(members))
    elif scope.scope_mode == EXCLUDE:
        query = query.where(User.id.not_in(members))
    elif scope.scope_mode != ALL:
        raise EligibilityError("设备任务成员范围配置无效")
    return int(await session.scalar(query) or 0)


def ensure_seat_capacity(before: int, after: int, scope: DeviceTaskScope) -> None:
    """Reject a change that raises the allocated seats beyond the carpool size.

    Changes that do not increase the allocation stay allowed, so an existing
    overflow (for example a new ``/bind`` in ALL scope) can still be reduced.
    """
    capacity = seat_capacity(scope)
    if after > capacity and after > before:
        scheduled = "（含下一轮待生效的总车位）" if capacity < scope.total_seats else ""
        raise EligibilityError(
            f"有效成员占坑将达到 {after}，超过总车位 {capacity}{scheduled}；"
            "请先用 /setuserseats 减少占坑、/deletetaskmember 移除成员，或用 /settaskseats 调大总车位"
        )


@dataclass(frozen=True)
class DeviceSeatSummary:
    task_id: int
    name: str
    total_seats: int
    pending_total_seats: int | None
    seat_change_mode: str
    allocated_seats: int
    user_seats: tuple[tuple[int, int], ...]

    def seats_for(self, user_id: int) -> int:
        return dict(self.user_seats).get(user_id, 1)


@dataclass(frozen=True)
class DeviceTotalSeatsChange:
    name: str
    mode: str
    old_total_seats: int
    total_seats: int
    pending_total_seats: int | None
    old_limit_usd: Decimal
    limit_usd: Decimal
    allocated_seats: int


@dataclass(frozen=True)
class DeviceUserSeatsChange:
    name: str
    user_id: int
    old_seats: int
    seats: int
    allocated_seats: int
    capacity: int
    counted: bool


class DeviceSeatService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], org_id: int) -> None:
        self.session_factory = session_factory
        self.task_service = SingleOrgTaskService(session_factory, org_id)
        self.org_id = self.task_service.org_id

    async def summary(self, name: str | None = None) -> DeviceSeatSummary:
        context = await self.task_service.resolve_task(name)
        async with self.session_factory() as session:
            scope = await self._scope(session, context.task_id, lock=False)
            rows = (
                await session.execute(
                    select(DeviceTaskSeat.user_id, DeviceTaskSeat.seats)
                    .where(DeviceTaskSeat.task_id == context.task_id)
                    .order_by(DeviceTaskSeat.user_id)
                )
            ).all()
            return DeviceSeatSummary(
                task_id=context.task_id,
                name=context.name,
                total_seats=scope.total_seats,
                pending_total_seats=scope.pending_total_seats,
                seat_change_mode=scope.seat_change_mode,
                allocated_seats=await allocated_seats(session, scope),
                user_seats=tuple((user_id, seats) for user_id, seats in rows),
            )

    async def set_total(self, name: str | None, total: int, operator_id: int) -> DeviceTotalSeatsChange:
        """Change the carpool size according to the task's seat change mode.

        IMMEDIATE keeps the current round's pool and re-splits it per seat now;
        NEXT_ROUND schedules the total for the next round boundary.
        """
        value = self._seat_count(total, "总车位")
        context = await self.task_service.resolve_task(name)
        async with self.session_factory() as session:
            async with session.begin():
                # Same lock order as the cycle sync that applies scheduled totals.
                task = await session.get(QuotaTask, context.task_id, with_for_update=True)
                scope = await self._scope(session, context.task_id, lock=True)
                if task is None:
                    raise EligibilityError("限额任务已不存在，请重新查询任务列表")
                allocated = await allocated_seats(session, scope)
                if allocated > value:
                    raise EligibilityError(
                        f"有效成员当前共占 {allocated} 坑，超过新的总车位 {value}；"
                        "请先用 /setuserseats 减少占坑或 /deletetaskmember 移除成员"
                    )
                now = utcnow()
                old_total = scope.total_seats
                old_pending = scope.pending_total_seats
                old_limit = as_decimal(task.limit_usd)
                new_limit = old_limit
                if scope.seat_change_mode == IMMEDIATE:
                    if value != old_total:
                        new_limit = rescale_seat_limit(old_limit, old_total, value)
                        task.limit_usd = new_limit
                        task.updated_at = now
                        task.updated_by = operator_id
                    scope.total_seats = value
                    scope.pending_total_seats = None
                else:
                    scope.pending_total_seats = None if value == old_total else value
                scope.updated_at = now
                await audit(
                    session,
                    actor_telegram_id=operator_id,
                    actor_type="ADMIN",
                    action="DEVICE_TASK_SEATS_SET",
                    target_type="DEVICE_TASK_SCOPE",
                    target_id=str(context.task_id),
                    parameters_summary={
                        "name": context.name,
                        "org_id": self.org_id,
                        "mode": scope.seat_change_mode,
                        "old_total_seats": old_total,
                        "total_seats": scope.total_seats,
                        "old_pending_total_seats": old_pending,
                        "pending_total_seats": scope.pending_total_seats,
                        "old_limit_usd": str(old_limit),
                        "limit_usd": str(new_limit),
                    },
                )
                return DeviceTotalSeatsChange(
                    name=context.name,
                    mode=scope.seat_change_mode,
                    old_total_seats=old_total,
                    total_seats=scope.total_seats,
                    pending_total_seats=scope.pending_total_seats,
                    old_limit_usd=old_limit,
                    limit_usd=new_limit,
                    allocated_seats=allocated,
                )

    async def set_mode(self, name: str | None, mode: str, operator_id: int) -> DeviceSeatSummary:
        if mode not in SEAT_CHANGE_MODES:
            raise EligibilityError("总车位变更方式只能是 IMMEDIATE 或 NEXT_ROUND")
        context = await self.task_service.resolve_task(name)
        async with self.session_factory() as session:
            async with session.begin():
                scope = await self._scope(session, context.task_id, lock=True)
                old_mode = scope.seat_change_mode
                if old_mode != mode:
                    scope.seat_change_mode = mode
                    scope.updated_at = utcnow()
                await audit(
                    session,
                    actor_telegram_id=operator_id,
                    actor_type="ADMIN",
                    action="DEVICE_TASK_SEAT_MODE_SET",
                    target_type="DEVICE_TASK_SCOPE",
                    target_id=str(context.task_id),
                    result="SUCCESS" if old_mode != mode else "NOOP",
                    parameters_summary={"name": context.name, "org_id": self.org_id, "old_mode": old_mode, "mode": mode},
                )
        return await self.summary(context.name)

    async def set_user_seats(self, name: str | None, user_id: int, seats: int, operator_id: int) -> DeviceUserSeatsChange:
        """Set how many seats one user occupies; takes effect on their limit immediately."""
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            raise EligibilityError("本地用户 ID 必须是正整数")
        value = self._seat_count(seats, "占坑数")
        context = await self.task_service.resolve_task(name)
        try:
            async with self.session_factory() as session:
                async with session.begin():
                    scope = await self._scope(session, context.task_id, lock=True)
                    user = await session.get(User, user_id)
                    if user is None:
                        raise EligibilityError(f"本地用户不存在：{user_id}")
                    before = await allocated_seats(session, scope)
                    row = await session.get(DeviceTaskSeat, (context.task_id, user_id), with_for_update=True)
                    old = row.seats if row is not None else 1
                    now = utcnow()
                    # One seat is the default; only multi-seat users keep a row.
                    if value == 1:
                        if row is not None:
                            await session.delete(row)
                    elif row is None:
                        session.add(
                            DeviceTaskSeat(
                                task_id=context.task_id,
                                user_id=user_id,
                                seats=value,
                                updated_by=operator_id,
                                updated_at=now,
                            )
                        )
                    else:
                        row.seats = value
                        row.updated_by = operator_id
                        row.updated_at = now
                    await session.flush()
                    after = await allocated_seats(session, scope)
                    ensure_seat_capacity(before, after, scope)
                    await audit(
                        session,
                        actor_telegram_id=operator_id,
                        actor_type="ADMIN",
                        action="DEVICE_TASK_USER_SEATS_SET",
                        target_type="DEVICE_TASK_SCOPE",
                        target_id=str(context.task_id),
                        result="SUCCESS" if old != value else "NOOP",
                        parameters_summary={
                            "name": context.name,
                            "org_id": self.org_id,
                            "user_id": user_id,
                            "old_seats": old,
                            "seats": value,
                        },
                    )
                    return DeviceUserSeatsChange(
                        name=context.name,
                        user_id=user_id,
                        old_seats=old,
                        seats=value,
                        allocated_seats=after,
                        capacity=seat_capacity(scope),
                        counted=await self._counts_toward_seats(session, scope, user),
                    )
        except IntegrityError:
            raise EligibilityError("占坑设置发生并发冲突，请重新查询后重试") from None

    async def _scope(self, session: AsyncSession, task_id: int, *, lock: bool) -> DeviceTaskScope:
        query = select(DeviceTaskScope).where(DeviceTaskScope.task_id == task_id)
        if lock:
            query = query.with_for_update()
        scope = await session.scalar(query)
        if scope is None or scope.org_id != self.org_id:
            raise EligibilityError("任务未配置到当前 Reclaude 组织")
        return scope

    @staticmethod
    async def _counts_toward_seats(session: AsyncSession, scope: DeviceTaskScope, user: User) -> bool:
        if user.binding_status != BindingStatus.BOUND.value or user.status != UserStatus.ACTIVE.value:
            return False
        if scope.scope_mode == ALL:
            return True
        listed = await session.scalar(
            select(DeviceTaskMember.user_id).where(
                DeviceTaskMember.task_id == scope.task_id,
                DeviceTaskMember.user_id == user.id,
            )
        )
        return listed is not None if scope.scope_mode == ALLOWLIST else listed is None

    @staticmethod
    def _seat_count(value: int, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SEATS:
            raise EligibilityError(f"{label}必须是 1 到 {MAX_SEATS} 之间的整数")
        return value
