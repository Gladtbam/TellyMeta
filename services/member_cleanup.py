"""清理已退群或已注销 Telegram 账号的用户。"""

import json
from collections.abc import Sequence
from typing import Any, Literal

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import FloodWaitError, InputUserDeactivatedError, RPCError

from core.telegram_manager import MemberList, is_account_deleted
from repositories.alt_account_repo import AltAccountRepository
from repositories.config_repo import ConfigRepository
from repositories.telegram_repo import TelegramRepository
from services.group_members import TELEGRAM_ERRORS, resolve_tg_display_name
from services.notification_renderer import CleanupInactiveSummaryPayload
from services.notification_service import emit_notification_safely
from services.user_service import UserService

type Presence = Literal["present", "left", "deleted", "unknown"]

_REASONS: dict[Presence, str] = {"left": "已退群", "deleted": "Telegram 账号已注销"}


async def _check_member(client: Any, user_id: int) -> Presence:
    """向 Telegram 查询单个用户是否仍在群内。"""
    try:
        member = await client.get_participant(user_id)
    except FloodWaitError:
        raise
    except InputUserDeactivatedError:
        return "deleted"
    except (RPCError, ValueError) as exc:
        # 没私聊过 Bot、Bot 本地也没有记录的用户无法按 ID 查询，不代表已退群
        logger.warning("无法按 ID 核实用户 {} 是否在群内: {}", user_id, exc)
        return "unknown"
    if member is None:
        return "left"
    return "deleted" if is_account_deleted(member, user_id) else "present"


async def _load_members(client: Any) -> tuple[MemberList, str]:
    """读取群成员列表；列表不能证明某人已退群时，同时返回原因。"""
    try:
        members = await client.get_all_members()
    except TELEGRAM_ERRORS as exc:
        logger.warning("读取群成员列表失败: {}", exc)
        return MemberList({}, 0), "读取群成员列表失败"
    if members.is_complete:
        return members, ""
    progress = f"{len(members.deleted_by_id)}/{members.total}"
    logger.warning("群成员列表不完整，只取到 {} 人", progress)
    return members, f"群成员列表不完整，只取到 {progress} 人"


def _find_in_list(members: MemberList, user_id: int) -> Presence:
    """在群成员列表中查找；只有列表完整时，找不到才算已退群。"""
    is_deleted = members.deleted_by_id.get(user_id)
    if is_deleted is None:
        return "left" if members.is_complete else "unknown"
    return "deleted" if is_deleted else "present"


async def _take_new_unverified(
    config_repo: ConfigRepository, user_ids: Sequence[int]
) -> list[int]:
    """返回还没提示过管理员的用户，并记下本次无法核实的全部用户。"""
    key = ConfigRepository.KEY_UNVERIFIED_MEMBERS
    known = set(json.loads(ConfigRepository.get_state(key) or "[]"))
    if known != set(user_ids):
        await config_repo.set_settings(key, json.dumps(sorted(user_ids)))
    return [user_id for user_id in user_ids if user_id not in known]


async def cleanup_departed_members(app: Any, session: AsyncSession) -> None:
    """删除已退群或已注销的用户的媒体账号和数据，并通知管理员。

    无法确定是否在群内的用户不作处理，每人只提示一次。因大小号被移出的人，媒体账号会保留。
    """
    client = app.state.telethon_client
    user_service = UserService(app, session)
    alt_repo = AltAccountRepository(session)
    users = await TelegramRepository(session).get_all_users()
    banned = await alt_repo.get_banned_ids()
    # 删除账号可能回滚会话并使 ORM 对象过期，提前取出 ID
    user_ids = [int(user.id) for user in users if not user.is_admin]
    kept = banned & {int(user.id) for user in users if user.media_users}
    logger.debug("开始核实 {} 名用户是否仍在群内", len(user_ids))

    cleaned: list[str] = []
    failed: list[str] = []

    async def remove(user_id: int, presence: Presence) -> None:
        name = await resolve_tg_display_name(app, user_id)
        label = f"{name}（{user_id}）" if name else str(user_id)
        result = await user_service.delete_account(user_id, "both")
        if result.success:
            logger.info("已清理用户 {}: {}", user_id, _REASONS[presence])
            cleaned.append(f"{label}：{_REASONS[presence]}")
        else:
            logger.error("清理用户 {} 失败: {}", user_id, result.message)
            failed.append(f"{label}：{' '.join(result.message.splitlines())}")

    unknown: list[int] = []
    rejoined: list[int] = []
    for user_id in user_ids:
        presence = await _check_member(client, user_id)
        if user_id in kept and presence != "deleted":
            if presence == "present":
                rejoined.append(user_id)
        elif presence == "unknown":
            unknown.append(user_id)
        elif presence != "present":
            await remove(user_id, presence)

    if rejoined:
        # 管理员已解除封禁，此后与其他成员一样
        await alt_repo.remove_bans(rejoined)

    unverified: list[int] = []
    note = ""
    if unknown:
        members, note = await _load_members(client)
        for user_id in unknown:
            presence = _find_in_list(members, user_id)
            if presence == "unknown":
                unverified.append(user_id)
            elif presence != "present":
                await remove(user_id, presence)

    new_unverified = await _take_new_unverified(ConfigRepository(session), unverified)
    if cleaned or failed or new_unverified:
        await emit_notification_safely(
            app,
            CleanupInactiveSummaryPayload(
                checked_count=len(user_ids),
                cleaned_users=cleaned,
                failed_users=failed,
                unverified_users=[str(user_id) for user_id in new_unverified],
                unverified_count=len(unverified),
                unverified_note=note,
            ),
            session=session,
        )
