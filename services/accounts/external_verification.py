"""注册前的外部身份验证。"""

import asyncio
import hashlib
import ipaddress
import re
import socket
import unicodedata
from urllib.parse import unquote, unquote_plus, urlparse

from httpx2 import AsyncClient, RequestError
from loguru import logger

from clients.base_client import USER_AGENT
from core.safe_expr import evaluate_safe_expression
from models.orm import ServerInstance
from services.accounts.base import AccountBase
from services.user_service import Result

_URL_PATTERN = re.compile(r"(https?)://([^/?#]+)(.*)", re.IGNORECASE | re.DOTALL)


class ExternalVerification(AccountBase):
    """向外部网站核实验证码，并保证每个验证码只能使用一次。"""

    @staticmethod
    def _is_safe_url(url: str) -> bool:
        """检查 URL 的目标地址是否安全（非内网/回环/保留地址）"""
        parsed = urlparse(url)
        hostname = parsed.hostname

        if not hostname:
            return False

        if parsed.username is not None or parsed.password is not None:
            return False

        if parsed.scheme not in ("http", "https"):
            return False

        try:
            addr_infos = socket.getaddrinfo(
                hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM
            )
        except socket.gaierror:
            return False

        if not addr_infos:
            return False

        for addr_info in addr_infos:
            ip = ipaddress.ip_address(addr_info[4][0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_reserved
                or ip.is_link_local
                or ip.is_multicast
            ):
                return False

        return True

    @staticmethod
    def _build_verification_url(prefixes: list[str], user_input: str) -> str | None:
        """由配置的验证前缀与用户输入得到待请求地址，输入不合规时返回 ``None``。

        用户可粘贴完整链接或仅填写前缀之后的部分。完整链接须与某个前缀同源，且其路径与查询串
        以完整前缀开头；前缀之后必须带有实际内容且不得包含 ``..``，否则请求会落到前缀自身或
        站点首页，在未配置解析器时仅凭 2xx 响应就会误判为验证通过。

        前缀之后只接受验证码本身：外部网站通常会忽略附加参数、片段与空白，放行它们会让同一个
        验证码改写后被当作新验证码重复使用。
        """
        candidates: list[tuple[str, str]] = []
        if parsed_input := _URL_PATTERN.fullmatch(user_input):
            scheme, host, rest = parsed_input.groups()
            for prefix in prefixes:
                parsed = _URL_PATTERN.fullmatch(prefix)
                if (
                    parsed is not None
                    and parsed[1].lower() == scheme.lower()
                    and parsed[2].lower() == host.lower()
                    and rest.startswith(parsed[3])
                ):
                    candidates.append((prefix, rest[len(parsed[3]) :]))
        elif prefixes:
            candidates.append((prefixes[0], user_input))

        for prefix, suffix in candidates:
            decoded = unquote_plus(suffix) if "?" in prefix else unquote(suffix)
            if not decoded.isprintable() or re.search(r"[@\\\s?#&;\ufffd]", decoded):
                continue
            if re.match(r"/*(\.|$)", decoded) or ".." in decoded.split("/"):
                continue
            if "?" not in prefix and "/" in decoded.strip("/"):
                # 用户主页的子页面（如 /u/名称/summary）与主页对应同一个人
                continue
            return f"{prefix}{suffix}"
        return None

    @staticmethod
    def _hash_verification_url(url: str) -> str:
        """计算验证地址的去重指纹，忽略不影响含义的写法差异。

        包括协议、大小写、转义方式、多余斜杠，以及末尾验证码的格式后缀与前导零。后两项只处理
        验证码本身，不改动管理员配置的前缀（如 ``verify.php?code=``），否则已保存的指纹会失效。
        """
        canonical = ExternalVerification._canonical_verification_url(url)
        canonical = re.sub(r"\.(json|xml|rss|atom|html?|php)(?=\??$)", "", canonical)
        canonical = re.sub(r"(?<=[/?=])0+(?=\d+\??$)", "", canonical)
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _legacy_verification_hash(url: str) -> str:
        """旧版本保存的指纹，不区分带格式后缀或前导零的写法。"""
        canonical = ExternalVerification._canonical_verification_url(url)
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _canonical_verification_url(url: str) -> str:
        path, _, query = url.partition("://")[2].partition("?")
        segments = [part for part in unquote(path).split("/") if part not in ("", ".")]
        canonical = f"{'/'.join(segments)}?{unquote_plus(query)}"
        return unicodedata.normalize("NFKC", canonical).casefold()

    async def _verify_external_user(
        self, server: ServerInstance, user_input: str
    ) -> Result:
        """向外部网站验证用户输入；通过时 ``extra_data`` 为该验证码的去重指纹。"""
        if not user_input.strip():
            return Result(False, "该服务器需要验证字符串，请输入后重试。")
        if not server.registration_external_url:
            return Result(False, "服务器配置错误：缺少外部验证链接。")

        prefixes = [
            url.strip()
            for url in server.registration_external_url.split("|")
            if url.strip()
        ]
        if not prefixes:
            return Result(False, "服务器未配置有效的验证前缀。")
        target_url = self._build_verification_url(prefixes, user_input.strip())
        if target_url is None:
            return Result(
                False,
                "验证码或链接无效。请只填写验证码本身，不要附带空格或 ?、& 等额外参数。",
            )

        # 域名解析为阻塞调用，放入线程执行
        if not await asyncio.to_thread(self._is_safe_url, target_url):
            logger.warning("外部验证被阻止，目标地址不安全: {}", target_url)
            return Result(False, "验证请求被拒绝：目标地址不允许。")

        verification_hash = self._hash_verification_url(target_url)
        if await self.server_repo.is_verification_used(
            server.id, self._legacy_verification_hash(target_url)
        ):
            return Result(False, "该验证码已被使用，无法再次注册。")
        try:
            headers = {"User-Agent": USER_AGENT}
            async with AsyncClient(
                timeout=10.0, follow_redirects=False, headers=headers
            ) as client:
                response = await client.get(target_url)

                if server.registration_external_parser:
                    context = {
                        "response": response,
                        "r": response,
                    }
                    try:
                        # 使用 AST 白名单求值器安全解析外部响应表达式
                        is_valid = evaluate_safe_expression(
                            server.registration_external_parser, context
                        )
                        if is_valid:
                            return Result(
                                True, "验证通过", extra_data=verification_hash
                            )
                        return Result(False, "验证失败 (解析未通过)。")
                    except (
                        NameError,
                        TypeError,
                        ValueError,
                        SyntaxError,
                        AttributeError,
                        LookupError,
                        ZeroDivisionError,
                        re.error,
                    ) as e:
                        logger.error("外部验证解析代码执行错误: {}", e)
                        return Result(False, "验证规则执行出错，请联系管理员。")
                else:
                    if response.is_success:
                        return Result(True, "验证通过", extra_data=verification_hash)
                    return Result(False, f"验证失败 (Status: {response.status_code})。")
        except RequestError as e:
            logger.error("外部验证错误：{}", e)
            return Result(False, "无法连接验证网站，请稍后重试。")
