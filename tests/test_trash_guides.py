"""TRaSH Guides 同步：指南下载、差异计算、确认写入、恢复与每日检查。"""

import copy
import io
import json
import tarfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.database import async_session
from models.orm import ServerInstance
from repositories.config_repo import ConfigRepository
from services.notification_renderer import (
    NotificationRenderer,
    TrashGuidesRecoveredPayload,
    TrashGuidesUnsupportedPayload,
    TrashGuidesUpdatePayload,
)
from services.trash_guides import GuideStore, check_for_updates, get_guide_store
from services.trash_guides import guide as guide_module
from services.trash_guides import service as service_module
from tests.fake_arr import FakeArrServer
from tests.support import AppEnv, login

ADMIN, MEMBER = 1, 9

HD, UHD = "profile-hd", "profile-uhd"
type Documents = dict[str, Any]


def _format(trash_id: str, name: str, value: str = "x", **scores: int) -> Any:
    return {
        "trash_id": trash_id,
        "name": name,
        "includeCustomFormatWhenRenaming": False,
        "trash_scores": scores,
        "specifications": [
            {
                "name": name,
                "implementation": "ReleaseTitleSpecification",
                "negate": False,
                "required": True,
                "fields": {"value": value},
            }
        ],
    }


def _profile(trash_id: str, name: str, formats: dict[str, str], **fields: Any) -> Any:
    return {
        "trash_id": trash_id,
        "name": name,
        "trash_description": "推荐<br>高清 &amp; 流媒体",
        "upgradeAllowed": True,
        "cutoff": "Bluray|WEB-1080p",
        "minFormatScore": 0,
        "cutoffFormatScore": 10000,
        "minUpgradeFormatScore": 1,
        # 从最优到最差
        "items": [
            {
                "name": "Bluray|WEB-1080p",
                "allowed": True,
                "items": ["Bluray-1080p", "WEBRip-1080p", "WEBDL-1080p"],
            },
            {"name": "Bluray-720p", "allowed": True},
            {"name": "Unknown", "allowed": False},
        ],
        "formatItems": formats,
        **fields,
    }


def _app_documents(app: str) -> Documents:
    root = f"docs/json/{app}"
    naming: Any = {
        "folder": {"default": "{Movie}", "emby": "{Movie} [tmdb]"},
        "file": {"standard": "{Movie}.std", "emby": "{Movie}.emby"},
    }
    if app == "sonarr":
        naming = {
            "season": {"default": "Season {season:00}"},
            "series": {"default": "{Series}", "emby": "{Series} [tvdb]"},
            "episodes": {
                "standard": {"default": "{Series} S{season}"},
                "daily": {"default": "{Series} {Air-Date}"},
                "anime": {"default": "{Series} {absolute}"},
            },
        }
    return {
        f"{root}/cf/tier.json": _format("cf-tier", "Tier 1", default=100, sqp=250),
        f"{root}/cf/lq.json": _format("cf-lq", "LQ", default=-10000),
        f"{root}/cf/scene.json": _format("cf-scene", "Scene", default=-50),
        f"{root}/cf/hdr.json": _format("cf-hdr", "HDR", default=500),
        f"{root}/cf/dv.json": _format("cf-dv", "DV", default=600),
        f"{root}/cf-groups/unwanted.json": {
            "trash_id": "group-unwanted",
            "name": "Unwanted",
            "default": "true",
            "custom_formats": [
                {"trash_id": "cf-lq", "name": "LQ", "required": True},
                {"trash_id": "cf-scene", "name": "Scene", "required": False},
            ],
            "quality_profiles": {"include": {"HD": HD, "UHD": UHD}},
        },
        f"{root}/cf-groups/hdr.json": {
            "trash_id": "group-hdr",
            "name": "HDR",
            "custom_formats": [
                {
                    "trash_id": "cf-hdr",
                    "name": "HDR",
                    "required": False,
                    "default": True,
                },
                {"trash_id": "cf-dv", "name": "DV", "required": False},
            ],
            "quality_profiles": {"include": {"UHD": UHD}},
        },
        f"{root}/quality-profiles/hd.json": _profile(HD, "HD", {"Tier 1": "cf-tier"}),
        f"{root}/quality-profiles/uhd.json": _profile(
            UHD, "UHD", {"Tier 1": "cf-tier"}, trash_score_set="sqp"
        ),
        f"{root}/quality-profile-groups/groups.json": [
            {"name": "Standard", "profiles": {"hd": HD, "uhd": UHD}},
        ],
        f"{root}/quality-size/main.json": {
            "trash_id": "size-main",
            "type": "main",
            "qualities": [
                {"quality": "HDTV-720p", "min": 17.1, "preferred": 1999, "max": 2000},
                {"quality": "Bluray-1080p", "min": 50, "preferred": 90, "max": 100},
            ],
        },
        f"{root}/naming/naming.json": naming,
        f"{root}/conflicts.json": {
            "custom_formats": [{"cf-hdr": {"name": "HDR"}, "cf-dv": {"name": "DV"}}]
        },
    }


def _documents() -> Documents:
    paths = {
        app: {
            "custom_formats": [f"docs/json/{app}/cf"],
            "custom_format_groups": [f"docs/json/{app}/cf-groups"],
            "quality_profiles": [f"docs/json/{app}/quality-profiles"],
            "quality_profile_groups": [f"docs/json/{app}/quality-profile-groups"],
            "qualities": [f"docs/json/{app}/quality-size"],
            "naming": [f"docs/json/{app}/naming"],
            "conflicts": [f"docs/json/{app}/conflicts.json"],
        }
        for app in ("radarr", "sonarr")
    }
    return {
        "metadata.json": {"json_paths": paths},
        "README.json": {"unrelated": True},
        **_app_documents("radarr"),
        **_app_documents("sonarr"),
    }


def _moved_documents() -> Documents:
    """数据目录整体改名，并同步更新了 metadata.json。"""
    documents = _documents()
    moved = json.loads(json.dumps(documents).replace("docs/json/", "guides/json/"))
    return dict.fromkeys(documents) | moved


class FakeGitHub:
    """只提供最新提交与压缩包下载。"""

    def __init__(self) -> None:
        self.documents = _documents()
        self.version = 1
        self.downloads = 0
        self.status = 200
        self.archive: bytes | None = None

    @property
    def revision(self) -> str:
        return f"{self.version:040d}"

    def publish(self, changes: Documents) -> None:
        """发布新版本；值为 ``None`` 表示删除文件。"""
        self.documents |= changes
        self.documents = {k: v for k, v in self.documents.items() if v is not None}
        self.version += 1

    def pack(self) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for path, document in self.documents.items():
                content = (
                    document
                    if isinstance(document, bytes)
                    else json.dumps(document).encode()
                )
                info = tarfile.TarInfo(f"Guides-{self.revision}/{path}")
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.status != 200:
            return httpx2.Response(self.status)
        if request.url.host == "api.github.com":
            date = f"2026-12-{self.version:02d}T08:00:00Z"
            return httpx2.Response(
                200,
                json=[{"sha": self.revision, "commit": {"committer": {"date": date}}}],
            )
        assert request.url.path.endswith(self.revision)
        self.downloads += 1
        return httpx2.Response(200, content=self.archive or self.pack())


