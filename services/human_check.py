"""真人验证：由 Cloudflare Turnstile 判断打开小程序的是真人还是脚本。

只校验 Telegram 身份挡不住真人账号运行的脚本，它们不打开页面也能取得登录凭据并直接调用接口。
"""

from dataclasses import dataclass

from httpx2 import HTTPError
from loguru import logger

from clients.turnstile_client import verify_turnstile
from models.orm import RegistrationMode
from repositories.config_repo import ConfigRepository

# 不花积分也不需要邀请码就能注册的方式，名额容易被脚本抢走
_FREE_MODES = frozenset(
    {RegistrationMode.OPEN, RegistrationMode.COUNT, RegistrationMode.TIME}
)
_SECRET_ERRORS = frozenset({"missing-input-secret", "invalid-input-secret"})
_MAX_KEY_LENGTH = 200


@dataclass(frozen=True, slots=True)
class HumanCheck:
    """已启用的真人验证。"""

    site_key: str
    secret_key: str

    @classmethod
    def load(cls) -> HumanCheck | None:
        """读取当前的设置；两个密钥没有都填写时返回 ``None``。"""
        config = ConfigRepository.get_human_check_config()
        site_key = config["turnstile_site_key"]
        secret_key = config["turnstile_secret_key"]
        return cls(site_key, secret_key) if site_key and secret_key else None

    @classmethod
    def for_signup(cls, mode: str) -> HumanCheck | None:
        """返回以该方式注册时需要的真人验证；花积分或凭邀请码注册的不需要。"""
        return cls.load() if mode in _FREE_MODES else None

    async def find_refusal(self, token: str) -> str | None:
        """核验页面上取得的令牌，返回未通过的原因；令牌只能使用一次。"""
        if not token:
            return "请先完成真人验证。"
        try:
            problems = await verify_turnstile(self.secret_key, token)
        except (HTTPError, ValueError) as exc:
            logger.error("无法核验 Turnstile 令牌: {}", exc)
            return "暂时无法核验真人验证的结果，请稍后重试。"
        if not problems:
            return None
        if _SECRET_ERRORS.intersection(problems):
            logger.error("Turnstile 密钥已失效，没有人能通过真人验证，请重新填写。")
            return "真人验证的设置有误，请联系管理员。"
        logger.info("真人验证未通过: {}", ", ".join(problems))
        return "真人验证没有通过或已过期，请重新验证。"


async def find_key_problem(site_key: str, secret_key: str, token: str) -> str | None:
    """用管理员刚完成的一次验证检查两个密钥，返回不能使用的原因。

    填错密钥或域名会让所有人都无法通过，因此只有实际通过一次才能启用。
    """
    if not site_key or not secret_key:
        return "请填写站点密钥和密钥"
    if not (site_key + secret_key).isascii() or " " in site_key + secret_key:
        return "密钥含有空格、中文或全角字符，请重新复制"
    if max(len(site_key), len(secret_key)) > _MAX_KEY_LENGTH:
        return "密钥过长，请重新复制"
    if not token:
        return "请先完成一次真人验证"
    try:
        problems = await verify_turnstile(secret_key, token)
    except (HTTPError, ValueError) as exc:
        logger.warning("检查 Turnstile 密钥时无法连接 Cloudflare: {}", exc)
        return "服务器无法连接 Cloudflare，请检查网络后重试"
    if _SECRET_ERRORS.intersection(problems):
        return "密钥（Secret Key）不正确，请重新复制"
    if problems:
        return "两个密钥不是同一组，或验证已过期，请重新验证"
    return None
