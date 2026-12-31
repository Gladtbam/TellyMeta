"""通过 Telegram 私聊接收字幕压缩包的会话流程。"""

import contextlib
import textwrap
from types import SimpleNamespace

import aiofiles.tempfile
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient, errors

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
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


async def run_subtitle_upload_flow(
    user_id: int,
    telethon_client: TelethonClientWarper,
    session: AsyncSession | None,
    radarr_clients: dict[int, RadarrClient],
    sonarr_clients: dict[int, SonarrClient],
    media_server_id: int,
    allowance: UploadAllowance,
) -> None:
    """运行上传字幕流程 (Conversation)，仅在所属媒体服务器已绑定的 Arr 实例中定位目标"""
    chat_id = user_id
    client: TelegramClient = telethon_client.client

    async def _run_with_session(active_session: AsyncSession) -> None:
        subtitle_service = SubtitleService(
            active_session, radarr_clients, sonarr_clients, allowance
        )

        try:
            async with client.conversation(chat_id, timeout=300) as conv:
                intro_msg = await conv.send_message(
                    build_intro(
                        subtitle_service.allowed_extensions,
                        is_admin=allowance.is_admin,
                    )
                )
                if isinstance(intro_msg, list):
                    intro_msg = intro_msg[0]

                # Wait for file loop
                while True:
                    response_msg = await conv.get_response()
                    if response_msg.text and response_msg.text.startswith("/"):
                        await intro_msg.edit("❌ 检测到命令，已取消上传。")
                        return

                    if not response_msg.file:
                        await intro_msg.edit(
                            "请发送一个带有文件的消息 (Zip 格式)，或发送 /cancel 取消。"
                        )
                        continue

                    if not (response_msg.file.name or "").lower().endswith(".zip"):
                        await intro_msg.edit(
                            "❌ 格式错误！仅支持 `.zip` 格式的压缩包，请重新发送。"
                        )
                        continue

                    if response_msg.file.size > MAX_FILE_SIZE:
                        await intro_msg.edit(
                            f"❌ 文件过大！最大支持 {MAX_FILE_SIZE // 1024 // 1024} MiB，请重新发送。"
                        )
                        continue

                    # Valid file found
                    break

                processing_msg = await intro_msg.edit(
                    "📥 正在接收并处理文件，请稍候..."
                )

                async with aiofiles.tempfile.NamedTemporaryFile(
                    suffix=".zip"
                ) as tmp_file:
                    file_path = await response_msg.download_media(file=tmp_file.name)

                    if not file_path:
                        await processing_msg.edit("❌ 文件下载失败，请重试。")
                        return

                    file_name = response_msg.file.name
                    target_arr_id: int | None = None

                    # 若多个已绑定实例均匹配同一外部媒体 ID，先让用户明确目标实例再写入
                    parsed = SubtitleService.parse_subtitle_zip_filename(file_name)
                    if parsed:
                        m_type, m_id = parsed
                        targets = await subtitle_service.find_matching_arr_targets(
                            media_server_id, m_type, m_id
                        )
                        if len(targets) > 1:
                            options_text = "\n".join(
                                TelegramMessage.render_markdown(
                                    t"{idx}. {name} (ID: {aid})"
                                )
                                for idx, (aid, name) in enumerate(targets, 1)
                            )
                            await processing_msg.edit(
                                TelegramMessage.render_markdown(t"""\
                                    ⚠️ 多个已绑定的实例均匹配该媒体，请回复对应序号明确目标：

                                    {options_text:raw}

                                    发送 `/cancel` 取消。""")
                            )
                            while True:
                                choice_msg = await conv.get_response()
                                choice_text = (choice_msg.text or "").strip()
                                if choice_text.startswith("/"):
                                    await processing_msg.edit("❌ 已取消上传。")
                                    return
                                if choice_text.isdigit():
                                    idx = int(choice_text)
                                    if 1 <= idx <= len(targets):
                                        target_arr_id = targets[idx - 1][0]
                                        await processing_msg.edit(
                                            "📥 正在写入目标实例，请稍候..."
                                        )
                                        break
                                await conv.send_message(
                                    f"请输入有效序号（1-{len(targets)}），或发送 `/cancel` 取消。"
                                )

                    result = await subtitle_service.handle_file_upload(
                        user_id,
                        file_path,
                        file_name,
                        media_server_id=media_server_id,
                        target_arr_id=target_arr_id,
                    )
                    if result.success:
                        await processing_msg.edit(result.message)
                    else:
                        await processing_msg.edit(
                            TelegramMessage.render_markdown(
                                t"❌ **上传失败**\n\n{result.message:raw}"
                            )
                        )

                with contextlib.suppress(Exception):
                    await response_msg.delete()

        except errors.AlreadyInConversationError:
            app_obj = getattr(telethon_client, "app", None) or SimpleNamespace(
                state=SimpleNamespace(telethon_client=telethon_client)
            )
            await NotificationService(app_obj).deliver_direct_dm(
                user_id=chat_id,
                message="⚠️ 错误：当前已有正在进行的会话。\n请先完成它，或发送 /cancel 指令。",
                parse_mode="md",
                client=telethon_client,
                skip_inbox_fallback=True,
            )
        except TimeoutError:
            app_obj = getattr(telethon_client, "app", None) or SimpleNamespace(
                state=SimpleNamespace(telethon_client=telethon_client)
            )
            await NotificationService(app_obj).deliver_direct_dm(
                user_id=chat_id,
                message="⏳ 操作超时，字幕上传会话已结束。",
                parse_mode="md",
                client=telethon_client,
                skip_inbox_fallback=True,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error(t"Conversation error: {e}")
            app_obj = getattr(telethon_client, "app", None) or SimpleNamespace(
                state=SimpleNamespace(telethon_client=telethon_client)
            )
            await NotificationService(app_obj).deliver_direct_dm(
                user_id=chat_id,
                message=TelegramMessage.render_markdown(t"❌ 发生未知错误: {e!s}"),
                parse_mode="md",
                client=telethon_client,
                skip_inbox_fallback=True,
            )

    if session is not None:
        await _run_with_session(session)
    else:
        async with async_session() as bg_session:
            await _run_with_session(bg_session)
