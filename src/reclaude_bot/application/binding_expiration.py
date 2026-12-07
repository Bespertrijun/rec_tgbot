from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reclaude_bot.application.audit import audit, utcnow
from reclaude_bot.application.device_revocation import DeviceRevocationService
from reclaude_bot.domain.enums import BindingStatus
from reclaude_bot.domain.errors import EligibilityError
from reclaude_bot.domain.quota import ensure_utc
from reclaude_bot.infrastructure.db.models import DeviceAssociation, User

log = structlog.get_logger(__name__)

UserNotifyCallback = Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True)
class ExpiredBinding:
    user_id: int
    telegram_user_id: int
    expires_at: datetime


class BindingExpirationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        revocation: DeviceRevocationService,
        *,
        clock: Callable[[], datetime] = utcnow,
        user_notify_callback: UserNotifyCallback | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.revocation = revocation
        self.clock = clock
        self.user_notify_callback = user_notify_callback

    async def run_once(self, *, now: datetime | None = None, limit: int = 100) -> int:
        moment = ensure_utc(now or self.clock())
        candidates = await self.scan(moment, limit=limit)
        processed = 0
        for candidate in candidates:
            try:
                if await self.process(candidate, now=moment):
                    processed += 1
                    await self._notify(candidate.telegram_user_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "binding_expiration_user_failed",
                    user_id=candidate.user_id,
                    error_type=type(exc).__name__,
                )
        return processed

    async def scan(self, now: datetime, *, limit: int = 100) -> list[ExpiredBinding]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0 or limit > 500:
            raise EligibilityError("limit 必须在 1 到 500 之间")
        moment = ensure_utc(now)
        async with self.session_factory() as session:
            users = list(
                (
                    await session.scalars(
                        select(User)
                        .where(User.binding_status == BindingStatus.BOUND.value, User.expires_at <= moment)
                        .order_by(User.expires_at, User.id)
                        .limit(limit)
                    )
                ).all()
            )
            return [ExpiredBinding(user.id, user.telegram_user_id, ensure_utc(user.expires_at)) for user in users]

    async def process(self, candidate: ExpiredBinding, *, now: datetime) -> bool:
        moment = ensure_utc(now)
        if not await self._is_current(candidate, moment):
            return False
        result = await self.revocation.deauth_expired(candidate.user_id)
        if result is not None and result.status == "UNKNOWN":
            result = await self.revocation.reconcile_revoke(result.action_id)
        if result is not None and result.status != "SUCCEEDED":
            return False
        return await self._complete(candidate, moment)

    async def _is_current(self, candidate: ExpiredBinding, now: datetime) -> bool:
        async with self.session_factory() as session:
            user = await session.get(User, candidate.user_id)
            return (
                user is not None
                and user.binding_status == BindingStatus.BOUND.value
                and ensure_utc(user.expires_at) == candidate.expires_at
                and candidate.expires_at <= now
            )

    async def _complete(self, candidate: ExpiredBinding, now: datetime) -> bool:
        async with self.session_factory() as session:
            async with session.begin():
                user = await session.scalar(select(User).where(User.id == candidate.user_id).with_for_update())
                if (
                    user is None
                    or user.binding_status != BindingStatus.BOUND.value
                    or ensure_utc(user.expires_at) != candidate.expires_at
                    or candidate.expires_at > now
                ):
                    return False
                association_id = await session.scalar(
                    select(DeviceAssociation.id)
                    .where(DeviceAssociation.user_id == user.id, DeviceAssociation.ended_at.is_(None))
                    .limit(1)
                )
                if association_id is not None:
                    return False
                user.binding_status = BindingStatus.UNBOUND.value
                user.updated_at = now
                await audit(
                    session,
                    actor_telegram_id=None,
                    actor_type="SYSTEM",
                    action="EXPIRE",
                    target_type="USER",
                    target_id=str(user.id),
                    parameters_summary={"expires_at": candidate.expires_at.isoformat()},
                )
                return True

    async def _notify(self, telegram_user_id: int) -> None:
        if self.user_notify_callback is None:
            return
        try:
            await self.user_notify_callback(
                telegram_user_id,
                "你的绑定已到期，关联设备已撤销并自动解绑。请联系管理员续期后再使用。",
            )
        except Exception as exc:
            log.warning("binding_expiration_notice_failed", telegram_user_id=telegram_user_id, error_type=type(exc).__name__)
