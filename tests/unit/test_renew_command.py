from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from reclaude_bot.bot.handlers import build_admin_router
from reclaude_bot.config import Settings


def handler():
    router = build_admin_router(Settings(DATABASE_URL="postgresql+asyncpg://test:test@localhost/test", TELEGRAM_ADMIN_IDS=[1]))
    return next(item.callback for item in router.message.handlers if item.callback.__name__ == "renew")


def message(admin_id=1):
    return SimpleNamespace(from_user=SimpleNamespace(id=admin_id), answer=AsyncMock())


async def test_renew_uses_telegram_id_and_custom_days():
    event = message()
    binding = SimpleNamespace(
        renew=AsyncMock(return_value=SimpleNamespace(telegram_user_id=1001, expires_at=datetime(2027, 1, 1, tzinfo=UTC)))
    )
    command = SimpleNamespace(args="1001 45")
    await handler()(event, command, binding)
    binding.renew.assert_awaited_once_with(1001, operator_telegram_id=1, days=45)
    text = event.answer.await_args.args[0]
    assert "TG 1001" in text and "2027-01-01 08:00:00" in text


async def test_renew_defaults_to_thirty_days():
    event = message()
    binding = SimpleNamespace(
        renew=AsyncMock(return_value=SimpleNamespace(telegram_user_id=1001, expires_at=datetime(2027, 1, 1, tzinfo=UTC)))
    )
    await handler()(event, SimpleNamespace(args="1001"), binding)
    assert binding.renew.await_args.kwargs["days"] == 30


@pytest.mark.parametrize("args", [None, "", "abc", "1001 0", "1001 -1", "1001 nope", "1001 2 extra"])
async def test_renew_rejects_invalid_arguments(args):
    event = message()
    binding = SimpleNamespace(renew=AsyncMock())
    await handler()(event, SimpleNamespace(args=args), binding)
    binding.renew.assert_not_called()
    assert "/renew TelegramID [天数]" in event.answer.await_args.args[0]
    assert "/member" in event.answer.await_args.args[0]


async def test_renew_ignores_non_admin():
    event = message(admin_id=2)
    binding = SimpleNamespace(renew=AsyncMock())
    await handler()(event, SimpleNamespace(args="1001"), binding)
    binding.renew.assert_not_called()
    event.answer.assert_not_called()
