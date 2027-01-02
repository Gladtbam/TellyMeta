"""中文影视配置：能认出真实发布名里的中文组，并且不影响其他发布。"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT / "guides" / "tv-movie-zh"
DOC = PROJECT / "docs" / "usage" / "tv-movie-zh.md"
WEB1, WEB2 = "中文 WEB 组 T1", "中文 WEB 组 T2"
BD1, BD2 = "中文蓝光组 T1", "中文蓝光组 T2"
REPOST = "盗转改名组"
LQ, LQ_TITLE = "LQ（不含中文组）", "LQ 标题（不含中文组）"


def _load(app: str) -> list[dict[str, Any]]:
    """按 metadata.json 中的路径读取，与 Recyclarr 的读取方式一致。"""
    paths = json.loads((ROOT / "metadata.json").read_text("utf-8"))["json_paths"]
    return [
        json.loads(file.read_text("utf-8"))
        for folder in paths[app]["custom_formats"]
        for file in sorted((ROOT / folder).glob("*.json"))
    ]


def _patterns(app: str) -> dict[str, list[str]]:
    return {
        item["name"]: [spec["fields"]["value"] for spec in item["specifications"]]
        for item in _load(app)
    }


def _names(app: str, title: str) -> set[str]:
    """返回命中的格式；照搬官方的 LQ 含有只有 .NET 支持的正则，这里不判断。"""
    return {
        name
        for name, patterns in _patterns(app).items()
        if name not in (LQ, LQ_TITLE)
        and any(re.search(pattern, title, re.IGNORECASE) for pattern in patterns)
    }


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
def test_formats_are_valid(app: str) -> None:
    formats = _load(app)
    names = {item["name"] for item in formats}

    assert names == {WEB1, WEB2, BD1, BD2, REPOST} | (
        {LQ, LQ_TITLE} if app == "radarr" else set()
    )
    for item in formats:
        assert re.fullmatch(rf"tv-movie-zh-{app}-cf-[a-z0-9-]+", item["trash_id"])
        # 不同类的条件必须同时满足，混在一起就什么都匹配不到
        assert len({spec["implementation"] for spec in item["specifications"]}) == 1
        assert not any(s["negate"] or s["required"] for s in item["specifications"])


def test_shared_formats_are_the_same_in_both_apps() -> None:
    sonarr, radarr = (
        {item["name"]: (item["trash_scores"], item["specifications"]) for item in found}
        for found in (_load("sonarr"), _load("radarr"))
    )

    assert sonarr == {name: radarr[name] for name in sonarr}


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Friends S03E11 2023 1080p WEB-DL H 264 AAC-HHWEB", WEB1),
        ("Swallowed Star S01E14 2020 2160p WEB-DL H 265 AAC-ADWeb", WEB1),
        ("Pegasus S01E07 2024 1080p WEB-DL H264 AAC-CHDWEB", WEB1),
        ("Shanghai Wonton 2025 1080p WEB-DL AAC H 265 2Audio-HDSWEB", WEB2),
        ("Shanghai Wonton 2025 1080p WEB-DL AAC H 265 2Audio-Pure@HDSWEB", WEB2),
        ("Yin Shi Ying Xiong 2026 1080p WEB-DL H 264 AAC-PTerWEB", WEB2),
        ("The Beekeeper 2024 1080p BluRay x264 Atmos TrueHD7.1-WiKi", BD1),
        ("The.World.at.War.1973.BluRay.1080p.x265.10bit.MNHD-FRDS.mkv", BD1),
        ("Zog 2018 1080p BluRay DD5 1 x264-PTer", BD1),
        ("61.2001.BluRay.720p.DTS.x264-CHD", BD2),
        ("John.Wick.Chapter.4.2023.BluRay.1080p.DD5.1.x264-MTeam[TGx]", BD2),
        ("Bugonia.2025.2160p.iTunes.WEB-DL.DDP.5.1.Atmos.H.265-DreamHD", REPOST),
        ("The.Hack.S01.1080p.Stan.WEB-DL.DDP.5.1.H.264-BlackTV", REPOST),
    ],
)
def test_real_titles(app: str, title: str, expected: str) -> None:
    assert _names(app, title) == {expected}


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
@pytest.mark.parametrize(
    "title",
    [
        # 片名里恰好有组名
        "Beauty.and.the-Beast.2017.1080p.WEB-DL.DDP5.1.H.264-NTb",
        "Huawei.Story.S01E01.1080p.NF.WEB-DL.DDP5.1.H.264-FLUX",
        # 名字相近的其他组
        "Alien.1979.720p.BluRay.x264-HDSpace",
        "Gold.2016.1080p.BluRay.x264-CHDXX",
    ],
)
def test_other_titles_are_left_alone(app: str, title: str) -> None:
    assert _names(app, title) == set()


def test_low_quality_list_only_drops_chinese_groups() -> None:
    patterns = _patterns("radarr")
    groups = patterns[LQ]

    assert {"^(YIFY)$", "^(PSA)$", "^(RARBG)$"} <= set(groups)
    for name in ("CHD", "WiKi", "FRDS", "MTeam", "beAst", "HDS"):
        assert not any(re.search(pattern, name, re.IGNORECASE) for pattern in groups)
    assert patterns[LQ_TITLE]
    assert not any("HHWEB" in pattern for pattern in patterns[LQ_TITLE])


def test_doc_matches_the_formats() -> None:
    text = DOC.read_text("utf-8")
    formats = [*_load("sonarr"), *_load("radarr")]

    mentioned = set(re.findall(r"tv-movie-zh-(?:sonarr|radarr)-cf-[a-z0-9-]+", text))
    assert mentioned == {item["trash_id"] for item in formats}
    for item in formats:
        assert f"| {item['name']} | {item['trash_scores']['default']:+d} |" in text