class Sync:
    """一台模拟的 Sonarr / Radarr，加上管理员对同步接口的操作。"""

    def __init__(
        self, env: AppEnv, http: httpx2.AsyncClient, github: FakeGitHub
    ) -> None:
        self.env = env
        self.http = http
        self.github = github
        self.servers: dict[int, FakeArrServer] = {}

    @property
    def store(self) -> GuideStore:
        return get_guide_store(self.env.app)

    async def add_server(self, kind: str = "radarr") -> tuple[int, FakeArrServer]:
        fake = FakeArrServer(kind)
        server_id = await self.env.add_server(
            name=f"{kind}{len(self.servers)}", server_type=kind, url="http://arr.test"
        )
        client_type = RadarrClient if kind == "radarr" else SonarrClient
        client = client_type(
            httpx2.AsyncClient(
                base_url="http://arr.test", transport=httpx2.MockTransport(fake.handle)
            ),
            "key",
        )
        getattr(self.env.app.state, f"{kind}_clients")[server_id] = client
        self.servers[server_id] = fake
        return server_id, fake

    async def call(
        self, method: str, path: str, body: Any = None, user_id: int = ADMIN
    ) -> httpx2.Response:
        return await self.http.request(
            method, f"/api/settings{path}", headers=login(user_id), json=body
        )

    async def ok(self, method: str, path: str, body: Any = None) -> Any:
        response = await self.call(method, path, body)
        assert response.status_code == 200, response.text
        return response.json()

    async def save(self, server_id: int, **settings: Any) -> None:
        await self.ok("PUT", f"/servers/{server_id}/trash", settings)

    async def preview(self, server_id: int) -> Any:
        return await self.ok("POST", f"/servers/{server_id}/trash/preview")

    async def changes(self, server_id: int) -> dict[str, tuple[str, str, str]]:
        """返回 ``{名称: (动作, 原值, 新值)}``；评分的名称带有“评分：”前缀。"""
        preview = await self.preview(server_id)
        return {
            ("评分：" if group["section"] == "scores" else "") + item["name"]: (
                item["action"],
                item["before"],
                item["after"],
            )
            for group in preview["groups"]
            for item in group["changes"]
        }

    async def apply(self, server_id: int, fingerprint: str = "") -> httpx2.Response:
        fingerprint = fingerprint or (await self.preview(server_id))["fingerprint"]
        return await self.call(
            "POST", f"/servers/{server_id}/trash/apply", {"fingerprint": fingerprint}
        )

    async def apply_ok(self, server_id: int) -> str:
        response = await self.apply(server_id)
        assert response.status_code == 200, response.text
        return response.json()["message"]

    async def update_guide(self, changes: Documents) -> None:
        self.github.publish(changes)
        await self.store.refresh()
        assert self.store.error == ""


@pytest.fixture
async def sync(
    env: AppEnv,
    api: httpx2.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Sync]:
    github = FakeGitHub()
    monkeypatch.setattr(guide_module, "get_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(
        guide_module,
        "_create_client",
        lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(github.handle)),
    )
    result = Sync(env, api, github)
    await result.store.refresh()
    yield result


def _choose(profile_id: int, guide_id: str = HD, **fields: Any) -> dict[str, Any]:
    return {"profile_id": profile_id, "guide_id": guide_id, **fields}


RADARR = "docs/json/radarr"


# --- 指南下载 ---


async def test_guide_is_downloaded_once_and_survives_restart(sync: Sync) -> None:
    assert sync.github.downloads == 1
    await sync.store.refresh()
    assert sync.github.downloads == 1

    restarted = GuideStore()
    guide = await restarted.load()
    assert guide is not None
    assert guide.revision == sync.github.revision
    assert guide == sync.store.guide


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({f"{RADARR}/cf/lq.json": b"{broken"}, id="文件损坏"),
        pytest.param({f"{RADARR}/cf/tier.json": None}, id="质量配置引用的格式不存在"),
        pytest.param({f"{RADARR}/naming/naming.json": None}, id="整类文件消失"),
        pytest.param({"metadata.json": {"paths": {}}}, id="目录结构变化"),
        pytest.param(_moved_documents(), id="数据移到其他目录"),
        pytest.param({f"{RADARR}/cf/new.json": {"trash_id": "cf-new"}}, id="字段变化"),
    ],
)
async def test_unusable_guide_version_keeps_the_previous_one(
    sync: Sync, changes: Documents
) -> None:
    before = sync.store.guide
    sync.github.publish(changes)
    await sync.store.refresh()

    assert sync.store.guide is before
    assert "格式有变化" in sync.store.error
    cached = await GuideStore().load()
    assert cached is not None
    assert cached.revision == f"{1:040d}"


async def test_download_problems_are_explained(sync: Sync) -> None:
    sync.github.version = 2
    sync.github.status = 403
    await sync.store.refresh()
    assert "限制了访问" in sync.store.error

    sync.github.status = 200
    sync.github.archive = sync.github.pack()[:200]
    await sync.store.refresh()
    assert "下载不完整" in sync.store.error

    sync.github.archive = None
    await sync.store.refresh()
    assert sync.store.error == ""
    assert sync.store.guide is not None
    assert sync.store.guide.revision == sync.github.revision


async def test_archive_paths_are_never_written_to_disk(
    sync: Sync, tmp_path: Path
) -> None:
    await sync.update_guide({"../../../../escaped.json": {"evil": True}})
    assert not list(tmp_path.parent.rglob("escaped.json"))


# --- 选择性同步 ---


