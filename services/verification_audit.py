"""入群验证拒审通知：短时间内大量出现时合并为一条，避免管理员私聊被刷屏。"""

import asyncio
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.task_utils import create_background_task
from services.notification_renderer import (
    VerificationRejectAuditPayload,
    VerificationRejectSummaryPayload,
)
from services.notification_service import emit_notification_safely

_WINDOW_SECONDS = 600.0


class RejectionDigest:
    """首条通知立即发出，此后每个时间窗口内的通知合并为一条。"""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._held: list[VerificationRejectAuditPayload] = []
        self._window: asyncio.Task[None] | None = None

    async def add(
        self, payload: VerificationRejectAuditPayload, session: AsyncSession
    ) -> None:
        """发出一条拒审通知，或留待窗口结束时合并发送。"""
        if self._window is not None:
            self._held.append(payload)
            return
        self._window = create_background_task(self._run_window())
        await emit_notification_safely(
            self._app,
            payload,
            source_key=f"verify_reject:{payload.user_id}",
            session=session,
        )

    async def flush(self) -> None:
        """立即发出尚未发送的通知。"""
        held, self._held = self._held, []
        if held:
            await emit_notification_safely(
                self._app,
                held[0] if len(held) == 1 else VerificationRejectSummaryPayload(held),
                source_key="verify_reject",
            )

    async def _run_window(self) -> None:
        """每个窗口结束时发送汇总，直到某个窗口内不再有新通知。"""
        try:
            while True:
                await asyncio.sleep(_WINDOW_SECONDS)
                if not self._held:
                    return
                await self.flush()
        finally:
            self._window = None


def get_rejection_digest(app: Any) -> RejectionDigest:
    """获取或创建应用级共享的 ``RejectionDigest``。"""
    digest: RejectionDigest | None = getattr(app.state, "rejection_digest", None)
    if digest is None:
        digest = app.state.rejection_digest = RejectionDigest(app)
    return digest
