"""通过 Telegram 私聊接收字幕压缩包的会话流程。"""

import contextlib
import textwrap
from typing import Any

import aiofiles.tempfile
from fastapi import FastAPI
from loguru import logger
from telethon import errors

from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from services.notification_service import NotificationService
from services.subtitle_quota import UploadAllowance
from services.subtitle_service import SubtitleService

MAX_FILE_SIZE = 20 * 1024 * 1024
INTRO_TEMPLATE = textwrap.dedent("""
    📤 **上传字幕**
    请直接发送字幕压缩包 (Zip)。

    **🗂 命名规则 (必须严格遵守)**：
    • **剧集**: `tvdb-ID.zip` (例如 `tvdb-430047.zip`)
    • **电影**: `tmdb-ID.zip` (例如 `tmdb-842675.zip`)

    **📄 压缩包内文件要求**：
    • **剧集**: S季E集.字幕语言.后缀
    • **电影**: 电影名.字幕语言.后缀
    • **支持的后缀**: {extensions}
    • **字幕语言**: 简体中文 `zh-Hans`，繁体中文 `zh-Hant`，必须紧挨着后缀

    **建议**：
    添加字幕所属字幕组或来源，放在字幕语言之前：
    S季E集或电影名.字幕组或来源.字幕语言.后缀
    例如 `S1E2.字幕组.zh-Hans{example}`

    **传错了**：
    用相同的文件名再上传一次，会替换{replaceable}。

    发送 `/cancel` 或其它指令可退出上传模式。
    """)


def build_intro(extensions: list[str], *, is_admin: bool = False) -> str:
    """生成上传说明，只列出当前允许的字幕格式。"""
    return INTRO_TEMPLATE.format(
        extensions=" ".join(f"`{extension}`" for extension in extensions),
        example=extensions[0],
        replaceable=("已有的那一份，不论是谁传的" if is_admin else "您自己传的那一份"),
    )


class _Cancelled(Exception):
    """用户取消了上传。"""


async def run_subtitle_upload_flow(
    app: FastAPI,
    user_id: int,
    media_server_id: int,
    allowance: UploadAllowance,
) -> None:
    """在私聊中接收字幕压缩包，并写入所属媒体服务器已绑定的 Arr 实例。"""
    telethon_client: TelethonClientWarper = app.state.telethon_client
    try:
        async with (
            async_session() as session,
            telethon_client.client.conversation(user_id, timeout=300) as conversation,
        ):
            service = SubtitleService(
                session, app.state.radarr_clients, app.state.sonarr_clients, allowance
            )
            await _receive(conversation, service, user_id, media_server_id)
        return
    except errors.AlreadyInConversationError:
        notice = "⚠️ 错误：当前已有正在进行的会话。\n请先完成它，或发送 /cancel 指令。"
    except TimeoutError:
        notice = "⏳ 操作超时，字幕上传会话已结束。"
    except Exception:
        # 异常内容可能带有内网地址或服务器路径，只写入日志
        logger.exception("上传字幕会话出错: user_id={}", user_id)
        notice = "❌ 处理过程中发生错误，请稍后重试或联系管理员。"
    await NotificationService(app).deliver_direct_dm(
        user_id=user_id,
        message=notice,
        parse_mode="md",
        client=telethon_client,
        skip_inbox_fallback=True,
    )


async def _receive(
    conversation: Any, service: SubtitleService, user_id: int, media_server_id: int
) -> None:
    """发送说明、等待文件并处理，过程与结果都更新在同一条消息上。"""
    is_admin = service.allowance is not None and service.allowance.is_admin
    status = await conversation.send_message(
        build_intro(service.allowed_extensions, is_admin=is_admin)
    )
    try:
        message = await _wait_for_zip(conversation, status)
        await status.edit("📥 正在接收并处理文件，请稍候...")
        async with aiofiles.tempfile.NamedTemporaryFile(suffix=".zip") as file:
            path = await message.download_media(file=file.name)
            if not path:
                await status.edit("❌ 文件下载失败，请重试。")
                return
            name = message.file.name
            result = await service.handle_file_upload(
                user_id,
                path,
                name,
                media_server_id=media_server_id,
                target_arr_id=await _choose_target(
                    conversation, status, service, media_server_id, name
                ),
            )
    except _Cancelled as exc:
        await status.edit(f"❌ {exc}")
        return
    await status.edit(
        result.message
        if result.success
        else TelegramMessage.render_markdown(t"❌ **上传失败**\n\n{result.message:raw}")
    )
    with contextlib.suppress(errors.RPCError, ConnectionError):
        await message.delete()


async def _wait_for_zip(conversation: Any, status: Any) -> Any:
    """等待用户发来大小合适的压缩包；发来其他内容时说明要求并继续等待。"""
    while True:
        message = await conversation.get_response()
        if (message.text or "").startswith("/"):
            raise _Cancelled("检测到命令，已取消上传。")
        if not message.file:
            notice = "请发送一个带有文件的消息 (Zip 格式)，或发送 /cancel 取消。"
        elif not (message.file.name or "").lower().endswith(".zip"):
            notice = "❌ 格式错误！仅支持 `.zip` 格式的压缩包，请重新发送。"
        elif message.file.size > MAX_FILE_SIZE:
            limit = MAX_FILE_SIZE // 1024 // 1024
            notice = f"❌ 文件过大！最大支持 {limit} MiB，请重新发送。"
        else:
            return message
        with contextlib.suppress(errors.MessageNotModifiedError):
            await status.edit(notice)


async def _choose_target(
    conversation: Any,
    status: Any,
    service: SubtitleService,
    media_server_id: int,
    file_name: str,
) -> int | None:
    """多个实例都收录了该影片时，请用户选择写入哪一个。"""
    parsed = service.parse_subtitle_zip_filename(file_name)
    if parsed is None:
        return None
    targets = await service.find_matching_arr_targets(media_server_id, *parsed)
    if len(targets) < 2:
        return None

    options = "\n".join(
        TelegramMessage.render_markdown(t"{index}. {name} (ID: {arr_id})")
        for index, (arr_id, name) in enumerate(targets, 1)
    )
    await status.edit(
        TelegramMessage.render_markdown(t"""\
            ⚠️ 多个已绑定的实例均匹配该媒体，请回复对应序号明确目标：

            {options:raw}

            发送 `/cancel` 取消。""")
    )
    while True:
        answer = ((await conversation.get_response()).text or "").strip()
        if answer.startswith("/"):
            raise _Cancelled("已取消上传。")
        if answer.isdecimal() and 1 <= int(answer) <= len(targets):
            await status.edit("📥 正在写入目标实例，请稍候...")
            return targets[int(answer) - 1][0]
        await conversation.send_message(
            f"请输入有效序号（1-{len(targets)}），或发送 `/cancel` 取消。"
        )