async def test_nothing_is_selected_by_default(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_profile("HD-1080p")
    before = arr.snapshot()

    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert not any(page["settings"].values())
    assert [item["name"] for item in page["server"]["profiles"]] == ["HD-1080p"]
    assert page["guide"]["revision"] == sync.github.revision
    assert page["options"]["profiles"][0]["description"] == "推荐\n高清 & 流媒体"

    assert await sync.changes(server_id) == {}
    assert "没有需要写入" in await sync.apply_ok(server_id)
    assert arr.snapshot() == before
    assert arr.writes == []


async def test_only_the_selected_parts_are_touched(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_profile("HD-1080p")
    before = arr.snapshot()

    await sync.save(server_id, naming={"folder": "emby"})
    assert await sync.changes(server_id) == {
        "电影文件夹": ("update", "{Movie Title} ({Release Year})", "{Movie} [tmdb]")
    }
    await sync.apply_ok(server_id)
    assert arr.naming["movieFolderFormat"] == "{Movie} [tmdb]"
    assert arr.naming["standardMovieFormat"] == "{Movie Title}"
    assert arr.naming["renameMovies"] is False
    assert arr.snapshot()[:3] == before[:3]

    await sync.save(server_id, quality_size="size-main")
    naming = copy.deepcopy(arr.naming)
    await sync.apply_ok(server_id)
    assert arr.naming == naming
    assert arr.snapshot()[:2] == before[:2]
    assert arr.writes == ["PUT config/naming/1", "PUT qualitydefinition/update"]


async def test_file_naming_turns_on_renaming(sync: Sync) -> None:
    server_id, arr = await sync.add_server("sonarr")
    await sync.save(server_id, naming={"daily": "default", "season": "default"})
    assert await sync.changes(server_id) == {
        "导入时重命名文件": ("update", "关闭", "开启"),
        "日播剧集": ("update", "{Series Title}", "{Series} {Air-Date}"),
        "季文件夹": ("update", "Season {season}", "Season {season:00}"),
    }
    await sync.apply_ok(server_id)
    assert arr.naming["renameEpisodes"] is True
    assert arr.naming["standardEpisodeFormat"] == "{Series Title}"


@pytest.mark.parametrize("limit", [2000, None])
async def test_sizes_at_the_limit_mean_unlimited(sync: Sync, limit: int | None) -> None:
    server_id, arr = await sync.add_server()
    arr.max_size = limit  # 旧版服务器没有查询上限的接口
    await sync.save(server_id, quality_size="size-main")
    assert await sync.changes(server_id) == {
        "HDTV-720p": (
            "update",
            "最小 0 · 首选 95 · 最大 100",
            "最小 17.1 · 首选 不限 · 最大 不限",
        ),
        "Bluray-1080p": (
            "update",
            "最小 0 · 首选 95 · 最大 100",
            "最小 50 · 首选 90 · 最大 100",
        ),
    }
    await sync.apply_ok(server_id)
    sizes = {item["title"]: item for item in arr.definitions}
    assert sizes["HDTV-720p"]["maxSize"] is None
    assert sizes["Bluray-1080p"]["preferredSize"] == 90
    assert sizes["DVD"]["maxSize"] == 100
    assert await sync.changes(server_id) == {}


# --- 对照服务器的当前状态 ---


async def test_page_shows_what_the_server_has_now(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_format("我的格式")
    arr.add_format("LQ")
    profile_id = arr.add_profile("HD-1080p", minFormatScore=5)
    arr.profiles[profile_id]["formatItems"][0]["score"] = 77
    arr.definitions[0] |= {"minSize": 3, "preferredSize": None, "maxSize": None}

    async def server() -> Any:
        return (await sync.ok("GET", f"/servers/{server_id}/trash"))["server"]

    state = await server()
    assert state["formats"] == [
        {"name": "LQ", "format_id": "cf-lq"},
        {"name": "我的格式", "format_id": None},
    ]
    assert state["profiles"] == [
        {
            "id": profile_id,
            "name": "HD-1080p",
            "qualities": ["WEB 1080p", "HDTV-1080p"],
            "cutoff": "HDTV-1080p",
            "upgrade_allowed": False,
            "min_format_score": 5,
            "cutoff_format_score": 0,
            "min_upgrade_format_score": 1,
            "language": "Any",
            "scores": {"我的格式": 77},
            "synced_formats": [],
        }
    ]
    assert state["sizes"]["Unknown"] == {"min": 3, "preferred": None, "max": None}
    assert state["sizes"]["SDTV"] == {"min": 0, "preferred": 95, "max": 100}
    assert state["naming"] == {
        "file": "{Movie Title}",
        "folder": "{Movie Title} ({Release Year})",
    }

    await sync.save(server_id, profiles=[_choose(profile_id)])
    await sync.apply_ok(server_id)
    [profile] = (await server())["profiles"]
    assert profile["qualities"] == ["Bluray|WEB-1080p", "Bluray-720p"]
    assert profile["cutoff"] == "Bluray|WEB-1080p"
    assert profile["scores"] == {"我的格式": 77, "LQ": -10000, "Tier 1": 100}
    assert profile["synced_formats"] == ["LQ", "Tier 1"]

    # 指南已改名、服务器还没有同步时，仍要认出是同一个格式
    await sync.update_guide(
        {f"{RADARR}/cf/lq.json": _format("cf-lq", "Low Quality", default=-10000)}
    )
    assert {"name": "LQ", "format_id": "cf-lq"} in (await server())["formats"]

    arr.down = True
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert page["server_error"]
    assert not any(page["server"].values())


async def test_sonarr_state_has_no_language(sync: Sync) -> None:
    server_id, arr = await sync.add_server("sonarr")
    arr.add_profile("HD-1080p")
    state = (await sync.ok("GET", f"/servers/{server_id}/trash"))["server"]
    assert state["profiles"][0]["language"] is None
    assert state["naming"]["season"] == "Season {season}"


async def test_changes_are_listed_by_section_and_profile(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    hd, uhd = arr.add_profile("HD-1080p"), arr.add_profile("Ultra-HD")
    await sync.save(
        server_id,
        profiles=[_choose(hd), _choose(uhd, UHD, sync_qualities=False)],
        quality_size="size-main",
        naming={"file": "emby"},
    )
    groups = (await sync.preview(server_id))["groups"]
    assert [(group["section"], group["profile_id"]) for group in groups] == [
        ("profile", hd),
        ("scores", hd),
        ("scores", uhd),
        ("sizes", None),
        ("naming", None),
        ("formats", None),
    ]
    assert [item["name"] for item in groups[2]["changes"]] == ["Tier 1", "LQ"]


# --- 质量配置与评分 ---


@pytest.mark.parametrize("kind", ["radarr", "sonarr"])
async def test_profile_sync_updates_the_chosen_profile_only(
    sync: Sync, kind: str
) -> None:
    server_id, arr = await sync.add_server(kind)
    arr.add_format("我的格式")
    chosen, other = arr.add_profile("HD-1080p"), arr.add_profile("备用")
    for profile in arr.profiles.values():
        profile["formatItems"][0]["score"] = 77

    await sync.save(server_id, profiles=[_choose(chosen)])
    changes = await sync.changes(server_id)
    assert changes["接受的画质（从优到劣）"] == (
        "update",
        "WEB 1080p、HDTV-1080p",
        "Bluray|WEB-1080p、Bluray-720p",
    )
    assert changes["画质升级到"] == ("update", "HDTV-1080p", "Bluray|WEB-1080p")
    assert changes["允许升级已有文件"] == ("update", "不允许", "允许")
    assert changes["评分：LQ"] == ("add", "0", "-10000")
    assert changes["LQ"][0] == "add"
    assert "Scene" not in changes

    assert await sync.apply_ok(server_id) == f"已写入 {len(changes)} 项改动"
    assert arr.allowed(chosen) == ["Bluray|WEB-1080p", "Bluray-720p"]
    group = next(
        item
        for item in arr.profiles[chosen]["items"]
        if item.get("name") == "Bluray|WEB-1080p"
    )
    assert arr.profiles[chosen]["cutoff"] == group["id"]
    # 服务器从差到优排列
    assert [item["quality"]["name"] for item in group["items"]] == [
        "WEBDL-1080p",
        "WEBRip-1080p",
        "Bluray-1080p",
    ]
    assert arr.scores(chosen) == {"我的格式": 77, "Tier 1": 100, "LQ": -10000}
    assert arr.scores(other) == {"我的格式": 77}
    assert arr.profiles[chosen]["name"] == "HD-1080p"
    assert await sync.changes(server_id) == {}


async def test_scores_only_mode_keeps_qualities(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    before = copy.deepcopy(arr.profiles[profile_id])
    await sync.save(server_id, profiles=[_choose(profile_id, sync_qualities=False)])
    await sync.apply_ok(server_id)
    after = arr.profiles[profile_id]
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -10000}
    assert after | {"formatItems": []} == before | {"formatItems": []}


async def test_groups_and_score_sets_follow_the_selection(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("UHD")
    choice = _choose(
        profile_id,
        UHD,
        groups={"group-hdr": True, "group-unwanted": True},
        formats={"cf-scene": True, "cf-hdr": True},
    )
    await sync.save(server_id, profiles=[choice])
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {
        "Tier 1": 250,
        "LQ": -10000,
        "Scene": -50,
        "HDR": 500,
    }
    # 与指南默认值相同的选择不保存，以后跟随指南变化
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    [saved] = page["settings"]["profiles"]
    assert saved["groups"] == {"group-hdr": True}
    assert saved["formats"] == {"cf-scene": True}

    # 取消选择后，由本程序设置的评分归零，格式本身保留
    await sync.save(server_id, profiles=[_choose(profile_id, UHD)])
    assert await sync.changes(server_id) == {
        "评分：HDR": ("remove", "500", "0"),
        "评分：Scene": ("remove", "-50", "0"),
    }
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {"Tier 1": 250, "LQ": -10000}
    assert "HDR" in arr.format_names()


async def test_turning_sync_off_changes_nothing(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)])
    await sync.apply_ok(server_id)
    await sync.save(server_id)
    assert await sync.changes(server_id) == {}
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -10000}


async def test_same_named_user_format_is_updated_with_a_warning(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    format_id = arr.add_format("LQ", "my-regex")
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)])
    action, _before, after = (await sync.changes(server_id))["LQ"]
    assert action == "update"
    assert "已有同名格式" in after
    await sync.apply_ok(server_id)
    assert arr.formats[format_id]["specifications"][0]["fields"][0]["value"] == "x"
    assert arr.format_names().count("LQ") == 1


