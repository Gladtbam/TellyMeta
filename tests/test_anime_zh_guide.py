"""中文动漫配置：生成物最新、能被程序读取，并能正确识别真实的发布名。"""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.build_anime_zh_guide import build
from services.trash_guides.guide import AppGuide, GuideFormat, parse_guide

ROOT = Path(__file__).resolve().parents[1] / "guides" / "anime-zh"
JAPANESE, CHINESE = "Japanese", "Chinese"
# 各应用中的片源编号，与生成脚本相互独立，用来发现写错的编号
SOURCES = {
    "sonarr": {"bluray": 6, "webrip": 4, "other": 1},
    "radarr": {"bluray": 9, "webrip": 8, "other": 6},
}


@pytest.fixture(scope="module")
def guide() -> dict[str, AppGuide]:
    documents = {
        path.relative_to(ROOT).as_posix(): path.read_bytes()
        for path in ROOT.rglob("*.json")
    }
    parsed = parse_guide(documents, "0" * 40, datetime.now(UTC))
    return {"sonarr": parsed.sonarr, "radarr": parsed.radarr}


def _matches(item: GuideFormat, app: str, title: str, original: str) -> bool:
    """按 Sonarr/Radarr 的规则判断：同类条件任一命中即可，必需条件须全部满足。"""
    is_chinese = re.search(r"简|繁|字幕|\[(?:CH[ST]|BIG5|GB)\]", title)
    language = CHINESE if is_chinese else original
    if re.search(r"BDRip|BluRay", title, re.IGNORECASE):
        source = SOURCES[app]["bluray"]
    elif re.search(r"WebRip", title, re.IGNORECASE):
        source = SOURCES[app]["webrip"]
    else:
        source = SOURCES[app]["other"]

    results: dict[str, list[tuple[bool, bool]]] = {}
    for condition in item.specifications:
        value = condition.fields["value"]
        match condition.implementation:
            case "ReleaseTitleSpecification":
                hit = re.search(value, title, re.IGNORECASE) is not None
            case "SourceSpecification":
                hit = source == value
            case "LanguageSpecification":
                assert value == -2
                hit = language == original
            case other:
                raise AssertionError(f"未处理的条件：{other}")
        results.setdefault(condition.implementation, []).append(
            (hit != condition.negate, condition.required)
        )
    return all(
        any(hit for hit, _ in group) and all(hit for hit, required in group if required)
        for group in results.values()
    )


def _names(guide: AppGuide, app: str, title: str, original: str = JAPANESE) -> set[str]:
    return {f.name for f in guide.formats.values() if _matches(f, app, title, original)}


def _score(guide: AppGuide, app: str, score_set: str, title: str) -> int:
    return sum(
        item.score(score_set)
        for item in guide.formats.values()
        if _matches(item, app, title, JAPANESE)
    )


def test_generated_files_are_current() -> None:
    files = build()

    stale = [p.name for p, text in files.items() if p.read_text("utf-8") != text]
    extra = [p.name for p in (ROOT / "docs").rglob("*.json") if p not in files]

    assert not stale, "请运行 uv run python -m scripts.build_anime_zh_guide"
    assert not extra


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
def test_profiles_are_consistent(guide: dict[str, AppGuide], app: str) -> None:
    current = guide[app]
    [size] = current.sizes.values()
    sized = {limit.quality for limit in size.qualities}

    assert len(current.profiles) == 3
    for profile in current.profiles.values():
        assert profile.cutoff in {item.name for item in profile.items if item.allowed}
        qualities = [name for item in profile.items for name in item.items]
        assert len(qualities) == len(set(qualities))
        assert set(qualities) <= sized
        assert set(profile.formatItems.values()) == set(current.formats)
        assert profile.language == ("Any" if app == "radarr" else None)
    names = [item.name for item in current.formats.values()]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
