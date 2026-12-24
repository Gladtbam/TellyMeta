import os
import sys
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _uses_system_dirs() -> bool:
    """以 root 运行或位于容器中时，使用 /var/lib 与 /var/log 下的目录"""
    return bool(os.environ.get("TELLYMETA_SYSTEM_DIRS")) or (
        hasattr(os, "geteuid") and os.geteuid() == 0
    )


def _prefer_system_dir(personal: Path) -> bool:
    """判断使用系统目录还是用户目录。

    早期镜像以 ``user:`` 指定的普通用户运行时使用用户目录，其中已有数据时继续沿用，
    否则更新后会打开一个空数据库。
    """
    if not _uses_system_dirs():
        return False
    return os.geteuid() == 0 or not personal.exists()


def get_data_dir() -> Path:
    """获取数据目录（优先使用配置项，否则按操作系统标准路径解析）"""
    configured = (get_settings().data_dir or "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        )
        return base / "TellyMeta" / "data"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TellyMeta"
    if configured := os.environ.get("XDG_DATA_HOME"):
        return Path(configured) / "tellymeta"
    system = Path("/var/lib/tellymeta")
    personal = Path.home() / ".local" / "share" / "tellymeta"
    return system if _prefer_system_dir(personal) else personal


def get_logs_dir() -> Path:
    """获取日志目录（优先使用配置项，否则按操作系统标准路径解析）"""
    configured = (get_settings().log_dir or "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        )
        return base / "TellyMeta" / "logs"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "TellyMeta"
    if configured := os.environ.get("XDG_STATE_HOME"):
        return Path(configured) / "tellymeta" / "logs"
    system = Path("/var/log/tellymeta")
    personal = Path.home() / ".local" / "state" / "tellymeta" / "logs"
    return system if _prefer_system_dir(personal) else personal


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    log_level: str = "INFO"
    timezone: str = "Asia/Shanghai"
    listen_host: str = "0.0.0.0"
    port: int = 5080
    proxy: str = ""
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    telegram_bot_token: str = ""
    telegram_bot_name: str = ""
    telegram_chat_id: int = 0
    telegram_webapp_url: str = ""
    database_url: str = ""
    encryption_key: str = ""
    data_dir: str = ""
    backup_copy_dir: str = ""  # 每次备份额外复制到的目录，应位于另一块磁盘
    log_dir: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


genre_mapping = {
    10759: "动作冒险",
    16: "动画",
    35: "喜剧",
    80: "犯罪",
    99: "纪录",
    18: "剧情",
    10751: "家庭",
    10762: "儿童",
    9648: "悬疑",
    10763: "新闻",
    10764: "真人秀",
    10765: "Sci-Fi & Fantasy",
    10766: "肥皂剧",
    10767: "脱口秀",
    10768: "War & Politics",
    37: "西部",
    28: "动作",
    12: "冒险",
    14: "奇幻",
    36: "历史",
    27: "恐怖",
    10402: "音乐",
    10749: "爱情",
    878: "科幻",
    10770: "电视电影",
    53: "惊悚",
    10752: "战争",
    "Action & Adventure": "动作冒险",
    "Action": "动作",
    "Adventure": "冒险",
    "Animation": "动画",
    "Anime": "动漫",
    "Awards Show": "颁奖典礼",
    "Children": "儿童",
    "Comedy": "喜剧",
    "Crime": "犯罪",
    "Documentary": "纪录片",
    "Drama": "剧情",
    "Family": "家庭",
    "Kids": "儿童",
    "Mystery": "悬疑",
    "News": "新闻",
    "Reality": "真人秀",
    "Sci-Fi & Fantasy": "科幻奇幻",
    "Sci-Fi": "科幻",
    "Fantasy": "奇幻",
    "Soap": "肥皂剧",
    "Talk": "脱口秀",
    "War & Politics": "战争与政治",
    "Western": "西部",
    "Horror": "恐怖",
    "Romance": "爱情",
    "History": "历史",
    "Music": "音乐",
    "Thriller": "惊悚",
}