async def test_unsupported_qualities_are_skipped_with_a_note(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.qualities = [item for item in arr.qualities if item[1] != "Bluray-720p"]
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)])
    preview = await sync.preview(server_id)
    assert preview["notes"] == ["服务器没有以下画质，「HD-1080p」中已跳过：Bluray-720p"]
    assert preview["issues"] == []
    await sync.apply_ok(server_id)
    assert arr.allowed(profile_id) == ["Bluray|WEB-1080p"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"profiles": [_choose(1), _choose(1, UHD)]}, "只能选择一个推荐配置"),
        ({"profiles": [_choose(1, "missing")]}, "已不在指南中"),
        ({"profiles": [_choose(1, "", score_set="missing")]}, "分数标准已不在指南中"),
        (
            {"profiles": [_choose(1, "", extra_formats=["cf-hdr", "cf-dv"])]},
            "只能选择一个：",
        ),
        ({"quality_size": "missing"}, "已不在指南中"),
        ({"naming": {"file": "missing"}}, "已不在指南中"),
        ({"naming": {"season": "default"}}, "已不在指南中"),
        (
            {
                "profiles": [
                    _choose(1, UHD, groups={"group-hdr": True}, formats={"cf-dv": True})
                ]
            },
            "只能选择一个：",
        ),
    ],
)
async def test_invalid_selection_is_rejected(
    sync: Sync, settings: dict[str, Any], message: str
) -> None:
    server_id, arr = await sync.add_server()
    arr.add_profile("HD-1080p")
    response = await sync.call("PUT", f"/servers/{server_id}/trash", settings)
    assert response.status_code == 400
    assert message in response.json()["message"]


# --- 自己的修改与指南合并 ---


async def test_custom_scores_win_and_the_rest_follow_the_guide(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    choice = _choose(profile_id, formats={"cf-scene": True}, scores={"cf-lq": -20})
    await sync.save(server_id, profiles=[choice])
    preview = await sync.preview(server_id)
    marked = {
        item["name"]: item["custom"]
        for group in preview["groups"]
        if group["section"] == "scores"
        for item in group["changes"]
    }
    assert marked == {"Tier 1": False, "LQ": True, "Scene": False}
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -20, "Scene": -50}

    # 指南同时调整了三个分数，自己改过的保持不变
    await sync.update_guide(
        {
            f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=150),
            f"{RADARR}/cf/lq.json": _format("cf-lq", "LQ", default=-5000),
            f"{RADARR}/cf/scene.json": _format("cf-scene", "Scene", default=-60),
        }
    )
    assert await sync.changes(server_id) == {
        "评分：Tier 1": ("update", "100", "150"),
        "评分：Scene": ("update", "-50", "-60"),
    }


async def test_customizing_never_writes_until_confirmed(sync: Sync) -> None:
    server_id, arr = await _synced(sync, quality_size="size-main")
    before = arr.snapshot()
    await sync.save(
        server_id,
        profiles=[_choose(1, scores={"cf-tier": 7})],
        quality_size="size-main",
        sizes={"HDTV-720p": {"max": 60}},
    )
    assert set(await sync.changes(server_id)) == {"评分：Tier 1", "HDTV-720p"}
    assert arr.snapshot() == before


async def test_guide_formats_can_be_added_outside_the_profile(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    choice = _choose(profile_id, extra_formats=["cf-hdr", "cf-tier", "missing"])
    await sync.save(server_id, profiles=[choice])
    [saved] = (await sync.ok("GET", f"/servers/{server_id}/trash"))["settings"][
        "profiles"
    ]
    # 推荐配置已包含的和指南中没有的不需要记录
    assert saved["extra_formats"] == ["cf-hdr"]
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -10000, "HDR": 500}

    response = await sync.call(
        "PUT",
        f"/servers/{server_id}/trash",
        {"profiles": [choice | {"extra_formats": ["cf-hdr", "cf-dv"]}]},
    )
    assert response.status_code == 400
    assert "只能选择一个" in response.json()["message"]


async def test_other_formats_are_reset_only_on_request(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_format("国语配音")
    profile_id, other = arr.add_profile("HD-1080p"), arr.add_profile("Any")
    for profile in arr.profiles.values():
        profile["formatItems"][0]["score"] = 300
    await sync.save(server_id, profiles=[_choose(profile_id)])
    assert "评分：国语配音" not in await sync.changes(server_id)

    await sync.save(server_id, profiles=[_choose(profile_id, reset_unmatched=True)])
    assert (await sync.changes(server_id))["评分：国语配音"] == ("remove", "300", "0")
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -10000}
    assert arr.scores(other) == {"国语配音": 300}

    await sync.ok("POST", f"/servers/{server_id}/trash/restore")
    assert arr.scores(profile_id) == {"国语配音": 300}


