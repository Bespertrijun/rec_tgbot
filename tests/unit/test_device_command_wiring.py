import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import Command
from structlog.testing import capture_logs

from reclaude_bot.bot.commands import admin_commands, user_commands
from reclaude_bot.bot.handlers import build_admin_router, build_router
from reclaude_bot.config import Settings
from reclaude_bot.domain.errors import EligibilityError


def settings():
    return Settings(DATABASE_URL="postgresql+asyncpg://test:test@localhost/test", TELEGRAM_ADMIN_IDS=[1])


def command_callbacks(router):
    result = {}
    for handler in router.message.handlers:
        for item in handler.filters:
            if isinstance(item.callback, Command):
                for command in item.callback.commands:
                    if isinstance(command, str):
                        result[command] = handler.callback
    return result


def test_new_device_commands_and_existing_commands_remain_registered():
    user = command_callbacks(build_router(settings()))
    admin = command_callbacks(build_admin_router(settings()))
    expected_user = {"start", "bind", "status", "send", "auth", "deauth"}
    expected_admin = {"sync", "member", "setquota", "ban", "unban", "unbind", "audit", "groups", "account",
                      "newtask", "deltatask", "task", "starttask", "stoptask", "startstats", "stopstats", "addtaskmember",
                      "deletetaskmember", "settaskquota", "taskusers", "update", "recovery_enable", "device", "authuser", "deauthuser", "reset"}
    assert expected_user <= user.keys()
    # The group router owns /groups; the existing shared account callback owns /account.
    assert (expected_admin - {"groups"}) <= admin.keys()
    assert expected_user <= {entry.command for entry in user_commands()}
    assert expected_user | (expected_admin - {"account"}) <= {entry.command for entry in admin_commands()}


def parameters(callback, message, args, command_name=None):
    provided = {"message": message, "command": SimpleNamespace(args=args, command=command_name)}
    deps = {}
    for name in inspect.signature(callback).parameters:
        if name not in provided:
            deps[name] = AsyncMock()
            provided[name] = deps[name]
    return {name: provided[name] for name in inspect.signature(callback).parameters}, deps


@pytest.mark.parametrize("name,args", [("device", ""), ("authuser", "one@example.invalid 44500"), ("deauthuser", "one@example.invalid")])
async def test_non_admin_cannot_invoke_device_admin_services(name, args):
    handler = command_callbacks(build_admin_router(settings()))[name]
    message = SimpleNamespace(from_user=SimpleNamespace(id=55), chat=SimpleNamespace(type="private"),
                              text=f"/{name} {args}", answer=AsyncMock())
    kwargs, deps = parameters(handler, message, args)
    await handler(**kwargs)
    for dep in deps.values():
        assert dep.mock_calls == []
    message.answer.assert_not_called()


async def test_auth_link_is_rejected_in_group_before_any_device_service_call():
    handler = command_callbacks(build_router(settings()))["auth"]
    link = "https://www.recode.cat/cli/auth?state=private-test-state"
    message = SimpleNamespace(from_user=SimpleNamespace(id=55), chat=SimpleNamespace(type="supergroup"),
                              text=f"/auth {link}", answer=AsyncMock())
    kwargs, deps = parameters(handler, message, link)
    await handler(**kwargs)
    for dep in deps.values():
        assert dep.mock_calls == []
    message.answer.assert_awaited_once()
    assert "private-test-state" not in str(message.answer.await_args)


async def test_manual_sync_checks_account_before_sync_and_sampling():
    callback = command_callbacks(build_admin_router(settings()))["sync"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "")
    calls = []
    deps["device_account_reconcile"].reconcile.side_effect = lambda **kwargs: calls.append("account")
    deps["device_cycle"].sync.side_effect = lambda: calls.append("cycle") or SimpleNamespace(
        weekly_percent=None, status="VERIFIED", account_id="8123",
    )
    deps["device_sampling"].tick.side_effect = lambda: calls.append("sampling") or ()
    await callback(**kwargs)
    assert calls == ["account", "cycle", "sampling"]
    assert "同步完成" in message.answer.await_args.args[0]


async def test_manual_sync_failure_never_samples_previous_account():
    callback = command_callbacks(build_admin_router(settings()))["sync"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "")
    deps["device_account_reconcile"].reconcile.side_effect = TimeoutError("unavailable")
    with capture_logs() as logs:
        await callback(**kwargs)
    deps["device_cycle"].sync.assert_not_called()
    deps["device_sampling"].tick.assert_not_called()
    assert "同步失败" in message.answer.await_args.args[0]
    event = next(row for row in logs if row.get("event") == "device_manual_sync_failed")
    assert event["stage"] == "reconcile"
    assert event["error_type"] == "TimeoutError"
    assert event["traceback"]
    assert "unavailable" not in repr(logs)


