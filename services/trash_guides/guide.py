"""TRaSH Guides 推荐配置的下载、校验与本地缓存。

数据来自 https://github.com/TRaSH-Guides/Guides （MIT 许可），始终整份读取同一个提交，
避免新旧文件混用；新版本无法识别时继续使用已有版本。
"""

import asyncio
import html
import json
import re
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import IO, Any, NamedTuple, Self

import httpx2
from fastapi import FastAPI
from loguru import logger
from pydantic import BaseModel, Field, ValidationError, model_validator

from clients.base_client import USER_AGENT
from core.config import get_data_dir, get_settings
from core.task_utils import create_background_task

_REPOSITORY = "TRaSH-Guides/Guides"
# 只跟踪这个目录的提交，其他目录是网站内容
_DATA_PATH = "docs/json"
_COMMITS_URL = f"https://api.github.com/repos/{_REPOSITORY}/commits"
_ARCHIVE_URL = f"https://codeload.github.com/{_REPOSITORY}/tar.gz"
_MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
_MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_BYTES = 50 * 1024 * 1024
_DOWNLOAD_SECONDS = 15 * 60


class GuideError(Exception):
    """指南无法下载或内容无法识别；消息可直接展示给管理员。"""


class GuideSpecification(BaseModel):
    name: str
    implementation: str
    negate: bool = False
    required: bool = False
    fields: dict[str, Any]


class GuideFormat(BaseModel):
    trash_id: str
    name: str
    includeCustomFormatWhenRenaming: bool = False
    specifications: list[GuideSpecification] = Field(min_length=1)
    trash_scores: dict[str, int] = {}

    def score(self, score_set: str | None) -> int:
        """返回指定评分集中的分数；没有单独设定时使用默认分数。"""
        default = self.trash_scores.get("default", 0)
        return self.trash_scores.get(score_set, default) if score_set else default


class GuideGroupFormat(BaseModel):
    trash_id: str
    name: str
    required: bool = False
    default: bool = False


class _ProfileFilter(BaseModel):
    include: dict[str, str] = {}


class GuideFormatGroup(BaseModel):
    trash_id: str
    name: str
    trash_description: str = ""
    default: bool = False
    custom_formats: list[GuideGroupFormat]
    quality_profiles: _ProfileFilter = _ProfileFilter()

    def applies_to(self, profile_id: str) -> bool:
        return profile_id in self.quality_profiles.include.values()


class GuideQualityItem(BaseModel):
    name: str
    allowed: bool
    items: list[str] = []


class GuideProfile(BaseModel):
    trash_id: str
    name: str
    trash_description: str = ""
    trash_score_set: str | None = None
    upgradeAllowed: bool
    cutoff: str
    minFormatScore: int
    cutoffFormatScore: int
    minUpgradeFormatScore: int
    language: str | None = None
    # 从最优到最差，与 Sonarr / Radarr 界面一致，与其 API 的顺序相反
    items: list[GuideQualityItem] = Field(min_length=1)
    formatItems: dict[str, str] = {}


class GuideProfileCategory(BaseModel):
    name: str
    profiles: dict[str, str]


class GuideQualityLimit(BaseModel):
    quality: str
    min: float
    preferred: float
    max: float


class GuideQualitySize(BaseModel):
    trash_id: str
    type: str
    qualities: list[GuideQualityLimit] = Field(min_length=1)


class AppGuide(BaseModel):
    """适用于 Sonarr 或 Radarr 的全部推荐配置。"""

    formats: dict[str, GuideFormat] = Field(min_length=1)
    groups: dict[str, GuideFormatGroup] = Field(min_length=1)
    profiles: dict[str, GuideProfile] = Field(min_length=1)
    categories: list[GuideProfileCategory]
    sizes: dict[str, GuideQualitySize] = Field(min_length=1)
    # 命名部分 → 方案 → 格式
    naming: dict[str, dict[str, str]] = Field(min_length=1)
    # 每组中的格式只能选择一个
    conflicts: list[list[str]]


