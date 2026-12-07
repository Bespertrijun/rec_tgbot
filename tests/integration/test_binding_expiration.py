from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from reclaude_bot.application.binding import DEFAULT_BINDING_DAYS, BindingService
from reclaude_bot.application.binding_expiration import BindingExpirationService
from reclaude_bot.application.device_revocation import DeviceRevocationService
from reclaude_bot.domain.errors import BindingError
from reclaude_bot.domain.quota import ensure_utc
from reclaude_bot.infrastructure.db.models import AuditLog, DeviceAssociation, User
from reclaude_bot.infrastructure.reclaude.models import DeviceRevokeResponse

NOW = datetime(2026, 9, 28, tzinfo=UTC)


def expiration_stack(factory, notify=None):
    gateway = SimpleNamespace(
        account_id=178,
        revoke_device=AsyncMock(return_value=DeviceRevokeResponse(ok=True)),
        list_devices=AsyncMock(return_value=[]),
    )
    revocation = DeviceRevocationService(factory, gateway, 178, clock=lambda: NOW)
    service = BindingExpirationService(
        factory,
        revocation,
        clock=lambda: NOW,
        user_notify_callback=notify,
    )
    return service, revocation, gateway


async def set_expiry(factory, user_id, expires_at, *, binding_status="BOUND"):
    async with factory.begin() as session:
        user = await session.get(User, user_id)
        user.expires_at = expires_at
        user.binding_status = binding_status


async def add_active_device(factory, user_id=1, device_id=44500):
    async with factory.begin() as session:
        association = DeviceAssociation(
            user_id=user_id,
            task_id=1,
            org_id=178,
            device_id=device_id,
            state="ACTIVE",
            started_at=NOW - timedelta(hours=1),
            updated_at=NOW,
        )
        session.add(association)
        await session.flush()
        return association.id


async def test_binding_gets_thirty_days_and_idempotent_bind_does_not_extend(lifecycle_db):
    factory, _ = lifecycle_db
    service = BindingService(factory)
    first = await service.bind(3001, "one@example.invalid")
    assert first.expires_at - first.bound_at == timedelta(days=DEFAULT_BINDING_DAYS)
    second = await service.bind(3001, "one@example.invalid", telegram_username="NewName")
    assert ensure_utc(second.expires_at) == ensure_utc(first.expires_at)
    assert second.telegram_username == "newname"


async def test_expired_user_cannot_rebind_but_admin_renew_restores_access(lifecycle_db):
    factory, _ = lifecycle_db
    service = BindingService(factory)
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))
    with pytest.raises(BindingError, match="管理员.*renew"):
        await service.bind(1001, "1@example.invalid")
    await set_expiry(factory, 1, NOW - timedelta(seconds=1), binding_status="UNBOUND")
    with pytest.raises(BindingError, match="管理员.*renew"):
        await service.bind(1001, "new@example.invalid")

    renewed = await service.renew(1001, operator_telegram_id=999, now=NOW)
    assert renewed.binding_status == "BOUND"
    assert ensure_utc(renewed.expires_at) == NOW + timedelta(days=30)
    assert renewed.bound_at == NOW
    async with factory() as session:
        entry = await session.scalar(select(AuditLog).where(AuditLog.action == "RENEW"))
        assert entry.actor_type == "ADMIN"
        assert entry.actor_telegram_id == 999
        assert entry.parameters_summary["days"] == 30


async def test_renew_extends_unexpired_binding_from_previous_expiry(lifecycle_db):
    factory, _ = lifecycle_db
    original = NOW + timedelta(days=5)
    await set_expiry(factory, 1, original)
    renewed = await BindingService(factory).renew(1001, operator_telegram_id=999, days=7, now=NOW)
    assert ensure_utc(renewed.expires_at) == original + timedelta(days=7)
    with pytest.raises(BindingError, match="正整数"):
        await BindingService(factory).renew(1001, operator_telegram_id=999, days=0, now=NOW)


async def test_expiry_without_device_unbinds_once_with_system_audit_and_notice(lifecycle_db):
    factory, _ = lifecycle_db
    notify = AsyncMock()
    service, _, gateway = expiration_stack(factory, notify)
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))

    assert await service.run_once(now=NOW) == 1
    assert await service.run_once(now=NOW) == 0
    gateway.revoke_device.assert_not_called()
    notify.assert_awaited_once()
    assert notify.await_args.args[0] == 1001
    async with factory() as session:
        user = await session.get(User, 1)
        assert user.binding_status == "UNBOUND"
        entry = await session.scalar(select(AuditLog).where(AuditLog.action == "EXPIRE"))
        assert entry.actor_type == "SYSTEM"
        assert entry.actor_telegram_id is None