async def test_custom_qualities_and_upgrade_rules(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    choice = _choose(
        profile_id,
        qualities=["Bluray-720p", "Bluray|WEB-1080p"],
        cutoff="Bluray-720p",
        upgrade_allowed=False,
        min_format_score=50,
        cutoff_format_score=2000,
        min_upgrade_format_score=5,
        language="Original",
    )
    await sync.save(server_id, profiles=[choice])
    await sync.apply_ok(server_id)
    profile = arr.profiles[profile_id]
    assert arr.allowed(profile_id) == ["Bluray-720p", "Bluray|WEB-1080p"]
    assert profile["cutoff"] == 6
    assert profile["language"] == {"id": -2, "name": "Original"}
    assert [
        profile[key]
        for key in (
            "upgradeAllowed",
            "minFormatScore",
            "cutoffFormatScore",
            "minUpgradeFormatScore",
        )
    ] == [False, 50, 2000, 5]

    # 指南调整画质与升级条件时，自己改过的保持不变
    await sync.update_guide(
        {
            f"{RADARR}/quality-profiles/hd.json": _profile(
                HD, "HD", {"Tier 1": "cf-tier"}, cutoffFormatScore=3000
            )
            | {"cutoff": "Bluray-720p", "minUpgradeFormatScore": 9}
        }
    )
    assert await sync.changes(server_id) == {}


async def test_values_equal_to_the_guide_keep_following_it(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(
        server_id,
        profiles=[
            _choose(
                profile_id,
                scores={"cf-tier": 100, "missing": 5},
                qualities=["Bluray|WEB-1080p", "Bluray-720p"],
                cutoff="Bluray|WEB-1080p",
                upgrade_allowed=True,
                min_format_score=0,
                cutoff_format_score=10000,
                min_upgrade_format_score=1,
            )
        ],
        quality_size="size-main",
        sizes={
            "HDTV-720p": {"min": 17.1, "preferred": 1999, "max": 2000},
            "missing": {"min": 1},
        },
        naming={"file": "emby"},
        custom_naming={"file": " {Movie}.emby ", "folder": "未选择的部分"},
    )
    settings = (await sync.ok("GET", f"/servers/{server_id}/trash"))["settings"]
    assert settings["sizes"] == {}
    assert settings["custom_naming"] == {}
    [profile] = settings["profiles"]
    changed = {key: value for key, value in profile.items() if value}
    assert changed == {"profile_id": profile_id, "guide_id": HD, "sync_qualities": True}


async def test_custom_sizes_fit_around_the_guide(sync: Sync) -> None:
    server_id, _arr = await sync.add_server()
    await sync.save(
        server_id,
        quality_size="size-main",
        sizes={
            "HDTV-720p": {"max": 60},
            "Bluray-1080p": {"preferred": 5000, "max": 5000},
        },
    )
    changes = await sync.changes(server_id)
    # 只限制了最大值时，首选值跟着降低；达到服务器上限表示不限
    assert changes["HDTV-720p"][2] == "最小 17.1 · 首选 60 · 最大 60"
    assert changes["Bluray-1080p"][2] == "最小 50 · 首选 不限 · 最大 不限"
    await sync.apply_ok(server_id)
    assert await sync.changes(server_id) == {}

    # 指南提高最小值后与自己的上限冲突：保持现状并提醒，其他画质照常更新
    size = copy.deepcopy(sync.github.documents[f"{RADARR}/quality-size/main.json"])
    size["qualities"][0]["min"] = 80
    size["qualities"][1]["min"] = 55
    await sync.update_guide({f"{RADARR}/quality-size/main.json": size})
    preview = await sync.preview(server_id)
    assert set(await sync.changes(server_id)) == {"Bluray-1080p"}
    assert preview["issues"] == [
        "HDTV-720p 的体积应满足 最小 ≤ 首选 ≤ 最大，已保持现状，请重新调整"
    ]
    await sync.apply_ok(server_id)


async def test_custom_naming_replaces_the_scheme(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    await sync.save(
        server_id,
        naming={"file": "emby", "folder": "emby"},
        custom_naming={"file": "{Movie Title} - {Quality Full}"},
    )
    await sync.apply_ok(server_id)
    assert arr.naming["standardMovieFormat"] == "{Movie Title} - {Quality Full}"
    assert arr.naming["movieFolderFormat"] == "{Movie} [tmdb]"

    # 所选方案被指南移除后，自定义的命名仍然有效
    naming = copy.deepcopy(sync.github.documents[f"{RADARR}/naming/naming.json"])
    del naming["file"]["emby"]
    await sync.update_guide({f"{RADARR}/naming/naming.json": naming})
    preview = await sync.preview(server_id)
    assert (preview["groups"], preview["issues"]) == ([], [])


async def test_customized_quality_removed_from_guide_is_reported(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    choice = _choose(profile_id, qualities=["Bluray-720p"], cutoff="Bluray-720p")
    await sync.save(server_id, profiles=[choice])
    await sync.apply_ok(server_id)

    profile = _profile(HD, "HD", {"Tier 1": "cf-tier"})
    profile["items"][1]["name"] = "HDTV-720p"
    await sync.update_guide({f"{RADARR}/quality-profiles/hd.json": profile})
    preview = await sync.preview(server_id)
    assert preview["groups"] == []
    assert preview["issues"] == [
        "「HD-1080p」中您选择的画质 Bluray-720p 已从指南中移除，请重新选择",
        "「HD-1080p」只同步分数：至少要接受一种画质，请重新选择",
    ]
    assert arr.allowed(profile_id) == ["Bluray-720p"]


async def test_unreachable_minimum_score_is_not_written(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id, min_format_score=101)])
    [issue] = (await sync.preview(server_id))["issues"]
    assert "最低总分 101 高于全部格式加起来的 100 分" in issue
    await sync.apply_ok(server_id)
    assert arr.profiles[profile_id]["minFormatScore"] == 0

    await sync.save(server_id, profiles=[_choose(profile_id, min_format_score=100)])
    await sync.apply_ok(server_id)
    assert arr.profiles[profile_id]["minFormatScore"] == 100


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"profiles": [_choose(1, qualities=[])]}, "至少要接受一种画质"),
        ({"profiles": [_choose(1, qualities=["Bluray-720p"])]}, "不在接受的画质中"),
        ({"profiles": [_choose(1, cutoff="Unknown")]}, "不在接受的画质中"),
        ({"profiles": [_choose(1, qualities=["8K"])]}, "已不在指南中"),
        (
            {"quality_size": "size-main", "sizes": {"Bluray-1080p": {"max": 40}}},
            "Bluray-1080p 的体积应满足",
        ),
        (
            {
                "quality_size": "size-main",
                "sizes": {"Bluray-1080p": {"preferred": 100.5}},
            },
            "Bluray-1080p 的体积应满足",
        ),
    ],
)
async def test_invalid_customization_is_rejected(
    sync: Sync, settings: dict[str, Any], message: str
) -> None:
    server_id, arr = await sync.add_server()
    arr.add_profile("HD-1080p")
    response = await sync.call("PUT", f"/servers/{server_id}/trash", settings)
    assert response.status_code == 400
    assert message in response.json()["message"]


async def test_sonarr_ignores_the_radarr_only_language(sync: Sync) -> None:
    server_id, arr = await sync.add_server("sonarr")
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id, language="Original")])
    [saved] = (await sync.ok("GET", f"/servers/{server_id}/trash"))["settings"][
        "profiles"
    ]
    assert saved["language"] is None


# --- 不使用推荐配置，自己挑选格式 ---


