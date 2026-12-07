from __future__ import annotations

import html
import traceback
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation

import structlog
from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, MessageEntity
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reclaude_bot.application.admin import AdminService
from reclaude_bot.application.audit import utcnow
from reclaude_bot.application.binding import DEFAULT_BINDING_DAYS, BindingService, masked_email, normalize_email
from reclaude_bot.application.device import DeviceAuthorizationService
from reclaude_bot.application.device_account_reconcile import DeviceAccountReconcileService
from reclaude_bot.application.device_account_usage import DeviceAccountUsage, DeviceAccountUsageService
from reclaude_bot.application.device_admin import DeviceAdminService
from reclaude_bot.application.device_cycle import DeviceCycleService
from reclaude_bot.application.device_quota import DeviceQuotaService
from reclaude_bot.application.device_reset import DeviceTaskResetService
from reclaude_bot.application.device_revocation import DeviceRevocationService
from reclaude_bot.application.device_sampling import DeviceSamplingService
from reclaude_bot.application.device_seats import IMMEDIATE, NEXT_ROUND, DeviceSeatService, DeviceSeatSummary
from reclaude_bot.application.device_task_members import DeviceTaskMemberRevocation, DeviceTaskMemberService
from reclaude_bot.application.onboarding import OnboardingService
from reclaude_bot.application.recovery import RecoveryService
from reclaude_bot.application.task import ALLOWLIST, EXCLUDE, QuotaTaskService
from reclaude_bot.application.updater import UpdateError, UpdateService
from reclaude_bot.bot.middleware import GroupAccessMiddleware
from reclaude_bot.config import Settings
from reclaude_bot.domain.errors import DomainError, EligibilityError
from reclaude_bot.domain.timefmt import format_beijing
from reclaude_bot.infrastructure.db.models import User
from reclaude_bot.infrastructure.reclaude.models import RotationQueue
from reclaude_bot.jobs.scheduler import BackgroundJobs

log = structlog.get_logger(__name__)