@pytest.mark.parametrize(
    ("stage", "dependency"),
    [("reconcile", "device_account_reconcile"), ("cycle", "device_cycle"), ("sampling", "device_sampling")],
)
async def test_manual_sync_failure_logs_the_failing_stage(stage, dependency):
    callback = command_callbacks(build_admin_router(settings()))["sync"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "")
    failure = RuntimeError("private sync response")
    method = {"device_account_reconcile": "reconcile", "device_cycle": "sync", "device_sampling": "tick"}[dependency]
    getattr(deps[dependency], method).side_effect = failure

    with capture_logs() as logs:
        await callback(**kwargs)

    event = next(row for row in logs if row.get("event") == "device_manual_sync_failed")
    assert event["stage"] == stage
    assert event["error_type"] == "RuntimeError"
    assert event["traceback"]
    assert "private sync response" not in repr(logs)
    assert message.answer.await_args.args[0] == "同步失败，已记录告警。"


async def test_manual_sync_shows_escaped_eligibility_reason():
    callback = command_callbacks(build_admin_router(settings()))["sync"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "")
    deps["device_cycle"].sync.side_effect = EligibilityError("周期 <无效>")

    with capture_logs() as logs:
        await callback(**kwargs)

    event = next(row for row in logs if row.get("event") == "device_manual_sync_failed")
    assert event["stage"] == "cycle"
    assert event["error_type"] == "EligibilityError"
    assert event["traceback"]
    assert message.answer.await_args.args[0] == "同步失败：周期 &lt;无效&gt;"
    assert "周期 <无效>" not in message.answer.await_args.args[0]
    assert "周期 <无效>" not in repr(logs)


async def test_deletetaskmember_removes_scope_and_reports_each_device_revocation():
    from reclaude_bot.application.device_task_members import DeviceTaskMemberRemoval, DeviceTaskMemberRevocation

    callback = command_callbacks(build_admin_router(settings()))["deletetaskmember"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "task-1 1 2 3 4")
    deps["task"].resolve_members_args.return_value = ("task-1", ["1", "2", "3", "4"])
    deps["device_task_members"].remove_members.return_value = DeviceTaskMemberRemoval(
        user_ids=(1, 2, 3, 4),
        revocations=(
            DeviceTaskMemberRevocation(1, 11, 44500, "SUCCEEDED"),
            DeviceTaskMemberRevocation(2, 12, 44501, "UNKNOWN"),
            DeviceTaskMemberRevocation(3, 13, None, "REJECTED", "只有已确认且有设备 ID 的关联才能撤销"),
            DeviceTaskMemberRevocation(4, 14, 44502, "SKIPPED"),
        ),
    )
    deps["device_task_members"].snapshot.return_value = SimpleNamespace(scope_mode="EXCLUDE")

    await callback(**kwargs)

    deps["device_task_members"].remove_members.assert_awaited_once_with("task-1", [1, 2, 3, 4], 1)
    deps["device_task_members"].delete_members.assert_not_called()
    text = message.answer.await_args.args[0]
    assert text.startswith("已将本地用户从任务 task-1 排除：1, 2, 3, 4")
    assert "本地用户 1 | 设备 44500：撤销已确认" in text
    assert "本地用户 2 | 设备 44501：撤销结果待核对" in text
    assert "本地用户 3 | 关联 13：未撤销（只有已确认且有设备 ID 的关联才能撤销）" in text
    assert "本地用户 4 | 设备 44502：认证会话不可用，未尝试撤销" in text


async def test_deletetaskmember_reports_when_no_device_needed_revoking():
    from reclaude_bot.application.device_task_members import DeviceTaskMemberRemoval

    callback = command_callbacks(build_admin_router(settings()))["deletetaskmember"]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    kwargs, deps = parameters(callback, message, "2")
    deps["task"].resolve_members_args.return_value = ("task-1", ["2"])
    deps["device_task_members"].remove_members.return_value = DeviceTaskMemberRemoval(user_ids=(2,), revocations=())
    deps["device_task_members"].snapshot.return_value = SimpleNamespace(scope_mode="ALLOWLIST")

    await callback(**kwargs)

    text = message.answer.await_args.args[0]
    assert text.startswith("已移除任务 task-1 本地用户：2")
    assert "无需撤销" in text