async def test_picked_formats_are_the_only_thing_written(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id, other = arr.add_profile("HD-1080p"), arr.add_profile("Any")
    before = copy.deepcopy(arr.profiles)
    # Scene 属于推荐配置会用到的分组，不能因此被当成多余的选择
    choice = _choose(
        profile_id,
        "",
        extra_formats=["cf-scene", "cf-tier", "cf-scene", "missing"],
        scores={"cf-tier": 100, "cf-scene": -30},
        sync_qualities=True,
        qualities=["Bluray-720p"],
        cutoff="Bluray-720p",
        min_format_score=9000,
        language="Original",
        groups={"group-hdr": True},
        formats={"cf-hdr": True},
    )
    await sync.save(server_id, profiles=[choice])
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    [saved] = page["settings"]["profiles"]
    # 用不到的部分不保存；与指南相同的分数以后跟随指南
    assert {key: value for key, value in saved.items() if value} == {
        "profile_id": profile_id,
        "extra_formats": ["cf-scene", "cf-tier"],
        "scores": {"cf-scene": -30},
    }
    assert page["options"]["conflicts"] == [["cf-hdr", "cf-dv"]]

    assert await sync.changes(server_id) == {
        "Scene": ("add", "", ""),
        "Tier 1": ("add", "", ""),
        "评分：Scene": ("add", "0", "-30"),
        "评分：Tier 1": ("add", "0", "100"),
    }
    await sync.apply_ok(server_id)
    assert set(arr.format_names()) == {"Scene", "Tier 1"}
    assert arr.scores(profile_id) == {"Scene": -30, "Tier 1": 100}
    assert arr.scores(other) == {}
    for key, profile in arr.profiles.items():
        assert profile | {"formatItems": []} == before[key] | {"formatItems": []}
    assert await sync.changes(server_id) == {}


async def test_nothing_is_picked_by_default(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_format("国语配音")
    profile_id = arr.add_profile("HD-1080p")
    arr.profiles[profile_id]["formatItems"][0]["score"] = 300
    before = arr.snapshot()
    await sync.save(server_id, profiles=[_choose(profile_id, "")])
    preview = await sync.preview(server_id)
    assert (preview["groups"], preview["issues"]) == ([], [])
    await sync.apply_ok(server_id)
    assert arr.snapshot() == before


async def test_picked_formats_use_the_chosen_score_set(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    picks = ["cf-tier", "cf-scene"]
    choice = _choose(profile_id, "", extra_formats=picks, score_set="sqp")

    async def saved() -> tuple[Any, Any]:
        page = await sync.ok("GET", f"/servers/{server_id}/trash")
        [profile] = page["settings"]["profiles"]
        return profile["score_set"], profile["scores"]

    await sync.save(server_id, profiles=[choice | {"scores": {"cf-tier": 250}}])
    assert await saved() == ("sqp", {})
    await sync.apply_ok(server_id)
    # 评分集没有单独设定的格式使用默认分数
    assert arr.scores(profile_id) == {"Tier 1": 250, "Scene": -50}

    await sync.save(server_id, profiles=[choice | {"score_set": "default"}])
    assert await sync.changes(server_id) == {"评分：Tier 1": ("update", "250", "100")}
    assert await saved() == (None, {})

    # 推荐配置始终使用自己的评分集
    await sync.apply_ok(server_id)
    await sync.save(server_id, profiles=[_choose(profile_id, UHD, score_set="missing")])
    assert await saved() == (None, {})
    changes = await sync.changes(server_id)
    assert changes["评分：Tier 1"] == ("update", "100", "250")


async def test_unpicked_formats_lose_the_score_but_nothing_else(sync: Sync) -> None:
    server_id, arr = await _synced(sync)
    arr.add_format("国语配音")
    arr.profiles[1]["formatItems"][0]["score"] = 300
    qualities = arr.allowed(1)

    # 从推荐配置改为自己挑选：没有勾选的归零，画质保持已经写入的样子
    await sync.save(server_id, profiles=[_choose(1, "", extra_formats=["cf-tier"])])
    assert await sync.changes(server_id) == {"评分：LQ": ("remove", "-10000", "0")}
    await sync.apply_ok(server_id)
    assert arr.scores(1) == {"国语配音": 300, "Tier 1": 100}
    assert arr.allowed(1) == qualities

    await sync.save(server_id, profiles=[_choose(1, "")])
    assert await sync.changes(server_id) == {"评分：Tier 1": ("remove", "100", "0")}

    await sync.save(server_id, profiles=[_choose(1, "", reset_unmatched=True)])
    await sync.apply_ok(server_id)
    assert arr.scores(1) == {}
    assert set(arr.format_names()) == {"国语配音", "Tier 1", "LQ"}


async def test_guide_updates_only_follow_the_picked_formats(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    choice = _choose(profile_id, "", extra_formats=["cf-scene", "cf-hdr"])
    await sync.save(server_id, profiles=[choice])
    await sync.apply_ok(server_id)

    # 推荐配置、分组和没有勾选的格式怎样变化都与它无关
    unwanted = copy.deepcopy(sync.github.documents[f"{RADARR}/cf-groups/unwanted.json"])
    unwanted["custom_formats"].append(
        {"trash_id": "cf-ai", "name": "AI", "required": True, "default": True}
    )
    await sync.update_guide(
        {
            f"{RADARR}/quality-profiles/hd.json": None,
            f"{RADARR}/cf/ai.json": _format("cf-ai", "AI", default=-10000),
            f"{RADARR}/cf/lq.json": _format("cf-lq", "LQ", default=-1),
            f"{RADARR}/cf-groups/unwanted.json": unwanted,
        }
    )
    await check_for_updates(sync.env.app)
    assert sync.env.notifications == []
    preview = await sync.preview(server_id)
    assert (preview["groups"], preview["issues"]) == ([], [])

    unwanted["custom_formats"] = unwanted["custom_formats"][:1]
    await sync.update_guide(
        {
            f"{RADARR}/cf/hdr.json": _format("cf-hdr", "HDR", default=700),
            f"{RADARR}/cf/scene.json": None,
            f"{RADARR}/cf-groups/unwanted.json": unwanted,
        }
    )
    await check_for_updates(sync.env.app)
    [sent] = sync.env.notifications
    assert "2 项改动" in NotificationRenderer.render(sent.payload).telegram_html
    assert await sync.changes(server_id) == {
        "评分：HDR": ("update", "500", "700"),
        "评分：Scene": ("remove", "-50", "0"),
    }
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {"HDR": 700}


@pytest.mark.parametrize("guide_id", [HD, ""])
async def test_scores_below_the_server_minimum_are_not_written(
    sync: Sync, guide_id: str
) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p", minFormatScore=150)
    # 没有要写入的分数时不需要提醒
    await sync.save(server_id, profiles=[_choose(profile_id, "")])
    assert (await sync.preview(server_id))["issues"] == []

    choice = _choose(
        profile_id, guide_id, sync_qualities=False, extra_formats=["cf-tier"]
    )
    await sync.save(server_id, profiles=[choice])
    preview = await sync.preview(server_id)
    [issue] = preview["issues"]
    assert "最低总分是 150" in issue
    assert "只有 100 分" in issue
    assert {group["section"] for group in preview["groups"]} == {"formats"}
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id) == {}

    # 之后补足分数，仍能照常写入
    scores = {"cf-tier": 150}
    await sync.save(server_id, profiles=[choice | {"scores": scores}])
    assert (await sync.preview(server_id))["issues"] == []
    await sync.apply_ok(server_id)
    assert arr.scores(profile_id)["Tier 1"] == 150


async def test_lowering_the_minimum_score_together_with_scores(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p", minFormatScore=150)
    await sync.save(server_id, profiles=[_choose(profile_id)])
    assert (await sync.preview(server_id))["issues"] == []
    await sync.apply_ok(server_id)
    assert arr.profiles[profile_id]["minFormatScore"] == 0
    assert arr.scores(profile_id) == {"Tier 1": 100, "LQ": -10000}


# --- 指南增删内容 ---


async def _synced(sync: Sync, **settings: Any) -> tuple[int, FakeArrServer]:
    """返回已完成一次同步的 Radarr。"""
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)], **settings)
    await sync.apply_ok(server_id)
    assert await sync.changes(server_id) == {}
    return server_id, arr


async def test_added_guide_files_are_listed_or_only_offered(sync: Sync) -> None:
    server_id, arr = await _synced(sync)
    unwanted = copy.deepcopy(sync.github.documents[f"{RADARR}/cf-groups/unwanted.json"])
    unwanted["custom_formats"].append(
        {"trash_id": "cf-ai", "name": "AI", "required": True}
    )
    await sync.update_guide(
        {
            f"{RADARR}/cf/ai.json": _format("cf-ai", "AI", default=-10000),
            f"{RADARR}/cf-groups/unwanted.json": unwanted,
            # 与所选质量配置无关的新文件
            f"{RADARR}/cf/imax.json": _format("cf-imax", "IMAX", default=800),
            f"{RADARR}/quality-profiles/new.json": _profile(
                "profile-new", "New", {"IMAX": "cf-imax"}
            ),
        }
    )
    assert await sync.changes(server_id) == {
        "AI": ("add", "", ""),
        "评分：AI": ("add", "0", "-10000"),
    }
    assert "AI" not in arr.format_names()
    await sync.apply_ok(server_id)
    assert arr.scores(1)["AI"] == -10000
    assert "IMAX" not in arr.format_names()


async def test_format_removed_from_guide_is_unscored_but_kept(sync: Sync) -> None:
    server_id, arr = await _synced(sync)
    unwanted = copy.deepcopy(sync.github.documents[f"{RADARR}/cf-groups/unwanted.json"])
    unwanted["custom_formats"].pop(0)
    await sync.update_guide(
        {f"{RADARR}/cf/lq.json": None, f"{RADARR}/cf-groups/unwanted.json": unwanted}
    )
    assert await sync.changes(server_id) == {"评分：LQ": ("remove", "-10000", "0")}
    await sync.apply_ok(server_id)
    assert arr.scores(1) == {"Tier 1": 100}
    assert "LQ" in arr.format_names()
    assert await sync.changes(server_id) == {}


async def test_format_renamed_in_guide_is_renamed_in_place(sync: Sync) -> None:
    server_id, arr = await _synced(sync)
    format_ids = {item["name"]: item["id"] for item in arr.formats.values()}
    await sync.update_guide(
        {f"{RADARR}/cf/lq.json": _format("cf-lq", "Low Quality", "y", default=-10000)}
    )
    assert await sync.changes(server_id) == {
        "Low Quality": ("update", "", "由「LQ」改名，匹配条件有更新")
    }
    await sync.apply_ok(server_id)
    assert arr.formats[format_ids["LQ"]]["name"] == "Low Quality"
    assert arr.scores(1) == {"Tier 1": 100, "Low Quality": -10000}
    assert await sync.changes(server_id) == {}


async def test_renamed_format_dropped_by_one_profile_only(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    hd, uhd = arr.add_profile("HD-1080p"), arr.add_profile("Ultra-HD")
    await sync.save(server_id, profiles=[_choose(hd), _choose(uhd, UHD)])
    await sync.apply_ok(server_id)

    path = f"{RADARR}/cf-groups/unwanted.json"
    only_uhd = {"quality_profiles": {"include": {"UHD": UHD}}}
    await sync.update_guide(
        {
            f"{RADARR}/cf/lq.json": _format("cf-lq", "Low Quality", default=-10000),
            path: sync.github.documents[path] | only_uhd,
        }
    )
    arr.writes.clear()
    await sync.apply_ok(server_id)
    assert arr.scores(hd) == {"Tier 1": 100}
    assert arr.scores(uhd) == {"Tier 1": 250, "Low Quality": -10000}
    # 没有改动的质量配置不写入
    assert [write for write in arr.writes if "qualityprofile" in write] == [
        f"PUT qualityprofile/{hd}"
    ]


async def test_removed_choices_keep_the_current_configuration(sync: Sync) -> None:
    server_id, arr = await _synced(
        sync, quality_size="size-main", naming={"file": "emby", "folder": "default"}
    )
    before = arr.snapshot()
    size = sync.github.documents[f"{RADARR}/quality-size/main.json"]
    await sync.update_guide(
        {
            f"{RADARR}/quality-profiles/hd.json": None,
            f"{RADARR}/quality-size/main.json": size | {"trash_id": "size-new"},
            f"{RADARR}/naming/naming.json": {
                "folder": {"default": "{Movie}"},
                "file": {"standard": "{Movie}.std"},
            },
        }
    )
    preview = await sync.preview(server_id)
    assert preview["groups"] == []
    assert preview["issues"] == [
        "「HD-1080p」所选的推荐配置已从指南中移除，已保持现状，请重新选择",
        "所选的文件大小限制已从指南中移除，已保持现状，请重新选择",
        "所选的电影文件命名方案已从指南中移除，已保持现状，请重新选择",
    ]
    await sync.apply_ok(server_id)
    assert arr.snapshot() == before

    await check_for_updates(sync.env.app)
    [sent] = sync.env.notifications
    assert "已从指南中移除" in NotificationRenderer.render(sent.payload).telegram_html


# --- 确认、失败与恢复 ---


async def test_only_the_reviewed_changes_are_written(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)])
    reviewed = (await sync.preview(server_id))["fingerprint"]
    await sync.update_guide(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=1700)}
    )
    response = await sync.apply(server_id, reviewed)
    assert response.status_code == 409
    assert arr.writes == []

    reviewed = (await sync.preview(server_id))["fingerprint"]
    arr.profiles[profile_id]["minFormatScore"] = 5  # 有人同时在 Radarr 中修改
    assert (await sync.apply(server_id, reviewed)).status_code == 409
    assert arr.writes == []