def build_router(settings: Settings) -> Router:
    router = Router(name="user")
    router.message.middleware(GroupAccessMiddleware())

    @router.message(Command("start"))
    async def start(
        message: Message,
        command: CommandObject | None = None,
        onboarding: OnboardingService | None = None,
    ) -> None:
        payload = command.args if command is not None else None
        if payload and payload.startswith("verify_"):
            if onboarding is None or message.chat.type != "private" or message.from_user is None:
                await message.answer("验证链接只能在 Bot 私聊中使用。")
                return
            try:
                membership = await onboarding.verify_token(message.from_user.id, payload)
            except DomainError:
                membership = None
            if membership is None:
                await message.answer("验证链接无效或已过期。请重新加入群组获取新的验证消息；若你已完成绑定，重新入群后权限会自动恢复。")
                return
            if await onboarding.is_bound_active(message.from_user.id):
                await onboarding.queue_unmute_for_user(message.from_user.id)
                await message.answer("验证成功，群组权限正在恢复，请稍候。")
            else:
                await message.answer("验证成功，请在此私聊中发送 /bind &lt;邮箱&gt; 完成绑定。")
            return
        await message.answer("请使用 /bind 邮箱 或 /status。")

    @router.message(Command("bind"))
    async def bind(
        message: Message,
        command: CommandObject,
        binding: BindingService,
        onboarding: OnboardingService | None = None,
    ) -> None:
        try:
            if message.from_user is None or not command.args:
                raise ValueError
            user = await binding.bind(
                message.from_user.id,
                command.args.strip(),
                private_chat=message.chat.type == "private",
                telegram_username=message.from_user.username,
            )
            pending = True
            if onboarding is not None:
                try:
                    pending = bool(await onboarding.queue_unmute_for_user(message.from_user.id))
                except Exception:
                    pending = True
            expiry = f"\n到期时间：{format_beijing(user.expires_at)}"
            if pending:
                await message.answer(f"绑定成功：{html.escape(user.email)}\n群组权限正在恢复，完成后即可发言。{expiry}")
            else:
                await message.answer(f"绑定成功：{html.escape(user.email)}{expiry}")
        except DomainError as exc:
            await message.answer(f"绑定失败：{html.escape(str(exc))}")
        except ValueError:
            await message.answer("绑定失败：请确认在私聊中操作、邮箱格式正确且未被占用；账号受限请联系管理员。")

    @router.message(Command("status"))
    async def status(
        message: Message,
        device_quota: DeviceQuotaService,
        device_account_usage: DeviceAccountUsageService | None = None,
    ) -> None:
        try:
            if message.from_user is None:
                return
            await _record_username_safely_from_store(device_quota.session_factory, message.from_user.id, message.from_user.username)
            local_user = await _find_local_user(device_quota.session_factory, telegram_user_id=message.from_user.id)
            if local_user is None:
                await message.answer("你还没有绑定账号，请先私聊 Bot 使用 /bind 邮箱。")
                return
            value = await device_quota.status(local_user[0])
            email = local_user[1]
            expires_at = local_user[2]
            local, _, domain = email.partition("@")
            if value.association_state == "UNKNOWN" and value.pending_action_kind == "AUTH":
                auth_state = "授权结果待核对（请勿重发链接）"
            elif value.association_state == "UNKNOWN" and value.pending_action_kind == "REVOKE":
                auth_state = "撤销结果待核对"
            elif value.association_state == "UNKNOWN":
                auth_state = "设备关联状态待核对"
            elif value.association_state == "PENDING_AUTH":
                auth_state = "授权处理中"
            elif value.association_state == "PENDING_REVOKE":
                auth_state = "撤销处理中"
            elif value.association_state == "ACTIVE":
                auth_state = "已授权"
            else:
                auth_state = "未关联"
            if value.association_state == "ACTIVE" and value.last_sampled_at is None:
                used = "首采待同步"
            else:
                used = f"${value.used_usd:.2f}" if value.used_usd is not None else "待同步"
            device = (
                str(value.device_id)
                if value.device_id is not None
                else "待核对"
                if value.association_state in {"PENDING_AUTH", "UNKNOWN"}
                else "无"
            )
            limit = f"${value.effective_limit_usd:.2f}" if value.effective_limit_usd is not None else "未知"
            if value.seats is not None and value.seats > 1:
                limit += f"（占 {value.seats} 坑）"
            remaining = f"${value.remaining_usd:.2f}" if value.remaining_usd is not None else "未知"
            account_usage: DeviceAccountUsage | None = None
            account_usage_unavailable_reason: str | None = None
            if device_account_usage is None:
                account_usage_unavailable_reason = "账号摘要未配置"
            elif value.task_id is None:
                account_usage_unavailable_reason = "用户当前没有任务"
            else:
                try:
                    account_usage = await device_account_usage.get_account_usage(value.task_id)
                except Exception as exc:
                    log.warning("user_account_usage_failed", error_type=type(exc).__name__)
                    account_usage_unavailable_reason = "上游查询失败"
            lines = [
                f"邮箱：{(local[:1] or '*')}***@{domain}\n"
                f"绑定期限：{_format_datetime(expires_at)}\n"
                f"授权状态：{auth_state}\n"
                f"设备：{device}\n"
                f"任务：{html.escape(value.task_name or '未配置')}\n"
                f"个人本周期已用：{used}\n"
                f"个人当前额度：{limit}\n"
                f"个人剩余额度：{remaining}\n"
                f"数据质量：{html.escape(value.quality)}\n"
                f"额度锁定：{'是' if value.quota_locked else '否'}\n"
                f"最近采样：{_format_datetime(value.last_sampled_at)}\n"
                f"周期刷新：{_format_datetime(value.reset_at)}",
                *_device_account_usage_lines(account_usage, unavailable_reason=account_usage_unavailable_reason),
            ]
            await _answer_lines(message, lines)
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))

    @router.message(Command("auth"))
    async def auth_device(message: Message, command: CommandObject, device_auth: DeviceAuthorizationService, device_quota: DeviceQuotaService) -> None:
        if message.chat.type != "private" or message.from_user is None:
            await message.answer("请在 Bot 私聊中发送 /auth 授权链接。")
            return
        if not command.args or not command.args.strip():
            await message.answer("用法：/auth 授权链接")
            return
        try:
            local_user = await _find_local_user(device_quota.session_factory, telegram_user_id=message.from_user.id)
            if local_user is None:
                raise EligibilityError("你还没有绑定账号，请先私聊 Bot 使用 /bind 邮箱")
            result = await device_auth.auth(local_user[0], command.args.strip())
            if result.status == "SUCCEEDED":
                await message.answer(f"设备授权成功，设备 ID：{result.device_id}。")
            elif result.status == "FAILED":
                await message.answer("设备授权未成功，请重新获取新的授权链接后再试。")
            else:
                await message.answer("授权结果暂未确认，请等待后台核对或联系管理员；不要重发此链接。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("设备授权暂时无法完成，请稍后重试或联系管理员核对。")

    @router.message(Command("deauth"))
    async def deauth_device(message: Message, device_revocation: DeviceRevocationService, device_quota: DeviceQuotaService) -> None:
        if message.chat.type != "private" or message.from_user is None:
            await message.answer("请在 Bot 私聊中使用 /deauth。")
            return
        try:
            local_user = await _find_local_user(device_quota.session_factory, telegram_user_id=message.from_user.id)
            if local_user is None:
                raise EligibilityError("你还没有绑定账号")
            result = await device_revocation.deauth(local_user[0])
            if result is None:
                await message.answer("当前没有未结束的设备关联。")
            elif result.status == "SUCCEEDED":
                await message.answer("设备撤销已确认。")
            else:
                await message.answer("设备撤销结果暂未确认，后台会继续核对；请勿重复提交。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("设备撤销暂时无法完成，请稍后查询 /status 或联系管理员。")

    @router.message(Command("send"))
    async def send(message: Message, device_quota: DeviceQuotaService) -> None:
        if message.from_user is None:
            await message.answer("无法识别发送者：匿名管理员或频道身份不能使用 /send，请换回本人身份后重试。", skip_auto_delete=True)
            return
        if message.chat.type == "private":
            await message.answer("只能在群组中使用：请在群里 @对方 后转账。")
            return
        await _record_username_safely_from_store(device_quota.session_factory, message.from_user.id, message.from_user.username)
        entities = list(message.entities or [])
        mention = next((entity for entity in entities if entity.type in {"mention", "text_mention"}), None)
        if mention is None:
            await message.answer("用法：/send @对方 金额")
            return
        text = message.text or ""
        spans = [entity for entity in entities if entity.type == "bot_command"] + [mention]
        try:
            amount = Decimal(_text_without_entities(text, spans).strip())
        except InvalidOperation:
            await message.answer("用法：/send @对方 金额")
            return
        try:
            sender = await _find_local_user(device_quota.session_factory, telegram_user_id=message.from_user.id)
            if sender is None:
                raise EligibilityError("发送前请先私聊 Bot 使用 /bind 邮箱")
            if mention.type == "text_mention" and mention.user is not None:
                recipient = await _find_local_user(device_quota.session_factory, telegram_user_id=mention.user.id)
            else:
                recipient = await _find_local_user(
                    device_quota.session_factory,
                    username=mention.extract_from(text).lstrip("@"),
                )
            if recipient is None:
                raise EligibilityError("找不到已绑定的收款用户")
            current = await device_quota.status(sender[0])
            if current.cycle_id is None:
                raise EligibilityError("当前设备额度周期尚未核实，暂不能转账")
            result = await device_quota.transfer(
                sender[0],
                recipient[0],
                current.cycle_id,
                amount,
                operation_key=f"telegram:{message.chat.id}:{message.message_id}",
            )
        except DomainError as exc:
            log.info("quota_transfer_rejected", sender_telegram_id=message.from_user.id, error=str(exc))
            await message.answer(html.escape(str(exc)), skip_auto_delete=True)
            return
        except Exception as exc:
            log.error(
                "quota_transfer_failed",
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer("转账失败，请稍后重试。", skip_auto_delete=True)
            return
        await message.answer(
            f"已转账 ${result.amount_usd:.2f} 给 {html.escape(masked_email(recipient[1]))}，"
            f"你本周期剩余额度 ${result.sender_remaining_usd:.2f}。",
            skip_auto_delete=True,
        )

    return router


def build_admin_router(settings: Settings) -> Router:
    router = Router(name="admin")
    router.message.middleware(GroupAccessMiddleware())

    def is_admin(message: Message) -> bool:
        return message.from_user is not None and message.from_user.id in settings.telegram_admin_ids

    @router.message(Command("sync"))
    async def sync(
        message: Message,
        device_account_reconcile: DeviceAccountReconcileService,
        device_cycle: DeviceCycleService,
        device_sampling: DeviceSamplingService,
    ) -> None:
        if not is_admin(message):
            return
        stage = "reconcile"
        try:
            await device_account_reconcile.reconcile(operator_id=message.from_user.id)  # type: ignore[union-attr]
            stage = "cycle"
            cycle = await device_cycle.sync()
            stage = "sampling"
            samples = await device_sampling.tick()
            percent = f"{cycle.weekly_percent:.2f}%" if cycle.weekly_percent is not None else "未知"
            await message.answer(
                f"设备周期同步完成：{cycle.status} | 账号 {html.escape(str(cycle.account_id or '未知'))} | "
                f"周用量 {percent} | 补采任务处理 {len(samples)} 个"
            )
        except EligibilityError as exc:
            log.warning(
                "device_manual_sync_failed",
                stage=stage,
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer(f"同步失败：{html.escape(str(exc))}")
        except Exception as exc:
            log.error(
                "device_manual_sync_failed",
                stage=stage,
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer("同步失败，已记录告警。")

    @router.message(Command("member"))
    async def member_list(message: Message, device_quota: DeviceQuotaService) -> None:
        if not is_admin(message):
            return
        try:
            async with device_quota.session_factory() as session:
                members = list((await session.scalars(select(User).order_by(User.id.asc()))).all())
            if not members:
                await message.answer("暂无本地用户")
                return
            lines = [f"本地用户：{len(members)} 个"]
            lines.extend(
                f"- 本地 ID {user.id} | {html.escape(user.email)} | {html.escape(user.binding_status)} | "
                f"{html.escape(user.status)} | TG {user.telegram_user_id} | 到期 {format_beijing(user.expires_at)}"
                for user in members
            )
            current = ""
            for line in lines:
                candidate = f"{current}\n{line}" if current else line
                if current and len(candidate) > 4000:
                    await message.answer(current)
                    current = line
                else:
                    current = candidate
            if current:
                await message.answer(current)
        except Exception as exc:
            log.error(
                "local_member_listing_failed",
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer("成员列表暂时不可用。")

    @router.message(Command("setquota"))
    async def setquota(message: Message, command: CommandObject, admin: AdminService) -> None:
        if not is_admin(message):
            return
        try:
            if not command.args:
                raise ValueError
            amount = Decimal(command.args.strip())
            value = await admin.set_quota(amount, message.from_user.id)  # type: ignore[union-attr]
            await message.answer(f"全局默认额度已设置为 ${value:.2f}（新建任务的默认值；现有任务请用 /settaskquota）")
        except (DomainError, InvalidOperation, ValueError) as exc:
            await message.answer(html.escape(str(exc)) or "用法：/setquota 金额")

    @router.message(Command("ban", "unban"))
    async def ban(message: Message, command: CommandObject, admin: AdminService) -> None:
        if not is_admin(message):
            return
        if not command.args or not command.args.strip().isdigit():
            await message.answer("用法：/ban 用户内部ID")
            return
        row = await admin.set_banned(int(command.args.strip()), message.from_user.id, (message.text or "").startswith("/ban"))  # type: ignore[union-attr]
        await message.answer(f"用户 {row.id} 状态：{row.status}")

    @router.message(Command("unbind"))
    async def unbind(message: Message, command: CommandObject, binding: BindingService) -> None:
        if not is_admin(message):
            return
        args = (command.args or "").split()
        if len(args) != 1 or not args[0].isdigit():
            await message.answer("用法：/unbind TelegramID；如果仍有关联设备，请先执行 /deauthuser 邮箱")
            return
        try:
            await binding.unbind(int(args[0]), operator_telegram_id=message.from_user.id, force_revoke=False)  # type: ignore[union-attr]
            await message.answer("解绑完成")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))

    @router.message(Command("renew"))
    async def renew(message: Message, command: CommandObject, binding: BindingService) -> None:
        if not is_admin(message):
            return
        args = (command.args or "").split()
        if (
            len(args) not in {1, 2}
            or not args[0].isdigit()
            or (len(args) == 2 and (not args[1].isdigit() or int(args[1]) <= 0))
        ):
            await message.answer("用法：/renew TelegramID [天数]；天数省略时默认 30 天。TG ID 可通过 /member 查看")
            return
        days = int(args[1]) if len(args) == 2 else DEFAULT_BINDING_DAYS
        try:
            user = await binding.renew(
                int(args[0]),
                operator_telegram_id=message.from_user.id,  # type: ignore[union-attr]
                days=days,
            )
            await message.answer(f"续期完成：TG {user.telegram_user_id}\n新到期时间：{format_beijing(user.expires_at)}")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))

    @router.message(Command("device", "devices"))
    async def devices(message: Message, device_admin: DeviceAdminService) -> None:
        if not is_admin(message):
            return
        try:
            entries = await device_admin.list_devices()
            if not entries:
                await message.answer("当前组织暂无设备")
                return
            lines = [f"组织设备：{len(entries)} 个"]
            for item in entries:
                state = "已撤销" if item.revoked_at is not None else "可用"
                if item.owner_user_id is not None:
                    owner = f"本地用户 {item.owner_user_id} | {html.escape(item.owner_email or '')} | {item.association_state}"
                else:
                    owner = "未关联"
                lines.append(f"- {item.device_id} | {html.escape(item.name)} | {state} | {owner}")
            await _answer_lines(message, lines)
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("设备列表暂时不可用。")

    @router.message(Command("authuser"))
    async def auth_user_device(message: Message, command: CommandObject, device_admin: DeviceAdminService) -> None:
        if not is_admin(message):
            return
        raw_values = (command.args or "").split()
        used_usd: Decimal | None = None
        if "--used" in raw_values:
            if raw_values.count("--used") != 1:
                await message.answer("用法：/authuser 邮箱 设备ID [任务名] --used 金额")
                return
            used_index = raw_values.index("--used")
            if used_index != len(raw_values) - 2:
                await message.answer("用法：/authuser 邮箱 设备ID [任务名] --used 金额")
                return
            try:
                used_usd = Decimal(raw_values[-1])
            except InvalidOperation:
                await message.answer("--used 金额格式无效")
                return
            raw_values = raw_values[:used_index]
        values = raw_values
        if len(values) not in {2, 3} or not values[1].isdigit():
            await message.answer("用法：/authuser 邮箱 设备ID [任务名] [--used 金额]")
            return
        try:
            user_id = await _find_existing_user_by_email(device_admin.session_factory, values[0])
            operator_id = message.from_user.id  # type: ignore[union-attr]
            task_name = values[2] if len(values) == 3 else None
            if used_usd is None:
                result = await device_admin.authuser(
                    user_id,
                    int(values[1]),
                    operator_id,
                    task_name=task_name,
                )
            else:
                result = await device_admin.authuser(
                    user_id,
                    int(values[1]),
                    operator_id,
                    task_name=task_name,
                    used_usd=used_usd,
                )
            imported = f" | 当前周期已用导入 ${used_usd}" if used_usd is not None else ""
            await message.answer(
                f"设备关联已建立：{html.escape(masked_email(values[0]))} | 设备 {result.device_id} | "
                f"关联 {result.association_id}{imported}"
            )
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("管理员设备关联失败，请检查设备状态和本地额度。")

    @router.message(Command("deauthuser"))
    async def deauth_user_device(message: Message, command: CommandObject, device_revocation: DeviceRevocationService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        if len(values) != 1:
            await message.answer("用法：/deauthuser 邮箱")
            return
        try:
            user_id = await _find_existing_user_by_email(device_revocation.session_factory, values[0])
            result = await device_revocation.deauth(
                user_id,
                operator_id=message.from_user.id,  # type: ignore[union-attr]
            )
            if result is None:
                await message.answer("该用户当前没有未结束的设备关联。")
            elif result.status == "SUCCEEDED":
                await message.answer(f"设备撤销已确认：关联 {result.association_id}。")
            else:
                await message.answer(f"设备撤销结果待核对：关联 {result.association_id}，后台会继续核对。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("管理员设备撤销暂时无法完成，请检查服务日志。")

    @router.message(Command("audit"))
    async def audit_view(message: Message, admin: AdminService) -> None:
        if not is_admin(message):
            return
        rows = await admin.recent_audit()
        await message.answer("\n".join(f"{_format_datetime(row.created_at)} {row.action} {row.result}" for row in rows) or "暂无审计记录")

    @router.message(Command("newtask"))
    async def new_task(message: Message, command: CommandObject, task: QuotaTaskService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        if not values or len(values) > 2:
            await message.answer("用法：/newtask 名称 [每坑额度]")
            return
        try:
            limit = Decimal(values[1]) if len(values) == 2 else None
        except InvalidOperation:
            await message.answer("用法：/newtask 名称 [每坑额度]")
            return
        try:
            snapshot = await task.create_task(values[0], limit, message.from_user.id)  # type: ignore[union-attr]
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        seats = f" | 总车位 {snapshot.total_seats}" if snapshot.total_seats is not None else ""
        await message.answer(
            f"限额任务 {html.escape(snapshot.name)} 已创建：STOPPED | 范围 ALL | 每坑额度 ${snapshot.limit_usd:.2f}{seats}。\n"
            f"使用 /addtaskmember {html.escape(snapshot.name)} &lt;本地用户ID&gt; 限定成员，/starttask {html.escape(snapshot.name)} 启动。"
        )

    @router.message(Command("deltatask"))
    async def delete_task(message: Message, command: CommandObject, task: QuotaTaskService) -> None:
        if not is_admin(message):
            return
        try:
            name = await task.resolve((command.args or "").strip() or None)
            await task.delete_task(name, message.from_user.id)  # type: ignore[union-attr]
            await message.answer(f"限额任务 {html.escape(name)} 及其成员范围已删除。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))

    @router.message(Command("task", "account"))
    async def task_status(
        message: Message,
        command: CommandObject,
        task: QuotaTaskService,
        jobs: BackgroundJobs,
        device_cycle: DeviceCycleService,
        recovery: RecoveryService,
        device_seats: DeviceSeatService | None = None,
    ) -> None:
        # /account is open to every user in private chat; /task stays admin-only.
        invoked = (getattr(command, "command", "") or "").strip().casefold()
        if message.chat.type != "private" or (invoked != "account" and not is_admin(message)):
            return
        try:
            name_arg = (command.args or "").strip() or None
            if name_arg is None:
                snapshots = await task.list_tasks()
                if not snapshots:
                    lines = ["暂无限额任务，请先使用 /newtask 创建。"]
                else:
                    lines = [f"限额任务：{len(snapshots)} 个"]
                    for item in snapshots:
                        if item.scope_mode == ALLOWLIST:
                            scope = f"范围 ALLOWLIST | 成员 {len(item.member_ids)} 个"
                        elif item.scope_mode == EXCLUDE:
                            scope = f"范围 EXCLUDE | 排除 {len(item.member_ids)} 个"
                        else:
                            scope = "范围 ALL"
                        seats = f" | 总车位 {item.total_seats}" if item.total_seats is not None else ""
                        lines.append(
                            f"- {html.escape(item.name)} | {'RUNNING' if item.enabled else 'STOPPED'} | "
                            f"{scope} | 每坑额度 ${item.limit_usd:.2f}{seats}"
                        )
            else:
                name = await task.resolve(name_arg)
                snapshot = await task.snapshot(name)
                runtime = jobs.status()
                state = await recovery.gate.get_state()
                lines = [f"任务 {html.escape(snapshot.name)}：{'RUNNING' if snapshot.enabled else 'STOPPED'}"]
                lines.append(f"每坑额度：${snapshot.limit_usd:.2f}")
                seat_summary = await device_seats.summary(name) if device_seats is not None else None
                lines.extend(_seat_lines(seat_summary))
                lines.append(f"调度循环：{'运行中' if runtime['loop_running'] else '未运行'}")
                lines.append(f"最近启动：{_format_datetime(runtime['started_at'])}")
                lines.append(f"最近 tick 开始：{_format_datetime(runtime['last_tick_started'])}")
                lines.append(f"最近 tick 完成：{_format_datetime(runtime['last_tick_finished'])}")
                lines.append(f"最近 tick 错误：{html.escape(str(runtime['last_tick_error'] or '无'))}")
                lines.append(f"最近结果数：{runtime['last_result_count'] if runtime['last_result_count'] is not None else 'unknown'}")
                if snapshot.scope_mode == ALLOWLIST:
                    scope = ", ".join(snapshot.member_ids) if snapshot.member_ids else "(empty)"
                    lines.append(f"成员范围：ALLOWLIST {html.escape(scope)}")
                    if snapshot.missing_member_ids:
                        lines.append(f"已消失成员：{html.escape(', '.join(snapshot.missing_member_ids))}")
                elif snapshot.scope_mode == EXCLUDE:
                    excluded = ", ".join(snapshot.member_ids) if snapshot.member_ids else "(empty)"
                    lines.append(f"成员范围：EXCLUDE（排除：{html.escape(excluded)}）")
                    if snapshot.missing_member_ids:
                        lines.append(f"已消失成员：{html.escape(', '.join(snapshot.missing_member_ids))}")
                else:
                    lines.append("成员范围：ALL")
                selected = state.selected_account_id if state is not None else None
                lines.append(f"Reclaude 账号：{html.escape(str(selected)) if selected else '未选择'}")
                lines.append(
                    f"写闸门状态：{'开启' if state is not None and state.write_enabled else '关闭'}"
                    f"（{html.escape(str(state.reason)) if state is not None else 'unknown'}）"
                )
                cycle = await device_cycle.current(name)
                if cycle is None:
                    lines.append("当前设备周期：尚未同步")
                else:
                    weekly = f"{cycle.weekly_percent:.2f}%" if cycle.weekly_percent is not None else "未知"
                    lines.append(f"设备周期：{cycle.status} | 周用量 {weekly} | 刷新 {_format_datetime(cycle.reset_at)}")
                    lines.extend(_round_quota_lines(cycle.opening_limit_usd, cycle.quota_source_estimate_usd, cycle.quota_reason))
                    if cycle.estimated_total_usd is not None:
                        lines.append(f"本轮已保存预估：≈${cycle.estimated_total_usd:.2f}（快照 {_format_datetime(cycle.estimate_snapshot_at)}）")
                    if cycle.estimate_blocked:
                        lines.append("本轮预估更新已暂停：检测到账号用量重置或变化，请在 REC 重置后执行 /reset")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        except Exception:
            await message.answer("任务状态暂时不可用。")
            return

        try:
            lines.extend(await _account_inventory_lines(recovery))
        except DomainError as exc:
            log.warning("reclaude_account_listing_failed", error_type=type(exc).__name__)
            lines.append(f"账号查询失败：{html.escape(str(exc))}")
        except Exception as exc:
            log.warning("reclaude_account_listing_failed", error_type=type(exc).__name__)
            lines.append("账号查询失败，请检查 Reclaude 登录和会话状态。")
        await _answer_lines(message, lines)

    @router.message(Command("reset"))
    async def reset_task(message: Message, command: CommandObject, device_reset: DeviceTaskResetService) -> None:
        if not is_admin(message) or message.chat.type != "private":
            return
        values = (command.args or "").split()
        if len(values) != 1:
            await message.answer("用法：/reset 任务名")
            return
        try:
            result = await device_reset.reset(
                values[0],
                message.from_user.id,  # type: ignore[union-attr]
                operation_key=f"telegram:{message.chat.id}:{message.message_id}",
            )
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        except Exception:
            await message.answer("本地周期重置失败，任务和账本未重置，请稍后重试。")
            return
        await message.answer(
            f"任务 {html.escape(values[0])} 已重置为新本地周期：设备 {result.device_count} 个，"
            f"范围内用户 {result.user_count} 个，REC 周期刷新 {_format_datetime(result.reset_at)}。"
            "旧账本和审计历史已保留。\n"
            + "\n".join(_round_quota_lines(result.opening_limit_usd, result.quota_source_estimate_usd, result.quota_reason))
        )

    @router.message(Command("taskusers"))
    async def task_users(
        message: Message,
        command: CommandObject,
        task: QuotaTaskService,
        device_task_members: DeviceTaskMemberService,
        device_quota: DeviceQuotaService,
        device_account_usage: DeviceAccountUsageService | None = None,
        device_seats: DeviceSeatService | None = None,
    ) -> None:
        if not is_admin(message) or message.chat.type != "private":
            return
        try:
            name = await task.resolve((command.args or "").strip() or None)
            snapshot = await task.snapshot(name)
            seat_summary = await device_seats.summary(name) if device_seats is not None else None
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        except Exception as exc:
            log.error(
                "task_usage_context_failed",
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer("任务成员使用状况暂时不可用。")
            return

        try:
            account_usage = (
                await device_account_usage.get_account_usage(snapshot.id)
                if device_account_usage is not None
                else None
            )
        except Exception as exc:
            log.warning("task_account_usage_failed", error_type=type(exc).__name__)
            account_usage = None

        try:
            members = await device_task_members.snapshot(name)
            async with device_quota.session_factory() as session:
                users = list(
                    (
                        await session.scalars(
                            select(User).where(User.id.in_(members.covered_user_ids)).order_by(User.id.asc())
                        )
                    ).all()
                ) if members.covered_user_ids else []
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        except Exception as exc:
            log.error(
                "task_usage_listing_failed",
                error_type=type(exc).__name__,
                traceback="".join(traceback.format_tb(exc.__traceback__)),
            )
            await message.answer("任务成员使用状况暂时不可用。")
            return
        header = (
            f"任务：{html.escape(snapshot.name)} | {'RUNNING' if snapshot.enabled else 'STOPPED'} | 范围：{snapshot.scope_mode} | "
            f"本地用户：{len(users)} 个 | 每坑额度 ${snapshot.limit_usd:.2f}"
        )
        if not users:
            lines = [header, *_seat_lines(seat_summary), *_device_account_usage_lines(account_usage)]
            if snapshot.scope_mode == ALLOWLIST:
                lines.append(f"任务 {html.escape(snapshot.name)} 白名单为空，请使用 /addtaskmember 添加成员。")
            elif snapshot.scope_mode == EXCLUDE:
                lines.append(f"任务 {html.escape(snapshot.name)} 范围内暂无本地用户。")
            else:
                lines.append("任务范围内暂无本地用户。")
            await _answer_lines(message, lines)
            return
        lines = [header, *_seat_lines(seat_summary), *_device_account_usage_lines(account_usage)]
        for user in users:
            status = await device_quota.status(user.id, task_id=snapshot.id)
            used = f"${status.used_usd:.2f}" if status.used_usd is not None else "待同步"
            limit = f"${status.effective_limit_usd:.2f}" if status.effective_limit_usd is not None else "未知"
            remaining = f"${status.remaining_usd:.2f}" if status.remaining_usd is not None else "未知"
            lines.append(
                f"- 本地 ID {user.id} | {html.escape(user.email)} | {user.binding_status}/{user.status} | "
                f"设备 {status.device_id if status.device_id is not None else '无'} | 占坑 {status.seats or 1} | "
                f"额度 {limit} | 已用 {used} | 剩余 {remaining} | {status.quality}"
            )
        await _answer_lines(message, lines)

    @router.message(Command("starttask"))
    async def start_task(
        message: Message,
        command: CommandObject,
        task: QuotaTaskService,
        device_account_reconcile: DeviceAccountReconcileService,
        jobs: BackgroundJobs,
    ) -> None:
        if not is_admin(message):
            return
        try:
            name = await task.resolve((command.args or "").strip() or None)
        except DomainError as exc:
            await message.answer(f"启动失败：{html.escape(str(exc))}")
            return
        try:
            account = await device_account_reconcile.reconcile(name, operator_id=message.from_user.id)  # type: ignore[union-attr]
            await jobs.start_quota_task(name, message.from_user.id)  # type: ignore[union-attr]
            reply = f"限额任务 {html.escape(name)} 已启动，写操作已开启（账号 {html.escape(account.account_id)}）。"
            if not await task.sync_enabled():
                reply += "\n注意：数据统计当前已停止，配额动作不会自动执行；恢复统计请使用 /startstats。"
            await message.answer(reply)
        except DomainError as exc:
            await message.answer(f"启动失败：{html.escape(str(exc))}")
        except Exception:
            await message.answer(f"启动失败，任务 {html.escape(name)} 仍为 STOPPED，请检查 Reclaude 登录、账号状态和成员同步。")

    @router.message(Command("stoptask"))
    async def stop_task(message: Message, command: CommandObject, task: QuotaTaskService, jobs: BackgroundJobs) -> None:
        if not is_admin(message):
            return
        try:
            name = await task.resolve((command.args or "").strip() or None)
            await jobs.stop_quota_task(name, message.from_user.id)  # type: ignore[union-attr]
            if await task.any_enabled():
                await message.answer(f"限额任务 {html.escape(name)} 已停止；其他任务仍在运行。")
            else:
                await message.answer(f"限额任务 {html.escape(name)} 已停止，写操作已关闭；用量数据仍会继续同步统计。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("停止限额任务失败，请检查服务日志。")

    @router.message(Command("startstats"))
    async def start_stats(message: Message, jobs: BackgroundJobs) -> None:
        if not is_admin(message):
            return
        try:
            await jobs.start_usage_sync(message.from_user.id)  # type: ignore[union-attr]
            await message.answer("数据统计已启动，用量同步循环运行中。")
        except Exception:
            await message.answer("启动数据统计失败，请检查服务日志。")

    @router.message(Command("stopstats"))
    async def stop_stats(message: Message, jobs: BackgroundJobs) -> None:
        if not is_admin(message):
            return
        try:
            await jobs.stop_usage_sync(message.from_user.id)  # type: ignore[union-attr]
            await message.answer("数据统计已停止，用量同步循环已关闭；限额任务与写闸门状态保持不变。")
        except Exception:
            await message.answer("停止数据统计失败，请检查服务日志。")

    @router.message(Command("settaskquota"))
    async def set_task_quota(message: Message, command: CommandObject, task: QuotaTaskService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        if len(values) == 2:
            name_arg: str | None = values[0]
            amount_arg = values[1]
        elif len(values) == 1:
            name_arg, amount_arg = None, values[0]
        else:
            await message.answer("用法：/settaskquota &lt;任务名&gt; 金额（仅一个任务时可省略任务名）")
            return
        try:
            amount = Decimal(amount_arg)
        except InvalidOperation:
            await message.answer("用法：/settaskquota &lt;任务名&gt; 金额")
            return
        try:
            name, value = await task.set_limit(name_arg, amount, message.from_user.id)  # type: ignore[union-attr]
            await message.answer(f"任务 {html.escape(name)} 每坑额度已设置为 ${value:.2f}", skip_auto_delete=True)
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))

    @router.message(Command("settaskseats"))
    async def set_task_seats(message: Message, command: CommandObject, device_seats: DeviceSeatService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        usage = "用法：/settaskseats &lt;任务名&gt; 总车位（仅一个任务时可省略任务名）"
        if len(values) == 2:
            name_arg: str | None = values[0]
            count_arg = values[1]
        elif len(values) == 1:
            name_arg, count_arg = None, values[0]
        else:
            await message.answer(usage)
            return
        if not count_arg.isdigit():
            await message.answer(usage)
            return
        try:
            result = await device_seats.set_total(name_arg, int(count_arg), message.from_user.id)  # type: ignore[union-attr]
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        name = html.escape(result.name)
        if result.mode == IMMEDIATE:
            if result.old_total_seats == result.total_seats:
                text = f"任务 {name} 总车位仍为 {result.total_seats}，每坑额度 ${result.limit_usd:.2f} 不变。"
            else:
                text = (
                    f"任务 {name} 总车位已从 {result.old_total_seats} 改为 {result.total_seats}，立即生效："
                    f"本轮总额度不变，每坑额度 ${result.old_limit_usd:.2f} → ${result.limit_usd:.2f}。"
                )
        elif result.pending_total_seats is None:
            text = f"任务 {name} 总车位保持 {result.total_seats}，没有待生效的变更。"
        else:
            text = (
                f"任务 {name} 总车位将在下一轮改为 {result.pending_total_seats}"
                f"（本轮仍为 {result.total_seats}，每坑额度 ${result.limit_usd:.2f} 不变）。"
            )
        await message.answer(f"{text}\n有效成员当前共占 {result.allocated_seats} 坑。", skip_auto_delete=True)

    @router.message(Command("seatmode"))
    async def seat_mode(message: Message, command: CommandObject, device_seats: DeviceSeatService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        usage = "用法：/seatmode [任务名] now|next（now：改总车位立即生效；next：下一轮生效）"
        name_arg: str | None = None
        mode_arg: str | None = None
        if len(values) == 2:
            name_arg, mode_arg = values
        elif len(values) == 1:
            if values[0].casefold() in _SEAT_MODE_ARGS:
                mode_arg = values[0]
            else:
                name_arg = values[0]
        elif values:
            await message.answer(usage)
            return
        mode = _SEAT_MODE_ARGS.get(mode_arg.casefold()) if mode_arg is not None else None
        if mode_arg is not None and mode is None:
            await message.answer(usage)
            return
        try:
            if mode is None:
                summary = await device_seats.summary(name_arg)
                await message.answer(
                    f"任务 {html.escape(summary.name)} 总车位变更方式：{_SEAT_MODE_LABELS[summary.seat_change_mode]}。\n{usage}"
                )
                return
            summary = await device_seats.set_mode(name_arg, mode, message.from_user.id)  # type: ignore[union-attr]
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        text = f"任务 {html.escape(summary.name)} 总车位变更方式已设为：{_SEAT_MODE_LABELS[summary.seat_change_mode]}。"
        if summary.pending_total_seats is not None:
            text += f"\n已排期的总车位 {summary.pending_total_seats} 仍会在下一轮生效。"
        await message.answer(text, skip_auto_delete=True)

    @router.message(Command("setuserseats"))
    async def set_user_seats(message: Message, command: CommandObject, device_seats: DeviceSeatService) -> None:
        if not is_admin(message):
            return
        values = (command.args or "").split()
        usage = "用法：/setuserseats &lt;任务名&gt; 本地用户ID 占坑数（仅一个任务时可省略任务名；本地 ID 见 /member）"
        if len(values) == 3:
            name_arg: str | None = values[0]
            id_arg, seats_arg = values[1], values[2]
        elif len(values) == 2:
            name_arg = None
            id_arg, seats_arg = values
        else:
            await message.answer(usage)
            return
        if not id_arg.isdigit() or not seats_arg.isdigit():
            await message.answer(usage)
            return
        try:
            result = await device_seats.set_user_seats(name_arg, int(id_arg), int(seats_arg), message.from_user.id)  # type: ignore[union-attr]
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
            return
        lines = [
            f"任务 {html.escape(result.name)} 本地用户 {result.user_id} 占坑：{result.old_seats} → {result.seats}，"
            f"个人额度立即按每坑额度 × {result.seats} 计算。",
            f"有效成员已占 {result.allocated_seats}/{result.capacity} 坑。",
        ]
        if not result.counted:
            lines.append("注意：该用户当前未绑定、已禁用或不在任务范围内，占坑暂不计入。")
        if result.seats > result.old_seats:
            lines.append("如果该用户本轮已因超额被锁定，提高占坑不会解锁，下一轮起按新额度计算。")
        await message.answer("\n".join(lines), skip_auto_delete=True)

    @router.message(Command("addtaskmember"))
    async def add_task_member(
        message: Message,
        command: CommandObject,
        task: QuotaTaskService,
        device_task_members: DeviceTaskMemberService,
    ) -> None:
        if not is_admin(message):
            return
        try:
            values = (command.args or "").split()
            name, raw_ids = await task.resolve_members_args(
                values,
                usage="用法：/addtaskmember <任务名> <本地用户ID> ...（仅一个任务时可省略任务名）",
            )
            if len(raw_ids) == 1 and raw_ids[0].casefold() == "all":
                await device_task_members.reset_all(name, message.from_user.id)  # type: ignore[union-attr]
                await message.answer(f"任务 {html.escape(name)} 成员范围已切回 ALL。")
                return
            ids = _parse_local_ids(raw_ids)
            result = await device_task_members.add_members(name, ids, message.from_user.id)  # type: ignore[union-attr]
            snapshot = await device_task_members.snapshot(name)
            rendered = ", ".join(str(value) for value in result)
            if snapshot.scope_mode == EXCLUDE:
                await message.answer(f"已将本地用户重新纳入任务 {html.escape(name)}：{rendered}（范围为 EXCLUDE，剩余排除 {len(snapshot.member_ids)} 个）")
            else:
                await message.answer(f"已加入任务 {html.escape(name)} 本地用户：{rendered}（范围为 ALLOWLIST）")
        except (DomainError, ValueError) as exc:
            await message.answer(f"成员范围更新失败：{html.escape(str(exc))}")

    @router.message(Command("deletetaskmember"))
    async def delete_task_member(
        message: Message,
        command: CommandObject,
        task: QuotaTaskService,
        device_task_members: DeviceTaskMemberService,
    ) -> None:
        if not is_admin(message):
            return
        try:
            values = (command.args or "").split()
            name, raw_ids = await task.resolve_members_args(
                values,
                usage="用法：/deletetaskmember <任务名> <本地用户ID> ...（仅一个任务时可省略任务名）",
            )
            ids = _parse_local_ids(raw_ids)
            removal = await device_task_members.remove_members(name, ids, message.from_user.id)  # type: ignore[union-attr]
            snapshot = await device_task_members.snapshot(name)
            rendered = ", ".join(str(value) for value in removal.user_ids)
            if snapshot.scope_mode == EXCLUDE:
                summary = f"已将本地用户从任务 {html.escape(name)} 排除：{rendered}（范围为 EXCLUDE，其余及新加入用户仍被覆盖）"
            else:
                summary = f"已移除任务 {html.escape(name)} 本地用户：{rendered}；ALLOWLIST 为空时不会执行任何配额动作。"
            await _answer_lines(message, [summary, *_member_revocation_lines(removal.revocations)])
        except (DomainError, ValueError) as exc:
            await message.answer(f"成员范围更新失败：{html.escape(str(exc))}")

    @router.message(Command("recovery_enable"))
    async def recovery_enable(message: Message, command: CommandObject, device_account_reconcile: DeviceAccountReconcileService) -> None:
        if not is_admin(message):
            return
        try:
            await device_account_reconcile.reconcile(operator_id=message.from_user.id)  # type: ignore[union-attr]
            # This explicit recovery command retains its historical contract:
            # validate the live account, then leave every task stopped for a
            # deliberate /starttask.
            await device_account_reconcile.gate.force_stop("reclaude_recovery_validated_tasks_stopped")
            await message.answer("Reclaude 账号已自动核对；任务保持 STOPPED，写闸未开启。需要启用配额时请使用 /starttask。")
        except DomainError as exc:
            await message.answer(html.escape(str(exc)))
        except Exception:
            await message.answer("恢复失败，写操作仍已暂停，请检查 Reclaude 登录和账号状态。")

    @router.message(Command("update"))
    async def update(message: Message, updater: UpdateService) -> None:
        if not is_admin(message):
            return
        if not updater.available:
            await message.answer("自动更新不可用：容器未挂载 Docker socket。")
            return
        if updater.in_progress:
            await message.answer("已有更新正在进行中。")
            return
        async with updater.run():
            await message.answer("正在检查并拉取最新镜像…")
            try:
                check = await updater.check_for_update()
            except UpdateError as exc:
                await message.answer(f"更新失败：{exc}")
                return
            if not check.changed:
                await message.answer(f"当前已是最新版本（{check.image_spec}）。")
                return
            await message.answer("发现新版本，正在更新，Bot 将短暂离线后自动恢复，完成后会通知你。")
            try:
                await updater.apply_update(check, message.chat.id)
            except UpdateError as exc:
                await message.answer(f"更新失败：{exc}")

    return router


def _format_datetime(value: object) -> str:
    if isinstance(value, datetime):
        return format_beijing(value)
    return value.isoformat() if hasattr(value, "isoformat") else "unknown"


async def _account_inventory_lines(recovery: RecoveryService) -> list[str]:
    listing = await recovery.list_accounts()
    selected = listing.selected_account_id
    lines = [f"当前账号状态：{html.escape(listing.me.current_account.status)}"]
    lines.extend(_rotation_queue_lines(listing.me.rotation_queue))
    lines.append(f"已选择账号：{html.escape(selected) if selected else '未选择'}")
    if not listing.accounts.items:
        lines.append("实时账号：暂无")
        return lines
    lines.append("实时账号：")
    for account in listing.accounts.items:
        account_id = html.escape(str(account.account_id)) if account.account_id is not None else "无效"
        email = html.escape(account.account_email or "-")
        lifecycle = html.escape(account.lifecycle or "unknown")
        health = html.escape(account.health or "unknown")
        marker = " [当前]" if selected is not None and str(account.account_id).strip() == selected.strip() else ""
        lines.append(f"- {account_id}{marker} | {email} | lifecycle={lifecycle} | health={health}")
    return lines


def _rotation_queue_lines(queue: RotationQueue | None) -> list[str]:
    if queue is None:
        return []
    parts = [f"换号队列：{html.escape(queue.status or 'unknown')}"]
    if queue.position is not None:
        total = f"/{queue.tier_total}" if queue.tier_total is not None else ""
        parts.append(f"位置 {queue.position}{total}")
    if queue.target_plan_tier:
        parts.append(f"目标 {html.escape(queue.target_plan_tier)}")
    if queue.task_type:
        parts.append(f"类型 {html.escape(queue.task_type)}")
    return [" | ".join(parts)]


def _round_quota_lines(limit: Decimal | None, estimate: Decimal | None, reason: str | None) -> list[str]:
    if limit is None:
        return []
    lines = [f"本轮起始每坑额度：${limit:.2f}"]
    if reason == "PREVIOUS_ROUND_ESTIMATE" and estimate is not None:
        lines.append(f"额度来源：上一轮预估 ${estimate:.2f}，扣除 $100 后按总车位均分（最低 $0，向下保留两位小数）")
    elif reason == "NO_VALID_ESTIMATE":
        lines.append("额度来源：上一轮无有效预估，沿用现有额度")
    return lines


_SEAT_MODE_ARGS = {"now": IMMEDIATE, "immediate": IMMEDIATE, "next": NEXT_ROUND, "next_round": NEXT_ROUND}
_SEAT_MODE_LABELS = {IMMEDIATE: "立即生效（now）", NEXT_ROUND: "下一轮生效（next）"}


def _seat_lines(summary: DeviceSeatSummary | None) -> list[str]:
    if summary is None:
        return []
    parts = [f"总车位 {summary.total_seats}", f"有效成员已占 {summary.allocated_seats} 坑"]
    if summary.pending_total_seats is not None:
        parts.append(f"下一轮改为 {summary.pending_total_seats}")
    parts.append(f"车位变更{_SEAT_MODE_LABELS.get(summary.seat_change_mode, summary.seat_change_mode)}")
    lines = ["车位：" + " | ".join(parts)]
    multi = [f"本地用户 {user_id} 占 {seats} 坑" for user_id, seats in summary.user_seats]
    if multi:
        lines.append("多坑成员：" + "，".join(multi))
    return lines


def _device_account_usage_lines(
    usage: DeviceAccountUsage | None,
    *,
    unavailable_reason: str | None = None,
) -> list[str]:
    if usage is None:
        reason = unavailable_reason or "上游查询失败"
        return [f"组织账号用量：暂时不可用（{html.escape(reason)}）"]
    five_hour_reset = _format_datetime(usage.five_hour_resets_at) if usage.five_hour_resets_at is not None else "未激活"
    managed_used = f"${usage.managed_used_usd:.2f}" if usage.managed_used_usd is not None else "—"
    if usage.estimated_total_usd is not None:
        estimate = f"≈${usage.estimated_total_usd:.2f}（按托管设备消费估算，仅供参考）"
    else:
        reason = html.escape(usage.estimate_reason or "数据不足")
        estimate = f"—（{reason}）"
    return [
        f"组织账号：{html.escape(usage.email_masked)} | 状态：{html.escape(usage.account_status or '未知')} "
        f"（快照 {_format_datetime(usage.usage_updated_at)}）",
        f"组织账号 5h 限额：已用 {_format_percent(usage.five_hour_utilization)} | 重置：{five_hour_reset}",
        f"组织账号 7天限额：已用 {_format_percent(usage.seven_day_utilization)} | 重置：{_format_datetime(usage.seven_day_resets_at)}",
        f"本周期托管设备已用：{managed_used}",
        f"预估总额度：{estimate}",
    ]


def _format_percent(value: Decimal | None) -> str:
    return f"{value:.1f}%" if value is not None else "未知"


async def _record_username_safely_from_store(
    factory: async_sessionmaker[AsyncSession],
    telegram_user_id: int,
    username: str | None,
) -> None:
    """Refresh the local username cache without breaking the calling command."""
    try:
        async with factory() as session:
            async with session.begin():
                user = await session.scalar(
                    select(User).where(User.telegram_user_id == telegram_user_id).with_for_update()
                )
                if user is not None:
                    user.telegram_username = username.casefold() if username else None
                    user.updated_at = utcnow()
    except Exception as exc:
        log.warning("telegram_username_refresh_failed", telegram_user_id=telegram_user_id, error=str(exc))


async def _find_local_user(
    factory: async_sessionmaker[AsyncSession],
    *,
    telegram_user_id: int | None = None,
    username: str | None = None,
) -> tuple[int, str, datetime] | None:
    if (telegram_user_id is None) == (username is None):
        raise EligibilityError("需要指定一个 Telegram 用户")
    async with factory() as session:
        statement = select(User.id, User.email, User.expires_at)
        if telegram_user_id is not None:
            statement = statement.where(User.telegram_user_id == telegram_user_id)
        else:
            statement = statement.where(User.telegram_username == str(username).casefold())
        rows = (await session.execute(statement.limit(2))).all()
    if len(rows) > 1:
        raise EligibilityError("该用户名对应多个本地用户，请使用 Telegram 用户提及")
    if not rows:
        return None
    return rows[0].id, rows[0].email, rows[0].expires_at


async def _find_existing_user_by_email(
    factory: async_sessionmaker[AsyncSession],
    email: str,
) -> int:
    normalized = normalize_email(email)
    async with factory() as session:
        user_id = await session.scalar(select(User.id).where(User.email_normalized == normalized))
    if user_id is None:
        raise EligibilityError("该邮箱未绑定本地用户；请先完成 /bind，不会自动创建用户")
    return user_id


def _parse_local_ids(values: list[str]) -> list[int]:
    if not values or any(not value.isdigit() or int(value) <= 0 for value in values):
        raise EligibilityError("本地用户 ID 必须是正整数")
    return [int(value) for value in values]


def _member_revocation_lines(revocations: Iterable[DeviceTaskMemberRevocation]) -> list[str]:
    items = list(revocations)
    if not items:
        return ["设备：被移除用户在该任务中没有未结束的设备关联，无需撤销。"]
    lines = ["设备撤销："]
    for item in items:
        device = f"设备 {item.device_id}" if item.device_id is not None else f"关联 {item.association_id}"
        prefix = f"- 本地用户 {item.user_id} | {device}："
        if item.status == "SUCCEEDED":
            lines.append(f"{prefix}撤销已确认")
        elif item.status in {"PENDING", "UNKNOWN"}:
            lines.append(f"{prefix}撤销结果待核对，后台会继续核对")
        elif item.status == "SKIPPED":
            lines.append(f"{prefix}认证会话不可用，未尝试撤销；修复后请执行 /deauthuser 邮箱")
        elif item.status == "REJECTED":
            lines.append(f"{prefix}未撤销（{html.escape(item.detail or '状态不允许')}），请稍后执行 /deauthuser 邮箱")
        else:
            lines.append(f"{prefix}撤销未完成，请检查服务日志后执行 /deauthuser 邮箱")
    return lines


async def _answer_lines(message: Message, lines: list[str]) -> None:
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > 4000:
            await message.answer(current)
            current = line
        else:
            current = candidate
    if current:
        await message.answer(current)


def _text_without_entities(text: str, entities: Iterable[MessageEntity]) -> str:
    """Drop entity spans from raw message text; entity offsets are UTF-16 code units."""
    encoded = text.encode("utf-16-le")
    for entity in sorted(entities, key=lambda item: (item.offset, item.length), reverse=True):
        start, end = entity.offset * 2, (entity.offset + entity.length) * 2
        encoded = encoded[:start] + encoded[end:]
    return encoded.decode("utf-16-le")