class Guide(BaseModel):
    revision: str = Field(min_length=7, max_length=64)
    published_at: datetime
    sonarr: AppGuide
    radarr: AppGuide

    @model_validator(mode="after")
    def _check_references(self) -> Self:
        for app in (self.sonarr, self.radarr):
            for profile in app.profiles.values():
                if missing := set(profile.formatItems.values()) - app.formats.keys():
                    raise ValueError(f"{profile.name} 引用了不存在的格式 {missing}")
        return self

    def for_type(self, server_type: str) -> AppGuide:
        return self.sonarr if server_type == "sonarr" else self.radarr


def plain_text(description: str) -> str:
    """将指南说明中的少量 HTML 转换为纯文本。"""
    text = re.sub(r"<br\s*/?>", "\n", description)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _read_archive(file: IO[bytes]) -> dict[str, bytes]:
    """读取压缩包中的 JSON 文件；内容只进入内存，不会按包内路径写入磁盘。"""
    documents: dict[str, bytes] = {}
    total = 0
    with tarfile.open(fileobj=file, mode="r:gz") as archive:
        for member in archive:
            path = member.name.partition("/")[2]
            if not (member.isfile() and path.endswith(".json")):
                continue
            if member.size > _MAX_DOCUMENT_BYTES:
                continue
            total += member.size
            if total > _MAX_TOTAL_BYTES:
                raise GuideError("指南内容过大，已停止读取")
            content = archive.extractfile(member)
            if content is not None:
                documents[path] = content.read()
    return documents


def parse_guide(
    documents: dict[str, bytes], revision: str, published_at: datetime
) -> Guide:
    """将指南仓库中的 JSON 文件整理为统一结构。

    Raises:
        GuideError: 目录结构或字段有变化，无法识别。
    """
    try:
        paths = json.loads(documents["metadata.json"])["json_paths"]
        apps = {app: _parse_app(documents, paths[app]) for app in ("sonarr", "radarr")}
        return Guide.model_validate(
            {"revision": revision, "published_at": published_at, **apps}
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        logger.error("无法识别 TRaSH Guides {}: {}", revision[:7], exc)
        raise GuideError("指南的数据格式有变化，暂时无法使用新版本") from exc


def _parse_app(documents: dict[str, bytes], paths: dict[str, Any]) -> dict[str, Any]:
    def load(section: str) -> list[Any]:
        configured = paths[section]
        prefixes = [configured] if isinstance(configured, str) else configured
        if not all(prefix.startswith(f"{_DATA_PATH}/") for prefix in prefixes):
            # 移到别处后，版本检查会一直停在旧提交上
            raise ValueError(f"{section} 已移出 {_DATA_PATH}")
        return [
            json.loads(content)
            for path, content in sorted(documents.items())
            if any(path == p or path.startswith(f"{p.rstrip('/')}/") for p in prefixes)
        ]

    def by_id(section: str) -> dict[str, Any]:
        return {item["trash_id"]: item for item in load(section)}

    [naming] = load("naming")
    # Sonarr 的单集命名按剧集类型再分一层
    parts = {**naming, **naming.get("episodes", {})}
    parts.pop("episodes", None)
    return {
        "formats": by_id("custom_formats"),
        "groups": by_id("custom_format_groups"),
        "profiles": by_id("quality_profiles"),
        "categories": [
            item for group in load("quality_profile_groups") for item in group
        ],
        "sizes": by_id("qualities"),
        "naming": parts,
        "conflicts": [
            list(entry)
            for document in load("conflicts")
            for entry in document["custom_formats"]
        ],
    }


def _create_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx2.Timeout(15.0, read=60.0),
        proxy=get_settings().proxy or None,
        follow_redirects=True,
    )


class UnsupportedVersion(NamedTuple):
    """已发布但无法识别的指南版本，通常需要更新本程序。"""

    revision: str
    published_at: datetime
    reason: str