async def test_interrupted_apply_can_be_continued_or_restored(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    arr.add_format("LQ", "my-regex")
    profile_id = arr.add_profile("HD-1080p")
    before = arr.snapshot()
    await sync.save(
        server_id,
        profiles=[_choose(profile_id)],
        quality_size="size-main",
        naming={"file": "emby"},
    )
    for writes in (1, 3):
        arr.fail_after = writes
        response = await sync.apply(server_id)
        assert response.status_code == 502
        assert "没有全部写入" in response.json()["message"]
    arr.fail_after = None
    await sync.apply_ok(server_id)
    assert await sync.changes(server_id) == {}

    # 之后又写入过指南更新，仍恢复到首次同步之前，而不是中间状态
    await sync.update_guide(
        {f"{RADARR}/cf/lq.json": _format("cf-lq", "LQ", "z", default=-10000)}
    )
    await sync.apply_ok(server_id)
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert page["can_restore"] is True
    await sync.ok("POST", f"/servers/{server_id}/trash/restore")
    formats, profiles, definitions, naming = arr.snapshot()
    assert formats[1]["specifications"][0]["fields"][0]["value"] == "my-regex"
    assert "Tier 1" in arr.format_names()
    assert arr.scores(profile_id) == {}
    assert [definitions, naming] == before[2:]
    old = before[1][profile_id]
    assert profiles[profile_id] | {"formatItems": []} == old | {"formatItems": []}

    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert page["can_restore"] is False
    response = await sync.call("POST", f"/servers/{server_id}/trash/restore")
    assert response.status_code == 400


async def test_backup_is_not_restored_to_a_different_server(sync: Sync) -> None:
    server_id, arr = await _synced(sync)
    async with async_session() as session:
        server = await session.get_one(ServerInstance, server_id)
        server.url = "http://other.test"
        await session.commit()
    writes = list(arr.writes)
    response = await sync.call("POST", f"/servers/{server_id}/trash/restore")
    assert response.status_code == 400
    assert "地址已更换" in response.json()["message"]
    assert arr.writes == writes


async def test_rejection_from_the_server_is_explained(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    profile_id = arr.add_profile("HD-1080p")
    await sync.save(server_id, profiles=[_choose(profile_id)])
    arr.reject_profiles = "Cutoff must be an allowed quality or group"
    response = await sync.apply(server_id)
    assert response.status_code == 502
    assert "Cutoff must be an allowed" in response.json()["message"]


# --- 每日检查 ---


async def test_daily_check_notifies_once_per_version(sync: Sync) -> None:
    radarr_id, radarr = await _synced(sync)
    sonarr_id, sonarr = await sync.add_server("sonarr")
    sonarr.add_profile("HD")
    await sync.save(sonarr_id, profiles=[_choose(1)])
    await sync.apply_ok(sonarr_id)
    await check_for_updates(sync.env.app)
    assert sync.env.notifications == []

    writes = [*radarr.writes, *sonarr.writes]
    sync.github.publish(
        {
            f"docs/json/{app}/cf/tier.json": _format("cf-tier", "Tier 1", default=1700)
            for app in ("radarr", "sonarr")
        }
    )
    await check_for_updates(sync.env.app)
    await check_for_updates(sync.env.app)
    [sent] = sync.env.notifications
    assert isinstance(sent.payload, TrashGuidesUpdatePayload)
    assert sent.user_id is None
    assert list(sent.payload.servers) == ["radarr0：1 项改动", "sonarr1：1 项改动"]
    assert "尚未写入" in NotificationRenderer.render(sent.payload).telegram_html
    assert [*radarr.writes, *sonarr.writes] == writes

    assert await sync.changes(radarr_id) == {"评分：Tier 1": ("update", "100", "1700")}


async def test_daily_check_ignores_unrelated_updates_and_retries_offline_servers(
    sync: Sync,
) -> None:
    _server_id, arr = await _synced(sync)
    sync.github.publish(
        {f"{RADARR}/cf/imax.json": _format("cf-imax", "IMAX", default=800)}
    )
    await check_for_updates(sync.env.app)
    assert sync.env.notifications == []

    sync.github.publish(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=1700)}
    )
    arr.down = True
    await check_for_updates(sync.env.app)
    assert not any(
        isinstance(item.payload, TrashGuidesUpdatePayload)
        for item in sync.env.notifications
    )
    arr.down = False
    await check_for_updates(sync.env.app)
    assert isinstance(sync.env.notifications[-1].payload, TrashGuidesUpdatePayload)


async def test_unsupported_guide_is_reported_once_until_it_recovers(
    sync: Sync,
) -> None:
    server_id, arr = await _synced(sync)
    writes = list(arr.writes)
    broken = {f"{RADARR}/cf/new.json": {"trash_id": "cf-new"}}
    for _ in range(2):  # 之后的版本同样无法识别
        sync.github.publish(broken)
        await check_for_updates(sync.env.app)
        await check_for_updates(sync.env.app)
    # 重启后内存中的状态会丢失
    sync.env.app.state.trash_guides = GuideStore()
    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)
    await check_for_updates(sync.env.app)
    [sent] = sync.env.notifications
    assert isinstance(sent.payload, TrashGuidesUnsupportedPayload)
    assert sent.user_id is None
    html = NotificationRenderer.render(sent.payload).telegram_html
    assert "2026-12-02" in html
    assert "2026-12-01" in html
    assert "继续使用当前版本" in html
    assert arr.writes == writes
    assert await sync.changes(server_id) == {}

    # 网络问题既不算恢复，也不算新的问题
    sync.github.status = 500
    await check_for_updates(sync.env.app)
    assert len(sync.env.notifications) == 1
    sync.github.status = 200

    sync.github.publish({f"{RADARR}/cf/new.json": None})
    await check_for_updates(sync.env.app)
    await check_for_updates(sync.env.app)
    [_, recovered] = sync.env.notifications
    assert recovered.payload == TrashGuidesRecoveredPayload(
        published_at=datetime(2026, 12, 4, 8, tzinfo=UTC)
    )
    assert "2026-12-04" in NotificationRenderer.render(recovered.payload).telegram_html

    sync.github.publish(broken)
    await check_for_updates(sync.env.app)
    assert isinstance(sync.env.notifications[-1].payload, TrashGuidesUnsupportedPayload)
    assert len(sync.env.notifications) == 3


