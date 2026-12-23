"""主密钥丢失后，清空数据库中无法解密的密钥，使程序可以重新启动。

执行前请先停止 TellyMeta，并在 .env 中填写新的 ``encryption_key``。清空后需要在小程序设置中
重新填写各服务器与 AI/元数据的 API Key，并把新的 Webhook 地址更新到对应服务器。

用法示例:
    # 仅列出无法解密的密钥，不做修改
    python -m scripts.reset_secrets

    # 确认清空
    python -m scripts.reset_secrets --yes
"""

import argparse
import asyncio
import sys

from core.crypto import SecretKeyError, is_encryption_enabled
from core.database import async_engine, async_session
from repositories.secret_repo import SecretRepository


async def _reset(*, dry_run: bool) -> list[str]:
    try:
        async with async_session() as session:
            return await SecretRepository(session).reset_undecryptable(dry_run=dry_run)
    finally:
        await async_engine.dispose()


def main() -> None:
    """命令行入口"""
    parser = argparse.ArgumentParser(description="清空无法解密的密钥")
    parser.add_argument("--yes", action="store_true", help="确认清空，操作不可恢复")
    args = parser.parse_args()

    try:
        is_encryption_enabled()
    except SecretKeyError as exc:
        sys.exit(f"{exc}，未做任何修改。")

    lost = asyncio.run(_reset(dry_run=not args.yes))
    if not lost:
        print("全部密钥均可正常解密，无需重置。")
        return
    print("已清空以下密钥：" if args.yes else "以下密钥无法用当前主密钥解密：")
    for label in lost:
        print(f"  - {label}")
    if args.yes:
        print("请重新启动，然后在小程序设置中重新填写 API Key，并更新 Webhook 地址。")
    else:
        print("确认主密钥已无法找回后，加上 --yes 清空它们（不可恢复）。")


if __name__ == "__main__":
    main()
