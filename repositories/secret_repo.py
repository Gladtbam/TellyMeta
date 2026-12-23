import secrets
from dataclasses import dataclass

from sqlalchemy import ColumnElement, Text, literal, select, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.crypto import (
    SecretKeyError,
    decrypt_secret,
    encrypt_secret,
    hash_token,
    is_encrypted,
    is_encryption_enabled,
    uses_current_key,
)
from models.orm import BotConfiguration, ServerInstance
from repositories.config_repo import ConfigRepository


@dataclass(slots=True, frozen=True)
class StoredSecret:
    """数据库中一项密钥的原始值（可能是密文）及其位置。"""

    label: str
    raw: str
    model: type[ServerInstance | BotConfiguration]
    row: ColumnElement[bool]
    column: str


class SecretRepository:
    """直接读写密钥字段的原始值，不经过自动加解密。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_all(self) -> list[StoredSecret]:
        """读取全部非空密钥的原始值。"""
        found: list[StoredSecret] = []
        servers = await self.session.execute(
            select(
                ServerInstance.id,
                ServerInstance.name,
                type_coerce(ServerInstance.api_key, Text).label("api_key"),
                type_coerce(ServerInstance.webhook_token, Text).label("webhook_token"),
            )
        )
        for server in servers.mappings():
            for column, name in (
                ("api_key", "API Key"),
                ("webhook_token", "Webhook Token"),
            ):
                if server[column]:
                    found.append(
                        StoredSecret(
                            label=f"服务器「{server['name']}」的 {name}",
                            raw=server[column],
                            model=ServerInstance,
                            row=ServerInstance.id == server["id"],
                            column=column,
                        )
                    )

        configs = await self.session.execute(
            select(BotConfiguration.key, BotConfiguration.value).where(
                BotConfiguration.key.in_(ConfigRepository.SECRET_KEYS)
            )
        )
        found.extend(
            StoredSecret(
                label=ConfigRepository.SECRET_KEYS[key],
                raw=value,
                model=BotConfiguration,
                row=BotConfiguration.key == key,
                column="value",
            )
            for key, value in configs.tuples()
            if value
        )
        return found

    async def _write(self, secret: StoredSecret, raw: str, **extra: str) -> None:
        await self.session.execute(
            update(secret.model)
            .where(secret.row)
            .values({secret.column: literal(raw, Text), **extra})
            .execution_options(synchronize_session=False)
        )

    async def protect_all(self) -> tuple[int, int]:
        """校验全部密钥均可解密，并将未使用当前主密钥加密的项重新加密。

        Returns:
            由明文加密的项数，以及由旧主密钥改用当前主密钥的项数。

        Raises:
            SecretKeyError: 主密钥无效或无法解开已有密文，此时不修改任何数据。
        """
        stored = [(item, decrypt_secret(item.raw)) for item in await self.get_all()]
        if not is_encryption_enabled():
            return 0, 0

        encrypted = rotated = 0
        for item, plaintext in stored:
            if uses_current_key(item.raw):
                continue
            await self._write(item, encrypt_secret(plaintext))
            if is_encrypted(item.raw):
                rotated += 1
            else:
                encrypted += 1
        if encrypted or rotated:
            # 与密文同一事务写入：清理旧值前若进程中断，下次启动仍会继续
            await ConfigRepository(self.session).set_settings(
                ConfigRepository.KEY_SECRET_PURGE_PENDING, "true"
            )
        await self.session.commit()
        return encrypted, rotated

    async def reset_undecryptable(self, *, dry_run: bool) -> list[str]:
        """清空无法解密的密钥，并为受影响的服务器重新生成 Webhook Token。

        Args:
            dry_run: 为 ``True`` 时只返回受影响的项，不修改数据。

        Returns:
            无法解密的密钥名称。
        """
        lost: list[str] = []
        for item in await self.get_all():
            try:
                decrypt_secret(item.raw)
                continue
            except SecretKeyError:
                lost.append(item.label)
            if dry_run:
                continue
            if item.column == "webhook_token":
                token = secrets.token_urlsafe(32)
                await self._write(
                    item, encrypt_secret(token), webhook_token_hash=hash_token(token)
                )
            else:
                await self._write(item, "")
        await self.session.commit()
        return lost
