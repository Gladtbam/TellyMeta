"""小程序中的入群验证页面：先阅读须知，再完成真人验证或图片验证码。"""

import base64
import math

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import PendingVerification
from models.schemas import (
    JoinCaptchaDto,
    JoinHumanCheckDto,
    JoinNoticeDto,
    JoinPageDto,
    JoinResultDto,
)
from repositories.config_repo import ConfigRepository
from repositories.verification_repo import VerificationRepository
from services.human_check import HumanCheck
from services.join_notice import JoinNotice
from services.verification_service import VerificationService


class JoinPageService:
    """按待验证记录的进度返回页面内容；阅读时长由服务器计算，不依赖用户的设备时间。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.verification = VerificationService(app, session)
        self.repo = VerificationRepository(session)
        self.config_repo = ConfigRepository(session)

    async def open(self, user_id: int) -> JoinPageDto:
        """打开页面，首次打开时开始计时。"""
        await self.repo.start_reading(user_id)
        return await self._build_page(user_id)

    async def confirm_notice(
        self, user_id: int, answer: str, *, is_link_opened: bool
    ) -> JoinPageDto:
        """确认已读完须知，满足全部要求后进入验证码。"""
        challenge = await self.repo.get(user_id)
        notice = JoinNotice.load()
        if challenge is None or notice is None or challenge.is_notice_read:
            return await self._build_page(user_id)

        remaining = await self._remaining_seconds(challenge, notice)
        message = ""
        if notice.url and not is_link_opened:
            message = "请先打开链接阅读"
        elif remaining > 0:
            message = f"请再阅读 {remaining} 秒"
        elif notice.question and answer != notice.answer:
            # 重新计时，避免不看内容、逐个试答案
            await self.repo.start_reading(user_id, restart=True)
            message = "答错了，请重新阅读入群须知"
        else:
            await self.repo.finish_reading(user_id)
        return await self._build_page(user_id, message)

    async def answer_captcha(self, user_id: int, answer: str) -> JoinResultDto:
        """提交验证码答案，返回最终结果。"""
        result = await self.verification.process_verifocation_attempt(user_id, answer)
        return JoinResultDto(success=result.success, message=result.message)

    async def answer_human_check(self, user_id: int, token: str) -> JoinResultDto:
        """提交真人验证的令牌，返回最终结果。"""
        result = await self.verification.confirm_human(user_id, token)
        return JoinResultDto(success=result.success, message=result.message)

    async def request_help(self, user_id: int) -> JoinResultDto:
        """无法完成验证时，请管理员处理。"""
        result = await self.verification.request_help(user_id)
        return JoinResultDto(success=result.success, message=result.message)

    async def _remaining_seconds(
        self, challenge: PendingVerification, notice: JoinNotice
    ) -> int:
        policy = self.config_repo.get_policy_config()
        wait = notice.wait_seconds(policy["verification_timeout_minutes"])
        if challenge.reading_started_at is None:
            return wait
        elapsed = (utc_now() - challenge.reading_started_at).total_seconds()
        return max(0, math.ceil(wait - elapsed))

    async def _build_page(self, user_id: int, message: str = "") -> JoinPageDto:
        challenge = await self.repo.get(user_id)
        if challenge is None:
            return JoinPageDto(step="none")
        policy = self.config_repo.get_policy_config()
        page = JoinPageDto(
            step="captcha",
            chat_title=await self.verification.get_chat_title(),
            timeout_minutes=policy["verification_timeout_minutes"],
            is_join_request=challenge.is_join_request,
            is_help_requested=challenge.is_help_requested,
            message=message,
        )
        notice = JoinNotice.load()
        if notice is not None and not challenge.is_notice_read:
            page.step = "notice"
            page.notice = JoinNoticeDto(
                text=notice.text,
                url=notice.url,
                wait_seconds=await self._remaining_seconds(challenge, notice),
                question=notice.question,
                options=notice.shuffled_options(),
            )
            return page
        if (check := HumanCheck.load()) is not None:
            page.human_check = JoinHumanCheckDto(site_key=check.site_key)
            return page
        options, image = await self.verification.issue_captcha(challenge)
        encoded = base64.b64encode(image.getvalue()).decode()
        page.captcha = JoinCaptchaDto(
            image=f"data:image/png;base64,{encoded}", options=options
        )
        return page