class GuideStore:
    """当前使用的指南；下载在后台进行，同一时间只有一个下载任务。"""

    def __init__(self) -> None:
        self.guide: Guide | None = None
        self.error = ""
        # 最近一次检查时无法识别的新版本；网络等临时问题不计入
        self.unsupported: UnsupportedVersion | None = None
        # 正在写入配置的服务器
        self.applying: set[int] = set()
        self._loaded = False
        self._task: asyncio.Task[None] | None = None

    @property
    def path(self) -> Path:
        return get_data_dir() / "trash_guides.json"

    @property
    def refreshing(self) -> bool:
        return self._task is not None and not self._task.done()

    async def load(self) -> Guide | None:
        """返回当前指南；首次使用时读取本地缓存，从未下载过则返回 ``None``。"""
        if not self._loaded:
            guide = await asyncio.to_thread(self._read_cache)
            self._loaded = True
            self.guide = self.guide or guide
        return self.guide

    def refresh(self) -> asyncio.Task[None]:
        """开始检查更新并返回任务；已在检查时返回同一个任务。结果记录在 ``error``。"""
        if self._task is None or self._task.done():
            self._task = create_background_task(self._refresh())
        return self._task

    async def _refresh(self) -> None:
        current = await self.load()
        self.unsupported = None
        try:
            async with asyncio.timeout(_DOWNLOAD_SECONDS), _create_client() as client:
                revision, published_at = await self._latest_revision(client)
                if current is None or current.revision != revision:
                    try:
                        guide = await self._download(client, revision, published_at)
                    except GuideError as exc:
                        self.unsupported = UnsupportedVersion(
                            revision, published_at, str(exc)
                        )
                        raise
                    await asyncio.to_thread(self._write_cache, guide)
                    self.guide = guide
                    logger.info("TRaSH Guides 已更新到 {}", revision[:7])
            self.error = ""
        except GuideError as exc:
            self.error = str(exc)
        except (httpx2.HTTPError, TimeoutError) as exc:
            logger.warning("下载 TRaSH Guides 失败: {!r}", exc)
            self.error = (
                "GitHub 暂时限制了访问，请稍后再试"
                if isinstance(exc, httpx2.HTTPStatusError)
                and exc.response.status_code in (403, 429)
                else "无法从 GitHub 下载指南，请检查网络，或在 .env 中设置 proxy"
            )
        except (OSError, EOFError, tarfile.TarError) as exc:
            logger.warning("读取 TRaSH Guides 失败: {!r}", exc)
            self.error = "指南下载不完整或无法保存，请重试"

    @staticmethod
    async def _latest_revision(client: httpx2.AsyncClient) -> tuple[str, datetime]:
        response = await client.get(
            _COMMITS_URL, params={"path": _DATA_PATH, "per_page": 1}
        )
        response.raise_for_status()
        try:
            [latest] = response.json()
            published_at = latest["commit"]["committer"]["date"]
            return latest["sha"], datetime.fromisoformat(published_at)
        except (KeyError, TypeError, ValueError) as exc:
            raise GuideError("GitHub 返回了无法识别的内容，请稍后再试") from exc

    @staticmethod
    async def _download(
        client: httpx2.AsyncClient, revision: str, published_at: datetime
    ) -> Guide:
        with tempfile.TemporaryFile() as file:
            async with client.stream("GET", f"{_ARCHIVE_URL}/{revision}") as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    file.write(chunk)
                    if file.tell() > _MAX_ARCHIVE_BYTES:
                        raise GuideError("指南内容过大，已停止下载")
            file.seek(0)
            documents = await asyncio.to_thread(_read_archive, file)
        return await asyncio.to_thread(parse_guide, documents, revision, published_at)

    def _read_cache(self) -> Guide | None:
        try:
            return Guide.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValidationError) as exc:
            logger.warning("本地的 TRaSH Guides 无法读取，需要重新下载: {!r}", exc)
            return None

    def _write_cache(self, guide: Guide) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(guide.model_dump_json(), encoding="utf-8")
        temporary.replace(self.path)


def get_guide_store(app: FastAPI) -> GuideStore:
    """返回应用共用的指南；首次使用时创建。"""
    store: GuideStore | None = getattr(app.state, "trash_guides", None)
    if store is None:
        store = app.state.trash_guides = GuideStore()
    return store
