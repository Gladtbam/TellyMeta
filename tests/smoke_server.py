"""以模拟的 Telegram 连接运行完整程序：``python -m tests.smoke_server``。

除 Telegram 外与正式启动完全相同（数据库迁移、定时任务、HTTP 服务），
供启停测试与镜像检查使用，不需要真实的 Bot Token。
"""

import runpy
from pathlib import Path

import bootstrap.lifespan
from tests.support import FakeTelegram

if __name__ == "__main__":
    bootstrap.lifespan.TelethonClientWarper = FakeTelegram  # type: ignore[assignment,misc]
    entry_point = Path(__file__).resolve().parent.parent / "main.py"
    runpy.run_path(str(entry_point), run_name="__main__")
