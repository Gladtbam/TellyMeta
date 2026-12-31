"""防止重复提交：同一操作串行执行，短时间内重试时返回上次的结果。"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Annotated, Any
from weakref import WeakValueDictionary

from fastapi import Header, Request
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_manager import TelethonClientWarper
from services.accounts.media_name import MEDIA_NAME_REQUIRED
from services.notification_renderer import SelfActionReceiptPayload
from services.notification_service import NotificationService
from services.result import Result

_TTL_SECONDS = 300.0

IdempotencyKey = Annotated[
    str | None, Header(alias="X-Idempotency-Key", max_length=100)
]
"""客户端为一次操作生成的标识；没收到响应而重试时保持不变。"""


class _State:
    """保存在 ``app.state`` 上的近期结果与操作锁。"""

    def __init__(self) -> None:
        self.results: dict[tuple[int, str, str, str], tuple[float, dict[str, Any]]] = {}
        # 目标可由用户任意填写（如激活码），没有操作在使用的锁须自动释放
        self.locks: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )


def _get_state(app: Any) -> _State:
    state = getattr(app.state, "_miniapp_idempotency", None)
    if state is None:
        state = app.state._miniapp_idempotency = _State()
    return state


def _format_plain_sensitive_text(markdown_text: str) -> str:
    """将 Markdown 格式的凭据/激活码消息整理为适合 Mini App 弹窗展示的纯文本。"""
    return markdown_text.replace("`", "").replace("**", "").strip()


def _build_sensitive_fallback_payload(action: str) -> SelfActionReceiptPayload:
    """构造敏感操作脱敏站内兜底载荷（绝不携带明文密码或激活码）。"""
    if action == "signup":
        return SelfActionReceiptPayload(
            action_type="register",
            summary="媒体账号已注册（系统不留存明文密码）。",
        )
    if action == "reset_password":
        return SelfActionReceiptPayload(
            action_type="reset_password",
            summary="媒体账号密码已重置（系统不留存明文密码）。",
        )
    if action == "redeem_code":
        return SelfActionReceiptPayload(
            action_type="redeem_code",
            summary="激活码已核销（系统不留存明文凭据）。",
        )
    return SelfActionReceiptPayload(
        action_type="other",
        summary="安全敏感操作已完成（系统不留存明文凭据）。",
    )


async def _deliver_sensitive_result(
    client: TelethonClientWarper,
    user_id: int,
    action: str,
    raw_message: str,
    dm_success_notice: str,
    dm_failed_prefix: str,
    *,
    app: Any | None = None,
    session: AsyncSession | None = None,
    server_id: int | None = None,
    skip_inbox_fallback: bool = True,
) -> dict[str, Any]:
    """优先通过统一通知管线发送私聊敏感结果；失败时降级为 Mini App 本人一次性展示。

    Note:
        由于请求发起方已在 Mini App 当前会话内等待响应，私聊失败时会当场回传
        ``one_time_result`` 前端一次性弹窗，因此显式传 ``skip_inbox_fallback=True``
        给 ``NotificationService.deliver_direct_dm``：绝不写入 ``NotificationInboxItem``，
        避免站内重复提醒与明文凭据落库。
    """
    target_app = (
        app
        if app is not None
        else SimpleNamespace(state=SimpleNamespace(telethon_client=client))
    )
    dm_delivered, err_detail = await NotificationService(target_app).deliver_direct_dm(
        user_id=user_id,
        message=raw_message,
        parse_mode="markdown",
        client=client,
        skip_inbox_fallback=skip_inbox_fallback,
        fallback_payload=_build_sensitive_fallback_payload(action),
        server_id=server_id,
    )
    if not dm_delivered:
        logger.warning(
            "Telegram 私聊交付敏感结果失败，降级为前端一次性展示（skip_inbox_fallback={}）: user_id={}, action={}, err={}",
            skip_inbox_fallback,
            user_id,
            action,
            err_detail,
        )

    if dm_delivered:
        return {
            "success": True,
            "dm_delivered": True,
            "one_time_result": None,
            "message": dm_success_notice,
        }

    plain_result = _format_plain_sensitive_text(raw_message)
    return {
        "success": True,
        "dm_delivered": False,
        "one_time_result": plain_result,
        "message": (
            f"{dm_failed_prefix}，但 Telegram 私聊未送达，"
            f"请立即保存以下信息（仅本次展示）：\n\n{plain_result}"
        ),
    }


async def run_idempotent(
    request: Request,
    *,
    user_id: int,
    action: str,
    target: str,
    key: str | None,
    executor: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """同一用户的同一操作依次执行；带有相同标识的重试直接返回上次成功的结果。

    Args:
        request: 当前请求，用于访问应用状态。
        user_id: 操作人。
        action: 操作名称。
        target: 操作对象；不同对象的操作互不等待。
        key: 客户端的 ``X-Idempotency-Key``；为空时只保证依次执行。
        executor: 实际执行的操作；只有返回的 ``success`` 为真时才记录结果。
    """
    state = _get_state(request.app)
    lock_key = (user_id, action, target)
    lock = state.locks.get(lock_key)
    if lock is None:
        lock = state.locks[lock_key] = asyncio.Lock()

    async with lock:
        now = time.monotonic()
        for expired in [k for k, (until, _) in state.results.items() if until <= now]:
            del state.results[expired]
        if not key:
            return await executor()

        result_key = (*lock_key, key)
        if saved := state.results.get(result_key):
            return dict(saved[1])
        response = await executor()
        if response.get("success"):
            state.results[result_key] = (now + _TTL_SECONDS, dict(response))
        return response


async def run_sensitive_action(
    request: Request,
    *,
    user_id: int,
    action: str,
    target: str,
    key: str | None,
    client: TelethonClientWarper,
    operation: Callable[[], Awaitable[Result]],
    label: str,
    private_label: str,
    session: AsyncSession | None = None,
    server_id: int | None = None,
) -> dict[str, Any]:
    """执行结果中带有密码或激活码的操作，结果只私聊发送或当场显示一次。

    Args:
        label: 操作成功的说法，如「注册成功」。
        private_label: 私聊送达后的提示中，对所发内容的称呼。
    """

    async def _run() -> dict[str, Any]:
        result = await operation()
        if not result.success:
            return {
                "success": False,
                "message": result.message,
                "needs_media_name": result.extra_data == MEDIA_NAME_REQUIRED,
            }
        return await _deliver_sensitive_result(
            client=client,
            user_id=user_id,
            action=action,
            raw_message=result.message,
            dm_success_notice=f"{label}，{private_label}已发送到您的 Telegram 私聊。",
            dm_failed_prefix=label,
            app=request.app,
            session=session,
            server_id=server_id,
        )

    return await run_idempotent(
        request,
        user_id=user_id,
        action=action,
        target=target,
        key=key,
        executor=_run,
    )
