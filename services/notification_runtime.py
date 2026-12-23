"""通知投递运行时：并发与节流控制、失败重试、站内兜底收件箱与运维告警落库。"""

import asyncio
import contextlib
import hashlib
import io
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors
from telethon.errors import RPCError

from core.time_utils import utc_now
from models.events import NotificationEventSpec, NotificationRouteCategory
from repositories.notification_repo import (
    NotificationInboxRepository,
    OpsAlertRepository,
)
from repositories.server_repo import resolve_runtime_session_factory
from services.notification_renderer import RenderedNotification

SOURCE_KEY_MAX_LENGTH = 128
_FINALIZE_TIMEOUT_SECONDS = 5.0

# 目标不可达：重试或去掉图片都无济于事
_UNREACHABLE_ERRORS: tuple[type[RPCError], ...] = (
    errors.UserIsBlockedError,
    errors.InputUserDeactivatedError,
    errors.UserIdInvalidError,
    errors.PeerIdInvalidError,
    errors.ChatWriteForbiddenError,
    errors.ChannelPrivateError,
    errors.ChannelInvalidError,
)
# 永久错误：立即放弃重试（``ValueError`` 为 Telethon 无法解析目标实体）
_PERMANENT_ERRORS: tuple[type[Exception], ...] = (*_UNREACHABLE_ERRORS, ValueError)
# 瞬时可恢复错误：按指数退避策略有限重试
_TRANSIENT_ERRORS: tuple[type[Exception], ...] = (RPCError, OSError)


def normalize_source_key(source_key: str) -> str:
    """将告警来源键约束在数据库列宽内；超长时以摘要结尾，避免不同来源因截断而相同。"""
    if len(source_key) <= SOURCE_KEY_MAX_LENGTH:
        return source_key
    digest = hashlib.blake2s(source_key.encode(), digest_size=8).hexdigest()
    return f"{source_key[: SOURCE_KEY_MAX_LENGTH - len(digest) - 1]}#{digest}"


def _prepare_upload_file(file: Any) -> Any:
    """将内存图片字节包装为带合法扩展名的全新 BytesIO，保证重试安全且按图片发送。"""
    if not isinstance(file, (bytes, bytearray)):
        return file
    raw = bytes(file)
    if not raw:
        return None
    buf = io.BytesIO(raw)
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        buf.name = "poster.png"
    elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        buf.name = "poster.webp"
    else:
        buf.name = "poster.jpg"
    return buf


@dataclass(frozen=True, slots=True)
class DeliveryTarget:
    """单次 Telegram 出站投递目标描述。"""

    chat_id: int | str
    reply_to: int | None
    label: str
    is_user_dm: bool = False


@dataclass(slots=True)
class OpsAlertBatch:
    """汇总同一次运维告警全部路由目标的投递结果，并在终结后落库 OpsAlertLog。"""

    source_key: str
    server_id: int | None
    spec: NotificationEventSpec
    rendered: RenderedNotification
    remaining: int
    created_at: datetime = field(default_factory=utc_now)
    delivered_targets: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def record(self, target_label: str, error: str | None) -> bool:
        """记录单个目标终态结果，所有目标完成后返回 True。"""
        if error is None:
            self.delivered_targets.append(target_label)
        else:
            self.errors.append(f"{target_label}: {error}")
        self.remaining -= 1
        return self.remaining <= 0

    def _delivery_status(self) -> str:
        if not self.errors:
            return "sent"
        return "partial" if self.delivered_targets else "failed"

    def build_log_fields(self, status: str | None = None) -> dict[str, Any]:
        """构建写入 OpsAlertRepository.create_log 的参数映射。"""
        return {
            "source_key": self.source_key,
            "server_id": self.server_id,
            "event_type": self.spec.event.value,
            "severity": self.spec.severity.value,
            "title": self.rendered.title[:256],
            "body_text": self.rendered.plain_summary,
            "delivered_targets_json": json.dumps(
                self.delivered_targets, ensure_ascii=False
            ),
            "delivery_status": status or self._delivery_status(),
            "error_message": "; ".join(self.errors)[:512] or None,
            "now": self.created_at,
        }


