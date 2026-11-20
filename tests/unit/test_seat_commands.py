from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from reclaude_bot.application.device_seats import DeviceSeatSummary, DeviceTotalSeatsChange, DeviceUserSeatsChange
from reclaude_bot.bot.handlers import build_admin_router
from reclaude_bot.domain.errors import EligibilityError
from tests.unit.test_device_command_wiring import command_callbacks, settings


def call(name, args, *, user_id=1):
    callback = command_callbacks(build_admin_router(settings()))[name]
    message = SimpleNamespace(from_user=SimpleNamespace(id=user_id), chat=SimpleNamespace(type="private"), answer=AsyncMock())
    seats = SimpleNamespace(set_total=AsyncMock(), set_mode=AsyncMock(), set_user_seats=AsyncMock(), summary=AsyncMock())
    return callback, message, SimpleNamespace(args=args), seats


def summary(mode="IMMEDIATE", pending=None):
    return DeviceSeatSummary(task_id=1, name="device", total_seats=4, pending_total_seats=pending,
                             seat_change_mode=mode, allocated_seats=3, user_seats=())


async def test_settaskseats_immediate_reports_the_resplit_per_seat_limit():
    callback, message, command, seats = call("settaskseats", "3")
    seats.set_total.return_value = DeviceTotalSeatsChange(
        name="device", mode="IMMEDIATE", old_total_seats=4, total_seats=3, pending_total_seats=None,
        old_limit_usd=Decimal("575"), limit_usd=Decimal("766.66"), allocated_seats=3,
    )
    await callback(message, command, seats)
    seats.set_total.assert_awaited_once_with(None, 3, 1)
    text = message.answer.await_args.args[0]
    assert "总车位已从 4 改为 3，立即生效" in text and "$575.00 → $766.66" in text and "共占 3 坑" in text


async def test_settaskseats_next_round_reports_the_scheduled_total():
    callback, message, command, seats = call("settaskseats", "device 5")
    seats.set_total.return_value = DeviceTotalSeatsChange(
        name="device", mode="NEXT_ROUND", old_total_seats=4, total_seats=4, pending_total_seats=5,
        old_limit_usd=Decimal("575"), limit_usd=Decimal("575"), allocated_seats=4,
    )
    await callback(message, command, seats)
    seats.set_total.assert_awaited_once_with("device", 5, 1)
    assert "下一轮改为 5（本轮仍为 4，每坑额度 $575.00 不变）" in message.answer.await_args.args[0]


@pytest.mark.parametrize("name,args", [("settaskseats", ""), ("settaskseats", "three"), ("settaskseats", "a b c"),
                                       ("setuserseats", "5"), ("setuserseats", "x 2"), ("setuserseats", "a b c d"),
                                       ("seatmode", "device later"), ("seatmode", "a b c")])
async def test_seat_commands_show_usage_without_calling_the_service(name, args):
    callback, message, command, seats = call(name, args)
    await callback(message, command, seats)
    assert "用法" in message.answer.await_args.args[0]
    for method in (seats.set_total, seats.set_mode, seats.set_user_seats, seats.summary):
        method.assert_not_called()


@pytest.mark.parametrize("name,args", [("settaskseats", "3"), ("seatmode", "next"), ("setuserseats", "5 2")])
async def test_seat_commands_are_admin_only(name, args):
    callback, message, command, seats = call(name, args, user_id=55)
    await callback(message, command, seats)
    message.answer.assert_not_called()
    for method in (seats.set_total, seats.set_mode, seats.set_user_seats, seats.summary):
        method.assert_not_called()


async def test_seatmode_without_mode_shows_current_and_with_mode_switches():
    callback, message, command, seats = call("seatmode", "device")
    seats.summary.return_value = summary()
    await callback(message, command, seats)
    seats.summary.assert_awaited_once_with("device")
    assert "立即生效（now）" in message.answer.await_args.args[0]

    callback, message, command, seats = call("seatmode", "next")
    seats.set_mode.return_value = summary(mode="NEXT_ROUND", pending=3)
    await callback(message, command, seats)
    seats.set_mode.assert_awaited_once_with(None, "NEXT_ROUND", 1)
    text = message.answer.await_args.args[0]
    assert "已设为：下一轮生效（next）" in text and "已排期的总车位 3" in text


async def test_setuserseats_reports_allocation_and_warnings():
    callback, message, command, seats = call("setuserseats", "device 5 2")
    seats.set_user_seats.return_value = DeviceUserSeatsChange(
        name="device", user_id=5, old_seats=1, seats=2, allocated_seats=4, capacity=4, counted=False,
    )
    await callback(message, command, seats)
    seats.set_user_seats.assert_awaited_once_with("device", 5, 2, 1)
    text = message.answer.await_args.args[0]
    assert "本地用户 5 占坑：1 → 2" in text and "已占 4/4 坑" in text
    assert "占坑暂不计入" in text and "提高占坑不会解锁" in text


async def test_seat_command_domain_errors_are_escaped():
    callback, message, command, seats = call("setuserseats", "5 3")
    seats.set_user_seats.side_effect = EligibilityError("有效成员占坑将达到 5，超过总车位 <4>")
    await callback(message, command, seats)
    assert message.answer.await_args.args[0] == "有效成员占坑将达到 5，超过总车位 &lt;4&gt;"