def test_ids_are_marked_as_our_own(guide: dict[str, AppGuide], app: str) -> None:
    """ID 不能像官方的，也不能与官方重复，否则会覆盖用户那里的官方格式。"""
    current = guide[app]
    ids = [*current.formats, *current.profiles]

    assert ids
    assert all(re.fullmatch(rf"anime-zh-{app}-[a-z0-9-]+", item) for item in ids)


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
@pytest.mark.parametrize(
    ("title", "expected", "unexpected"),
    [
        (
            (
                "[喵萌奶茶屋&LoliHouse] 杖与剑的魔剑谭 / Tsue to Tsurugi no Wistoria - 24 "
                "[WebRip 1080p HEVC-10bit AAC][简繁日内封字幕][END]"
            ),
            {"字幕组 T2", "WEB 压制 LoliHouse", "简体字幕", "繁体字幕", "内封字幕"},
            {"无中文字幕"},
        ),
        (
            (
                "[Nekomoe kissaten&LoliHouse] Tsue to Tsurugi no Wistoria - 24 "
                "[WebRip 1080p HEVC-10bit AAC ASSx2]"
            ),
            {"字幕组 T2", "WEB 压制 LoliHouse", "简体字幕", "繁体字幕", "内封字幕"},
            {"无中文字幕"},
        ),
        (
            "[LoliHouse] Kanteishi (Kari) [01-12 合集][WebRip 1080p HEVC-10bit AAC][无中字]",
            {"无中文字幕"},
            {"简体字幕", "繁体字幕"},
        ),
        (
            "[北宇治字幕组] 漩涡 / Uzumaki [01][WebRip][HEVC_AAC][简日内嵌]",
            {"字幕组 T3", "简体字幕"},
            {"标清 WebRip", "无中文字幕"},
        ),
        (
            "[某组] 测试 / Test - 01 [WebRip 854x480 AVC AAC][CHS]",
            {"标清 WebRip", "简体字幕"},
            set(),
        ),
        (
            "[VCB-Studio] 测试 / Test 10-bit 1080p HEVC BDRip [Fin]",
            {"蓝光压制 T1", "蓝光片源", "无中文字幕"},
            set(),
        ),
        (
            "[喵萌奶茶屋&VCB-Studio] Girls Band Cry 10-bit 1080p HEVC BDRip [Fin]",
            {"蓝光压制 T1", "蓝光片源", "字幕组 T2"},
            {"无中文字幕"},
        ),
        (
            "Raise wa Tanin ga Ii 2024 S01E01-[1080p][BDRIP][x265.OPUS]",
            {"蓝光压制 小体积", "简体字幕", "繁体字幕"},
            {"无中文字幕", "AV1 编码"},
        ),
        (
            "[KTXP][Grand_Blue_Dreaming_S3][01v3][GB_CN][AV1_opus][1080p]",
            {"AV1 编码", "简体字幕", "字幕组 有争议", "修正版 v3"},
            {"无中文字幕"},
        ),
        (
            "[极影字幕社] Bleach Sennen Kessen-hen Soukoku-tan - 31 GB MP4_1080P",
            {"简体字幕", "字幕组 有争议"},
            {"无中文字幕"},
        ),
        ("[某组] Test - 01 [1080p] 31 GB", {"无中文字幕"}, {"简体字幕"}),
        (
            "【10月】学生会也有洞！ 11【TV放送版】.mp4",
            {"简体字幕", "繁体字幕"},
            {"无中文字幕"},
        ),
        ("【10月】番组预告合集.mp4", {"无中文字幕"}, {"简体字幕"}),
        (
            "[悠] JOJO的奇妙冒险 - 10 - [1080p HEVC][CHS_JP][简日内嵌]",
            {"字幕组 T3", "简体字幕"},
            set(),
        ),
        (
            "[Dynamis One] Test - 12 (Baha 1920x1080 AVC AAC MP4) [5F60E9C7]",
            {"官方字幕搬运", "繁体字幕"},
            {"无中文字幕"},
        ),
        (
            "[Dynamis One] Test - 12 (CR 1920x1080 AVC AAC MKV) [C3E62544]",
            {"无中文字幕"},
            {"官方字幕搬运"},
        ),
        ("[SubsPlease] Test - 01 (1080p) [ABCDEF12]", {"无中文字幕"}, {"简体字幕"}),
        (
            (
                "[jibaketa合成&音頻壓制][TVB粵語]安妮·雪莉 / Anne Shirley - 14 "
                "[粵語+內封繁體中文字幕][WEB 1920x1080 AVC AAC SRT TVB YUE CHT]"
            ),
            {"中文配音", "繁体字幕"},
            {"无中文字幕"},
        ),
        (
            (
                "[jibaketa合成][代理商粵語]Gachiakuta / 咔嗒咔嗒 - 20 "
                "[粵日雙語+內封繁體中文字幕](WEB 1920x1080 AVC AACx2 SRT Ani-One)"
            ),
            {"繁体字幕", "双语字幕"},
            {"中文配音"},
        ),
        (
            "[沸班亚马制作组] 青之箱 第二季 - 04 [NF WebRip AI2160p H265][简繁内封字幕]",
            {"AI 拉伸", "官方字幕搬运"},
            {"无中文字幕"},
        ),
        (
            "[沸羊羊制作] 青之箱 / Ao no Hako - 09 [NF WebRip 1080p][官方简繁内封字幕]",
            {"官方字幕搬运", "简体字幕"},
            {"AI 拉伸"},
        ),
        (
            "[無声工房] S 級開外掛魔術師冒險錄 / Test - 09 [1080p][CHT]",
            {"繁体字幕"},
            {"外挂字幕"},
        ),
        ("[某组] 梦幻之星空 / Test - 01 [1080p][CHT]", {"繁体字幕"}, {"字幕组 T3"}),
        (
            "[星] 间谍过家家 - 02 - [简日双语][1080P][WEBrip][MP4]",
            {"字幕组 T3", "简体字幕"},
            set(),
        ),
        # 以下都是种子内的文件名，只写英文组名，有的也不写字幕语言
        (
            "[Mabors] Ookami to Koushinryou - 06 [1080p][HEVC].mp4",
            {"字幕组 T3"},
            {"无中文字幕"},
        ),
        (
            "[XKsub][Yofukashi no Uta S2][08][CHS_JAP][1080P][WEBrip][MP4].mp4",
            {"字幕组 T3", "简体字幕"},
            {"无中文字幕"},
        ),
        (
            "[DHR][Uma Musume S2][05][BIG5][720P][AVC_AAC].mp4",
            {"字幕组 T3", "繁体字幕"},
            {"无中文字幕"},
        ),
        (
            "[DHR-Raws][Moshidora][Vol.1-Vol.5][BDRip][1080P][AVC_P10_FLAC][Final]",
            {"无中文字幕"},
            {"字幕组 T3"},
        ),
        (
            "[MH&FZSD&VCB-Studio] Princess Principal [01][Ma10p_1080p][x265_flac].mkv",
            {"字幕组 T3", "蓝光压制 T1"},
            {"无中文字幕"},
        ),
        (
            "[POPGO][Mobile_Suit_Gundam][07][1080p][HEVC][Webrip](11A76DDC).mkv",
            {"字幕组 T3"},
            {"无中文字幕"},
        ),
        (
            "[WMSUB_New Year Present][Detective Conan][1187][GB][2160P].mp4",
            {"简体字幕"},
            {"无中文字幕", "字幕组 T3"},
        ),
    ],
)
def test_real_releases(
    guide: dict[str, AppGuide],
    app: str,
    title: str,
    expected: set[str],
    unexpected: set[str],
) -> None:
    names = _names(guide[app], app, title)

    assert expected <= names
    assert not unexpected & names


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
def test_chinese_animation_is_not_treated_as_dub(
    guide: dict[str, AppGuide], app: str
) -> None:
    names = _names(guide[app], app, "[仙逆][第78集][国语中字][WEB-MKV][1080P]", CHINESE)

    assert not {"中文配音", "无中文字幕"} & names


@pytest.mark.parametrize("app", ["sonarr", "radarr"])
def test_ranking_prefers_language_then_bluray_then_group(
    guide: dict[str, AppGuide], app: str
) -> None:
    ranked = [
        "[SweetSub] Test - 01 [BDRip 1080p][简日双语]",
        "[SweetSub] Test - 01 [WebRip 1080p][简日双语]",
        "[桜都字幕组] Test [01][WebRip][1080p][简体内嵌]",
        "[某字幕组] Test [01][WebRip][1080p][简体内嵌]",
        "[千夏字幕组][Test][01][1080p][繁體]",
        "[ANi] Test - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]",
        "[VCB-Studio] Test 10-bit 1080p HEVC BDRip [Fin]",
    ]
    scores = [_score(guide[app], app, "zh-hans", title) for title in ranked]

    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == len(scores)
    minimum = {p.minFormatScore for p in guide[app].profiles.values()}
    assert minimum == {-1000}
    assert scores[-2] > -1000 > scores[-1]