async def test_expiry_revokes_active_device_before_unbinding(lifecycle_db):
    factory, _ = lifecycle_db
    association_id = await add_active_device(factory)
    service, _, gateway = expiration_stack(factory)
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))

    assert await service.run_once(now=NOW) == 1
    gateway.revoke_device.assert_awaited_once_with(44500)
    async with factory() as session:
        association = await session.get(DeviceAssociation, association_id)
        assert association.state == "ENDED"
        assert association.end_reason == "EXPIRED"
        assert (await session.get(User, 1)).binding_status == "UNBOUND"
        device_audits = list((await session.scalars(select(AuditLog).where(AuditLog.action.like("DEVICE_REVOKE_%")))).all())
        assert device_audits
        assert all(entry.actor_type == "SYSTEM" and entry.actor_telegram_id is None for entry in device_audits)
        assert all(entry.parameters_summary["end_reason"] == "EXPIRED" for entry in device_audits)


async def test_uncertain_revocation_stays_bound_then_reconciles_without_resending(lifecycle_db):
    factory, _ = lifecycle_db
    association_id = await add_active_device(factory)
    service, _, gateway = expiration_stack(factory)
    gateway.revoke_device.side_effect = RuntimeError("timeout")
    gateway.list_devices.side_effect = RuntimeError("inventory unavailable")
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))

    assert await service.run_once(now=NOW) == 0
    async with factory() as session:
        assert (await session.get(User, 1)).binding_status == "BOUND"
        assert (await session.get(DeviceAssociation, association_id)).ended_at is None

    gateway.list_devices.side_effect = None
    gateway.list_devices.return_value = []
    assert await service.run_once(now=NOW) == 1
    gateway.revoke_device.assert_awaited_once()
    async with factory() as session:
        assert (await session.get(User, 1)).binding_status == "UNBOUND"
        assert (await session.get(DeviceAssociation, association_id)).state == "ENDED"


async def test_renew_during_revocation_prevents_stale_scan_from_unbinding(lifecycle_db, monkeypatch):
    factory, _ = lifecycle_db
    association_id = await add_active_device(factory)
    service, revocation, _ = expiration_stack(factory)
    binding = BindingService(factory)
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))
    candidate = (await service.scan(NOW))[0]
    original_deauth = revocation.deauth_expired

    async def deauth_and_renew(user_id):
        result = await original_deauth(user_id)
        await binding.renew(1001, operator_telegram_id=999, days=10, now=NOW)
        return result

    monkeypatch.setattr(revocation, "deauth_expired", deauth_and_renew)
    assert not await service.process(candidate, now=NOW)
    async with factory() as session:
        user = await session.get(User, 1)
        assert user.binding_status == "BOUND"
        assert ensure_utc(user.expires_at) == NOW + timedelta(days=10)
        assert (await session.get(DeviceAssociation, association_id)).state == "ENDED"
        assert await session.scalar(select(AuditLog).where(AuditLog.action == "EXPIRE")) is None


async def test_future_expiry_is_not_processed(lifecycle_db):
    factory, _ = lifecycle_db
    service, _, gateway = expiration_stack(factory)
    await set_expiry(factory, 1, NOW + timedelta(seconds=1))
    assert await service.run_once(now=NOW) == 0
    gateway.revoke_device.assert_not_called()
    async with factory() as session:
        assert (await session.get(User, 1)).binding_status == "BOUND"


async def test_prepost_interruption_resumes_reserved_expiry_revoke(lifecycle_db):
    factory, _ = lifecycle_db
    await add_active_device(factory)
    service, revocation, gateway = expiration_stack(factory)
    await set_expiry(factory, 1, NOW - timedelta(seconds=1))
    target = await revocation._discover_target(1, None)
    assert target is not None
    reservation = await revocation._reserve(1, target, None, end_reason="EXPIRED")
    assert reservation is not None
    gateway.revoke_device.assert_not_called()

    assert await service.run_once(now=NOW) == 1
    gateway.revoke_device.assert_awaited_once_with(44500)
    async with factory() as session:
        assert (await session.get(User, 1)).binding_status == "UNBOUND"
