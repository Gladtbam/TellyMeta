"""登录设备的指纹、大小号提醒，以及因此被移出群组的人。"""

from collections.abc import Iterable
from datetime import timedelta
from typing import Any, NamedTuple, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core.time_utils import utc_now
from models.orm import AltAlert, AltAlertMember, GroupBan, LoginDevice

# 设备这么久没再出现就不再保留；没有处理的提醒到期后，同样的人会再提醒一次
MEMORY = timedelta(days=90)


class KnownPair(NamedTuple):
    """两个人此前一起被提醒过的结果。"""

    is_cleared: bool
    # 提醒时是否已说明其中有人被封禁
    is_known_banned: bool


class AltAccountRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ---- 登录设备 ----

    async def remember_device(self, fingerprint: str, user_id: int) -> set[int]:
        """记下某人使用过的设备，返回用过这台设备的所有人。"""
        await self.session.merge(
            LoginDevice(
                fingerprint=fingerprint, user_id=user_id, last_seen_at=utc_now()
            )
        )
        users = await self.session.scalars(
            select(LoginDevice.user_id).where(LoginDevice.fingerprint == fingerprint)
        )
        found = set(users)
        await self.session.commit()
        return found

    async def delete_expired(self) -> int:
        """删除太久没有出现的设备与没有处理的旧提醒，返回删除的设备记录数。"""
        before = utc_now() - MEMORY
        await self.session.execute(
            delete(AltAlert).where(
                AltAlert.created_at < before, AltAlert.is_cleared.is_(False)
            )
        )
        result = await self.session.execute(
            delete(LoginDevice).where(LoginDevice.last_seen_at < before)
        )
        await self.session.commit()
        return cast(CursorResult[Any], result).rowcount

    # ---- 提醒 ----

    async def find_known_pairs(self, user_id: int) -> dict[int, KnownPair]:
        """返回与某人一起被提醒过的其他人。"""
        me, other = aliased(AltAlertMember), aliased(AltAlertMember)
        rows = await self.session.execute(
            select(
                other.user_id,
                AltAlert.is_cleared,
                other.is_known_banned,
                me.is_known_banned,
            )
            .join(me, me.alert_id == other.alert_id)
            .join(AltAlert, AltAlert.id == other.alert_id)
            .where(me.user_id == user_id, other.user_id != user_id)
        )
        pairs: dict[int, KnownPair] = {}
        for other_id, is_cleared, *banned in rows:
            known = pairs.get(other_id, KnownPair(False, False))
            pairs[other_id] = KnownPair(
                known.is_cleared or is_cleared, known.is_known_banned or any(banned)
            )
        return pairs

    async def create_alert(self, banned_by_user: dict[int, bool]) -> int:
        """保存一次提醒列出的人及其是否被封禁，返回提醒的 ID。"""
        alert = AltAlert()
        self.session.add(alert)
        await self.session.flush()
        self.session.add_all(
            AltAlertMember(
                alert_id=alert.id, user_id=user_id, is_known_banned=is_banned
            )
            for user_id, is_banned in banned_by_user.items()
        )
        await self.session.commit()
        return alert.id

    async def get_alert(self, alert_id: int) -> tuple[AltAlert, list[int]] | None:
        """返回提醒及其列出的人；提醒已过期时返回 ``None``。"""
        alert = await self.session.get(AltAlert, alert_id)
        if alert is None:
            return None
        users = await self.session.scalars(
            select(AltAlertMember.user_id)
            .where(AltAlertMember.alert_id == alert_id)
            .order_by(AltAlertMember.user_id)
        )
        return alert, list(users)

    async def set_cleared(self, alert_id: int, is_cleared: bool) -> None:
        """设置提醒列出的人是否已确认不是小号。"""
        await self.session.execute(
            update(AltAlert)
            .where(AltAlert.id == alert_id)
            .values(is_cleared=is_cleared, created_at=utc_now())
        )
        await self.session.commit()

    # ---- 因大小号被移出的人 ----

    async def add_ban(self, user_id: int) -> None:
        """记下被移出群组的人，此后清理退群用户时保留其数据。"""
        await self.session.merge(GroupBan(user_id=user_id))
        await self.session.commit()

    async def mark_known_banned(self, user_id: int) -> None:
        """管理员已在提醒中封禁此人，同样的人不必因此再提醒一次。"""
        await self.session.execute(
            update(AltAlertMember)
            .where(AltAlertMember.user_id == user_id)
            .values(is_known_banned=True)
        )
        await self.session.commit()

    async def remove_bans(self, user_ids: Iterable[int]) -> None:
        """不再保留这些人的数据：已重新入群，或数据已经删除。"""
        await self.session.execute(
            delete(GroupBan).where(GroupBan.user_id.in_(list(user_ids)))
        )
        await self.session.commit()

    async def get_banned_ids(self) -> set[int]:
        """返回所有因大小号被移出群组的人。"""
        return set(await self.session.scalars(select(GroupBan.user_id)))
