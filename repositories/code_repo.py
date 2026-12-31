import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import ActiveCode
from models.schemas import MAX_CODE_EXPIRY_DAYS


class CodeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self, code_type: str, expires: int | None, server_id: int
    ) -> ActiveCode:
        """创建激活码
        Args:
            code_type (str): 激活码类型，'signup' 或 'renew'
            expires (int | None): 激活码过期时间，单位为天。如果为None，则表示永不过期
        Returns:
            ActiveCode: 返回创建的激活码对象
        """
        new_code = await self.add(code_type, expires, server_id)
        await self.session.commit()
        await self.session.refresh(new_code)
        return new_code

    async def add(
        self, code_type: str, expires: int | None, server_id: int
    ) -> ActiveCode:
        """在当前事务中创建激活码，由调用方提交；参数与 :meth:`create` 相同。"""
        raw = secrets.token_urlsafe(12)
        code = "-".join([raw[i : i + 4] for i in range(0, len(raw), 4)])
        if expires is None:
            expires_at = datetime(2099, 12, 31, tzinfo=UTC)
        else:
            expires_at = utc_now() + timedelta(days=min(expires, MAX_CODE_EXPIRY_DAYS))

        new_code = ActiveCode(
            code=code, type=code_type, expires_at=expires_at, server_id=server_id
        )
        self.session.add(new_code)
        await self.session.flush()
        return new_code

    async def try_claim(self, code_str: str) -> ActiveCode | None:
        """原子抢占未过期且未使用的激活码。

        通过条件 UPDATE 保证并发提交同一激活码时至多一人成功。

        Args:
            code_str (str): 激活码字符串

        Returns:
            ActiveCode | None: 抢占成功返回激活码对象，否则返回 None
        """
        now = utc_now()
        stmt = (
            update(ActiveCode)
            .where(
                ActiveCode.code == code_str,
                ActiveCode.used_at.is_(None),
                ActiveCode.expires_at >= now,
            )
            .values(used_at=now)
            .returning(ActiveCode)
        )
        result = await self.session.execute(stmt)
        claimed = result.scalar_one_or_none()
        await self.session.commit()
        return claimed

    async def release_claim(self, code_id: int, expected_used_at: datetime) -> None:
        """释放因兑换未完成而抢占的激活码，恢复为未使用状态。

        Args:
            code_id (int): 激活码记录 ID
            expected_used_at (datetime): 本次抢占写入的 used_at 时间戳
        """
        stmt = (
            update(ActiveCode)
            .where(
                ActiveCode.id == code_id,
                ActiveCode.used_at == expected_used_at,
            )
            .values(used_at=None)
        )
        await self.session.execute(stmt)
        await self.session.commit()