@dataclass(slots=True)
class DeliveryJob:
    """面向单个目标的异步投递任务。"""

    spec: NotificationEventSpec
    category: NotificationRouteCategory
    rendered: RenderedNotification
    target: DeliveryTarget
    server_id: int | None
    user_id: int | None = None
    skip_inbox_fallback: bool = True
    ops_batch: OpsAlertBatch | None = None
    attempts: int = 0


@dataclass(slots=True)
class CooldownEntry:
    """同源运维告警冷却窗口。

    ``has_targets`` 为 ``False`` 表示窗口内的告警因路由禁用或无目标而未发出：重复告警不再
    写入审计日志，但管理员启用路由后可立即触达。
    """

    expires_at: datetime
    has_targets: bool = True


class NotificationRuntime:
    """挂载在 ``app.state`` 上的共享通知投递运行时。

    每个投递任务对应一个协程：先取得目标会话的锁再占用全局并发槽位，因此某个会话被限流时
    不会阻塞其它会话；同一会话内的首次投递保持入队顺序。
    """

    def __init__(
        self,
        app: Any,
        *,
        max_concurrency: int = 4,
        per_chat_min_interval: float = 0.05,
        retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0),
        max_flood_retries: int = 3,
        cooldown_window: timedelta = timedelta(minutes=30),
    ) -> None:
        self.app = app
        self.per_chat_min_interval = per_chat_min_interval
        self.retry_delays = retry_delays
        self.max_flood_retries = max_flood_retries
        self.cooldown_window = cooldown_window
        self.on_channel_failure: Callable[[DeliveryJob, str], Awaitable[None]] | None
        self.on_channel_failure = None

        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._chat_locks: dict[int | str, asyncio.Lock] = {}
        self._chat_last_sent_at: dict[int | str, float] = {}
        self._db_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        # 处于发送阶段（可安全取消并转入兜底）及其中正在退避等待的任务
        self._sending: set[asyncio.Task[Any]] = set()
        self._backing_off: set[asyncio.Task[Any]] = set()
        self._stopping = False

        self._cooldowns: dict[tuple[str, str], CooldownEntry] = {}
        self._cooldown_cleared_at: dict[tuple[str, str], datetime] = {}

    # ---------------------------------------------------------------- 基础设施

    def get_telethon_client(self) -> Any | None:
        """动态读取当前应用上的 Telethon 客户端实例（缺失时返回 None）。"""
        return getattr(getattr(self.app, "state", None), "telethon_client", None)

    @contextlib.asynccontextmanager
    async def db_session(
        self, session: AsyncSession | None = None
    ) -> AsyncIterator[AsyncSession]:
        """复用调用方会话，或串行打开一个独立会话。"""
        if session is not None:
            yield session
            return
        factory = resolve_runtime_session_factory(self.app)
        if factory is None:
            raise SQLAlchemyError("应用未绑定数据库")
        async with self._db_lock, factory() as db:
            yield db

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self, drain_timeout: float | None = None) -> bool:
        """等待全部在途任务结束，超时返回 ``False``。"""
        deadline = None if drain_timeout is None else time.monotonic() + drain_timeout
        while self._tasks:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            await asyncio.wait(set(self._tasks), timeout=remaining)
        return True

    async def stop(self, drain_timeout: float = 10.0) -> None:
        """停机：退避中的任务立即转入兜底，其余任务限时排空，超时后同样转入兜底。"""
        self._stopping = True
        for task in list(self._backing_off):
            task.cancel()
        if await self.drain(drain_timeout):
            return
        logger.warning("关闭通知队列等待排空超时，未完成的投递将转入兜底记录")
        for task in list(self._sending):
            task.cancel()
        await self.drain(_FINALIZE_TIMEOUT_SECONDS)

    # ---------------------------------------------------------------- 投递

    def enqueue(self, job: DeliveryJob) -> None:
        """异步投递单个任务，不阻塞调用方。"""
        self._spawn(self._run_job(job))

    async def _run_job(self, job: DeliveryJob) -> None:
        """执行投递并记录最终结果；停机取消视为投递失败，以免必达通知丢失。"""
        task = asyncio.current_task()
        assert task is not None
        self._sending.add(task)
        try:
            error = await self._send_with_retries(job)
        except asyncio.CancelledError:
            error = "服务停止，未能完成投递"
        finally:
            self._sending.discard(task)

        if error is not None:
            await self.persist_inbox_fallback(job, error_message=error)
        if job.ops_batch is not None and job.ops_batch.record(job.target.label, error):
            await self._persist_ops_log(job.ops_batch.build_log_fields())
        if (
            error is not None
            and self.on_channel_failure is not None
            and not self._stopping
        ):
            await self.on_channel_failure(job, error)

    async def _send_with_retries(self, job: DeliveryJob) -> str | None:
        """按异常类型执行限流等待或退避重试，返回最终失败原因；成功时返回 ``None``。"""
        flood_attempts = transient_attempts = 0
        while True:
            job.attempts += 1
            client = self.get_telethon_client()
            if client is None:
                error = "Telethon 客户端不可用"
                break
            try:
                await self.send_with_chat_pacing(
                    client,
                    chat_id=job.target.chat_id,
                    message=job.rendered.telegram_html,
                    file=job.rendered.image,
                    buttons=job.rendered.buttons,
                    reply_to=job.target.reply_to,
                )
                return None
            except errors.FloodWaitError as exc:
                error = str(exc)
                if flood_attempts >= self.max_flood_retries:
                    break
                flood_attempts += 1
                delay = float(max(0, exc.seconds or 0) + 1)
            except _PERMANENT_ERRORS as exc:
                error = str(exc)
                break
            except _TRANSIENT_ERRORS as exc:
                error = str(exc) or type(exc).__name__
                if transient_attempts >= len(self.retry_delays):
                    break
                delay = self.retry_delays[transient_attempts]
                transient_attempts += 1
            except Exception as exc:  # pylint: disable=broad-exception-caught
                error = str(exc) or type(exc).__name__
                break

            if self._stopping:
                break
            logger.warning(
                "通知投递失败，将于 {}s 后重试: event={}, target={}, err={}",
                delay,
                job.spec.event.value,
                job.target.label,
                error,
            )
            await self._back_off(delay)

        logger.error(
            "通知投递失败: event={}, target={}, attempts={}, err={}",
            job.spec.event.value,
            job.target.label,
            job.attempts,
            error,
        )
        return error

    async def _back_off(self, delay: float) -> None:
        """退避等待；期间任务可被 ``stop`` 立即取消。"""
        task = asyncio.current_task()
        assert task is not None
        self._backing_off.add(task)
        try:
            await asyncio.sleep(delay)
        finally:
            self._backing_off.discard(task)

    async def send_with_chat_pacing(
        self,
        client: Any,
        *,
        chat_id: int | str,
        message: str,
        file: Any = None,
        buttons: Sequence[Any] | None = None,
        reply_to: int | None = None,
        parse_mode: str | None = "html",
    ) -> Any:
        """按目标 chat_id 加锁并执行最小发送间隔节流后调用 Telethon 发送消息。

        图片无法发送（链接失效、尺寸不支持、说明文字超长等）时改为仅发送文本。
        """
        async with self._chat_locks.setdefault(chat_id, asyncio.Lock()):
            last_sent = self._chat_last_sent_at.get(chat_id)
            if last_sent is not None:
                wait_for = last_sent + self.per_chat_min_interval - time.monotonic()
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
            options: dict[str, Any] = {
                "chat_id": chat_id,
                "message": message,
                "buttons": buttons,
                "reply_to": reply_to,
                "parse_mode": parse_mode,
                "link_preview": False,
            }
            try:
                async with self._semaphore:
                    upload = _prepare_upload_file(file)
                    if upload is not None:
                        try:
                            return await client.send_message(file=upload, **options)
                        except _UNREACHABLE_ERRORS:
                            raise
                        except (errors.BadRequestError, ValueError, TypeError) as exc:
                            logger.warning(
                                "通知图片发送失败，改为仅发送文本: chat={}, err={}",
                                chat_id,
                                exc,
                            )
                    return await client.send_message(file=None, **options)
            finally:
                self._chat_last_sent_at[chat_id] = time.monotonic()

    # ---------------------------------------------------------------- 落库

    def log_undelivered_alert(self, batch: OpsAlertBatch, status: str) -> None:
        """异步记录因路由禁用或无目标而未发出的运维告警，保证管理审计可查。"""
        self._spawn(self._persist_ops_log(batch.build_log_fields(status)))

    async def _persist_ops_log(self, log_fields: dict[str, Any]) -> None:
        """将运维告警日志写入数据库，失败仅记录日志。"""
        try:
            async with self.db_session() as db:
                await OpsAlertRepository(db).create_log(**log_fields)
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("写入 OpsAlertLog 失败: {}", exc)

    async def persist_inbox_fallback(
        self, job: DeliveryJob, *, error_message: str
    ) -> None:
        """私聊最终失败且未设置跳过兜底标记时，写入仅存脱敏摘要的站内收件箱。"""
        if not job.target.is_user_dm or job.user_id is None or job.skip_inbox_fallback:
            return
        action_url = job.rendered.action_url
        try:
            async with self.db_session() as db:
                await NotificationInboxRepository(db).create_item(
                    user_id=job.user_id,
                    server_id=job.server_id,
                    event_type=job.spec.event.value,
                    category=job.category.value,
                    severity=job.spec.severity.value,
                    title=job.rendered.title[:256],
                    body_text=job.rendered.plain_summary,
                    action_url=action_url[:512] if action_url else None,
                    is_mandatory=job.spec.is_mandatory,
                    delivery_error=error_message[:512],
                    now=utc_now(),
                )
        except (SQLAlchemyError, OSError) as exc:
            logger.warning(
                "写入站内兜底收件箱失败: user_id={}, event={}, err={}",
                job.user_id,
                job.spec.event.value,
                exc,
            )

    # ---------------------------------------------------------------- 冷却

    def get_cooldown(self, key: tuple[str, str]) -> CooldownEntry | None:
        """返回尚未过期的冷却窗口。"""
        entry = self._cooldowns.get(key)
        if entry is not None and utc_now() > entry.expires_at:
            del self._cooldowns[key]
            return None
        return entry

    def begin_cooldown(self, key: tuple[str, str]) -> CooldownEntry:
        """登记新的冷却窗口，并顺便清理过期条目以限制内存占用。"""
        now = utc_now()
        if len(self._cooldowns) > 256:
            self._cooldowns = {
                k: v for k, v in self._cooldowns.items() if v.expires_at >= now
            }
            cutoff = now - self.cooldown_window
            self._cooldown_cleared_at = {
                k: v for k, v in self._cooldown_cleared_at.items() if v >= cutoff
            }
        entry = CooldownEntry(expires_at=now + self.cooldown_window)
        self._cooldowns[key] = entry
        return entry

    def discard_cooldown(self, key: tuple[str, str]) -> None:
        """撤销刚登记的冷却窗口（告警处理异常中止时使用）。"""
        self._cooldowns.pop(key, None)

    def clear_cooldown(self, key: tuple[str, str]) -> None:
        """故障恢复时清除冷却窗口，使再次发生的同源故障能立即触达。"""
        self._cooldowns.pop(key, None)
        self._cooldown_cleared_at[key] = utc_now()

    def cooldown_cleared_at(self, key: tuple[str, str]) -> datetime | None:
        """返回本进程内最近一次因恢复而清除冷却的时间。"""
        return self._cooldown_cleared_at.get(key)
