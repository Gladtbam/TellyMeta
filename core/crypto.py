"""数据库内密钥字段（API Key、Webhook Token 等）的加密存储。

主密钥来自环境变量 ``encryption_key``，不进入数据库与代码仓库。密文以 ``enc:v1:`` 开头，
没有该前缀的值视为尚未加密的明文，因此未配置主密钥的部署可以照常运行，配置后再加密。
"""

import hashlib
import hmac
from functools import lru_cache
from typing import override

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import Text
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from core.config import get_settings

_CIPHERTEXT_PREFIX = "enc:v1:"


class SecretKeyError(RuntimeError):
    """主密钥缺失、格式错误，或与已有密文不匹配。"""


@lru_cache
def _load_keys() -> tuple[Fernet, ...]:
    """解析主密钥；以逗号分隔多个时，第一个用于加密，其余仅用于解密更换前的数据。

    Raises:
        SecretKeyError: 任一主密钥格式错误。
    """
    keys = [key.strip() for key in get_settings().encryption_key.split(",")]
    try:
        return tuple(Fernet(key) for key in keys if key)
    except ValueError as exc:
        raise SecretKeyError(
            "encryption_key 格式错误，应为 32 字节随机数的 URL 安全 Base64 编码"
        ) from exc


def is_encryption_enabled() -> bool:
    """是否已配置主密钥。"""
    return bool(_load_keys())


def is_encrypted(value: str) -> bool:
    """判断数据库中的原始值是否为密文。"""
    return value.startswith(_CIPHERTEXT_PREFIX)


def encrypt_secret(value: str) -> str:
    """使用当前主密钥加密；空值或未配置主密钥时原样返回。"""
    keys = _load_keys()
    if not value or not keys:
        return value
    return _CIPHERTEXT_PREFIX + keys[0].encrypt(value.encode()).decode()


def decrypt_secret(value: str) -> str:
    """解密数据库中的原始值，明文原样返回。

    Raises:
        SecretKeyError: 未配置主密钥，或没有主密钥能解开该密文。
    """
    if not is_encrypted(value):
        return value
    keys = _load_keys()
    if not keys:
        raise SecretKeyError("数据库中的密钥已加密，但未设置 encryption_key")
    try:
        token = value.removeprefix(_CIPHERTEXT_PREFIX)
        return MultiFernet(keys).decrypt(token).decode()
    except InvalidToken as exc:
        raise SecretKeyError(
            "encryption_key 与加密数据库所用的主密钥不一致，无法解密"
        ) from exc


def uses_current_key(value: str) -> bool:
    """判断原始值是否已由当前主密钥加密，``False`` 表示仍是明文或使用了更换前的主密钥。"""
    if not is_encrypted(value):
        return False
    try:
        _load_keys()[0].decrypt(value.removeprefix(_CIPHERTEXT_PREFIX))
    except IndexError, InvalidToken:
        return False
    return True


def hash_token(token: str) -> str:
    """计算高熵随机令牌的查找哈希，使校验令牌时无需解密。"""
    return hashlib.sha256(token.encode()).hexdigest()


def fingerprint(purpose: str, value: str) -> str:
    """计算标识的指纹，用于判断两次出现的是否相同，而不保存标识本身。

    以 Bot 令牌为密钥：令牌不在数据库中，只拿到数据库的人无法用猜测的标识逐个比对。
    更换令牌后，之前的指纹不再匹配。
    """
    key = f"{purpose}:{get_settings().telegram_bot_token}"
    return hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()


class EncryptedText(TypeDecorator[str]):
    """写入时加密、读取时解密的文本列。

    同一明文每次加密结果不同，因此不能用于等值查询；需要查找时应另存哈希列。
    """

    impl = Text
    cache_ok = True

    @override
    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else encrypt_secret(value)

    @override
    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else decrypt_secret(value)
