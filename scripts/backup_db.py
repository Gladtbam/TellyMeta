"""立即备份数据库，适合在更新版本前执行。

用法:
    uv run python -m scripts.backup_db

备份保存在数据目录的 ``backups`` 中；设置了 ``backup_copy_dir`` 时会同时复制一份。
"""

import asyncio
import sys

from services.backup_service import BackupError, backup_database, get_copy_dir


def main() -> None:
    try:
        target = asyncio.run(backup_database(manual=True))
    except BackupError as exc:
        sys.exit(f"备份失败: {exc}")
    print(f"备份完成: {target}")
    if copy_dir := get_copy_dir():
        print(f"已复制到: {copy_dir / target.name}")


if __name__ == "__main__":
    main()