async def test_download_failures_are_not_reported_as_unsupported(sync: Sync) -> None:
    await _synced(sync)
    sync.github.publish({})
    sync.github.status = 403
    await check_for_updates(sync.env.app)
    sync.github.status = 200
    sync.github.archive = sync.github.pack()[:200]
    await check_for_updates(sync.env.app)
    assert sync.env.notifications == []


async def test_unsupported_guide_without_a_usable_version(sync: Sync) -> None:
    await _synced(sync)
    sync.store.path.unlink()
    sync.env.app.state.trash_guides = GuideStore()
    sync.github.publish({"metadata.json": {"paths": {}}})
    await check_for_updates(sync.env.app)
    [sent] = sync.env.notifications
    assert isinstance(sent.payload, TrashGuidesUnsupportedPayload)
    html = NotificationRenderer.render(sent.payload).telegram_html
    assert "暂时无法同步" in html
    assert "当前使用" not in html


async def test_undelivered_report_is_retried(
    sync: Sync, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _synced(sync)
    sync.github.publish({"metadata.json": {"paths": {}}})
    delivered: list[bool] = []

    async def emit(*_args: Any, **_kwargs: Any) -> bool:
        delivered.append(len(delivered) > 0)  # 第一次没有可用的接收位置
        return delivered[-1]

    monkeypatch.setattr(service_module, "emit_notification_safely", emit)
    for _ in range(3):
        await check_for_updates(sync.env.app)
    assert delivered == [False, True]


async def test_daily_check_does_nothing_when_unused(sync: Sync) -> None:
    server_id, _arr = await sync.add_server()
    await sync.save(server_id)
    sync.github.publish({})
    await check_for_updates(sync.env.app)
    assert sync.github.downloads == 1


# --- 权限 ---


async def test_endpoints_are_for_admins_and_arr_servers_only(sync: Sync) -> None:
    server_id, arr = await sync.add_server()
    media_id = await sync.env.add_server(name="影院")
    for method, path in (
        ("GET", "/trash_guides"),
        ("POST", "/trash_guides/refresh"),
        ("GET", f"/servers/{server_id}/trash"),
        ("PUT", f"/servers/{server_id}/trash"),
        ("POST", f"/servers/{server_id}/trash/preview"),
        ("POST", f"/servers/{server_id}/trash/apply"),
        ("POST", f"/servers/{server_id}/trash/restore"),
    ):
        response = await sync.call(method, path, {"fingerprint": ""}, user_id=MEMBER)
        assert response.status_code == 403, path
    response = await sync.call("GET", f"/servers/{media_id}/trash")
    assert response.status_code == 404

    arr.down = True
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert page["server_error"] == "无法连接服务器"


def _answer(sync: Sync, server_id: int, **response: Any) -> None:
    """让服务器对任何请求都返回指定内容，例如反向代理的登录页。"""
    sync.env.app.state.radarr_clients[server_id]._client = httpx2.AsyncClient(
        base_url="http://arr.test",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, **response)),
    )


@pytest.mark.parametrize(
    "response", [{"text": "<html>login</html>"}, {"content": b""}, {"json": {"a": 1}}]
)
async def test_unrecognized_answers(sync: Sync, response: dict[str, Any]):
    broken, _ = await sync.add_server()
    healthy, _ = await sync.add_server()
    for server_id in (broken, healthy):
        profile_id = sync.servers[server_id].add_profile("mine")
        await sync.save(server_id, profiles=[_choose(profile_id)])
        await sync.apply_ok(server_id)
    _answer(sync, broken, **response)

    page = await sync.ok("GET", f"/servers/{broken}/trash")
    assert "无法识别" in page["server_error"]
    refused = await sync.call("POST", f"/servers/{broken}/trash/preview")
    assert (refused.status_code, "无法识别" in refused.text) == (502, True)

    # 每日检查不受影响，另一台照常通知
    sync.github.publish(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=777)}
    )
    await check_for_updates(sync.env.app)
    [note] = sync.env.notified("TrashGuidesUpdatePayload")
    assert [text.split("：")[0] for text in note.payload.servers] == ["radarr1"]


async def test_unexpected_error_does_not_stop_the_daily_check(
    sync: Sync, monkeypatch: pytest.MonkeyPatch
):
    for _ in range(2):
        server_id, fake = await sync.add_server()
        await sync.save(server_id, profiles=[_choose(fake.add_profile("mine"))])
        await sync.apply_ok(server_id)
    build = service_module.build_plan
    calls: list[int] = []

    def fail_once(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("formatItems")
        return build(*args)

    sync.github.publish(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=777)}
    )
    monkeypatch.setattr(service_module, "build_plan", fail_once)
    await check_for_updates(sync.env.app)
    assert len(sync.env.notified("TrashGuidesUpdatePayload")) == 1


@pytest.mark.parametrize("replaced", [False, True])
async def test_backup_follows_a_new_address(sync: Sync, replaced: bool):
    """只更换地址时仍是同一台服务器，之前的备份必须保留，否则会被同步后的状态覆盖。"""
    server_id, fake = await sync.add_server()
    profile_id = fake.add_profile("mine")
    before = copy.deepcopy(fake.profiles[profile_id])
    await sync.save(server_id, profiles=[_choose(profile_id)])
    await sync.apply_ok(server_id)
    async with async_session() as session:
        server = await session.get(ServerInstance, server_id)
        assert server is not None
        key = "another-server" if replaced else server.api_key
    body = {"url": "https://radarr.example.com", "api_key": key}
    client = sync.env.app.state.radarr_clients.pop(server_id)
    await sync.ok("PATCH", f"/servers/{server_id}", body)
    sync.env.app.state.radarr_clients[server_id] = client
    page = await sync.ok("GET", f"/servers/{server_id}/trash")
    assert page["can_restore"] is not replaced
    if replaced:
        return
    await sync.update_guide(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier 1", default=101)}
    )
    await sync.apply_ok(server_id)
    await sync.ok("POST", f"/servers/{server_id}/trash/restore")
    after = fake.profiles[profile_id]
    assert (after["cutoff"], after["items"]) == (before["cutoff"], before["items"])
    assert fake.scores(profile_id) == {}


async def test_rename_followed_by_a_failure(sync: Sync):
    """改名后其余写入失败，再取消选择时，改了名的格式仍应归零。"""
    server_id, fake = await sync.add_server()
    profile_id = fake.add_profile("mine")

    def choose(*formats: str) -> dict[str, Any]:
        return {"profiles": [_choose(profile_id, "", extra_formats=[*formats])]}

    await sync.save(server_id, **choose("cf-tier", "cf-hdr"))
    await sync.apply_ok(server_id)
    await sync.update_guide(
        {f"{RADARR}/cf/tier.json": _format("cf-tier", "Tier One", default=100)}
    )
    await sync.save(server_id, **choose("cf-tier", "cf-hdr", "cf-lq"))
    fake.fail_after = len(fake.writes) + 1
    assert (await sync.apply(server_id)).status_code == 502
    fake.fail_after = None
    await sync.save(server_id, **choose("cf-hdr"))
    await sync.apply_ok(server_id)
    assert "Tier One" in fake.format_names()
    assert fake.scores(profile_id) == {"HDR": 500}
