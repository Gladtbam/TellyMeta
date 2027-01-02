"""由 guides/anime-zh/groups.toml 生成自定义格式、质量配置和文档中的表格。

用法：
    uv run python -m scripts.build_anime_zh_guide          重新生成
    uv run python -m scripts.build_anime_zh_guide --check  只检查生成物是否最新
"""

import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
ROOT = ROOT_DIR / "guides" / "anime-zh"
DOCS = ROOT_DIR / "docs" / "usage"
APPS = ("sonarr", "radarr")
BLOCK = -10000

type Json = dict[str, Any]

# 各应用中「蓝光」与「WebRip」片源的编号
BLURAY = {"sonarr": (6, 7), "radarr": (9,)}
WEBRIP = {"sonarr": 4, "radarr": 8}
ORIGINAL_LANGUAGE = -2

PROFILES = {
    "zh-hans": "[动漫] 简体中文 1080p",
    "zh-hant": "[動漫] 繁體中文 1080p",
    "zh-bd": "[动漫] 蓝光收藏 1080p",
}

# ───────────── 正则 ─────────────

# .NET 的 \b 把汉字和下划线当作单词字符，`AV1_opus`、`字幕组CHS` 都会漏掉
_L = r"(?<![a-z0-9])"
_R = r"(?![a-z0-9])"

HANS = {
    "中文标记": (
        r"[简簡](?:[体體中日英繁]|\s*[／/&]\s*繁)|繁[体體]?\s*[／/&]?\s*[简簡]"
        r"|[\[【(（]\s*[简簡]\s*[\]】)）]"
    ),
    "英文标记": (
        rf"{_L}(?:CHS|zh-?(?:Hans|CN)|JP(?:N_?)?SC|SC[_&]TC)(?:[_&]?(?:JPN?|JAP))?{_R}"
        # Sonarr 会把集数挪到「GB」前面，`31 GB MP4` 是第 31 集简体，不是体积
        rf"|(?<!\d)(?<!\d\s){_L}GB{_R}|{_L}GB(?:[_&](?:CN|JPN?|MP4|BIG5)|(?=\s(?:MP4|1080|720))){_R}"
        rf"|{_L}(?:CHT|JPN)[_& ]CHS{_R}"
    ),
}
HANT = {
    "中文标记": (
        r"繁(?:[体體中日英简簡]|\s*[／/&]\s*[简簡])|[简簡][体體]?\s*[／/&]?\s*繁"
        r"|[\[【(（]\s*繁\s*[\]】)）]"
    ),
    "英文标记": (
        rf"{_L}(?:CHT|BIG5|zh-?(?:Hant|TW|HK)|JP(?:N_?)?TC|SC[_&]TC)"
        rf"(?:[_&]?(?:JPN?|JAP|MP4))?{_R}|{_L}(?:CHS|JPN)[_& ]CHT{_R}"
    ),
    "巴哈姆特片源": rf"[\[(（]Baha{_R}",
}
# 只写字幕轨数量，或 CHI_JPN、JPCN 这类不分简繁的写法，实际都是简繁双轨；
# 「【10月】番名 12.mp4」是一位不署名发布者的文件名，标题里都写着「简／繁」
DUAL_TRACK = (
    rf"{_L}(?:(?:ASS|SRT|PGS)x2|CHI[_&]JPN?|JPCN){_R}"
    r"|^【\d{1,2}月】.*\s\d+(?:（完结）)?(?:【[^】]*】)?(?:\.\w+)?$"
)
NO_SUB = r"[无無](?:中文|[对對]白)?字幕|[无無]中[字文]|生肉"
GENERIC_ZH = (
    rf"^(?!.*(?:{NO_SUB})).*"
    r"(?:中字|中文字幕|中[日英][双雙][语語]|字幕[组組社]|[汉漢]化|翻[译譯][组組])"
)


def _pattern(group: Json) -> str:
    """把组名写法合并成一条正则，英文写法加上边界。"""
    parts = list(group.get("regex", []))
    for text in group.get("match", []):
        escaped = re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)
        left = _L if re.match(r"[A-Za-z0-9]", text) else ""
        right = _R if re.search(r"[A-Za-z0-9]$", text) else ""
        parts.append(f"{left}{escaped}{right}")
    return "|".join(parts)


# ───────────── 自定义格式 ─────────────


def _title(name: str, value: str, *, negate: bool = False) -> Json:
    return {
        "name": name,
        "implementation": "ReleaseTitleSpecification",
        "negate": negate,
        "required": negate,
        "fields": {"value": value},
    }


def _source(name: str, value: int, *, required: bool = False) -> Json:
    return {
        "name": name,
        "implementation": "SourceSpecification",
        "negate": False,
        "required": required,
        "fields": {"value": value},
    }


def _id(*parts: str) -> str:
    """本项目自己的 ID。字段名 trash_id 由 TRaSH Guides 的格式规定，不能改。"""
    return "-".join(("anime-zh", *parts))


def _groups(data: Json, role: str, tier: int | None = None) -> list[Json]:
    return [
        _title(group["name"], _pattern(group))
        for group in data["group"]
        if group["role"] == role and (tier is None or group.get("tier") == tier)
    ]


def _known_subs(data: Json) -> str:
    """文件名常不写字幕语言，靠组名认出一定带中文字幕的发布。"""
    known = [g for g in data["group"] if g["role"] in ("sub", "official", "small")]
    return rf"^(?!.*(?:{NO_SUB})).*(?:{'|'.join(_pattern(g) for g in known)})"


def _formats(data: Json, app: str) -> list[tuple[str, str, Json, list[Json]]]:
    """返回 (文件名, 显示名, 分数, 条件)。分数为 {配置: 分数}，缺省项为 0。"""

    def scores(hans: int, hant: int, bd: int) -> Json:
        return {"zh-hans": hans, "zh-hant": hant, "zh-bd": bd}

    def every(value: int) -> Json:
        return scores(value, value, value)

    hans = [_title(name, value) for name, value in HANS.items()]
    hant = [_title(name, value) for name, value in HANT.items()]
    # 有些组的文件名不写语言，但固定同时带简繁字幕
    fixed = [r for g in data["group"] for r in g.get("dual", [])]
    dual = _title("简繁双轨", "|".join([DUAL_TRACK, *fixed]))
    original = {
        "name": "不是原声",
        "implementation": "LanguageSpecification",
        "negate": True,
        "required": True,
        "fields": {"value": ORIGINAL_LANGUAGE},
    }
    dub = (
        r"(?:[国國粤粵][语語配]|中配|台配|中文配音|[汉漢][语語]配音)"
        rf"(?!.*(?:[国國粤粵]日|日[国國粤粵]))|{_L}YUE{_R}"
    )
    sd = r"(?<![a-z0-9])(?:480|576)[pi]|\d{3,4}\s?[x×]\s?(?:480|576)(?!\d)"
    ai = (
        r"AI\s?(?:MAX)?\s?(?:2160|4K|[超增修])|(?<!\d)4320p|[补補][帧幀]"
        r"|(?<![a-z])(?:Upscaled?|(?:R-)?ESRGAN)(?![a-z])|超分辨?率?"
    )
    machine = r"[机機][翻译譯]|AI\s?(?:中字|字幕|翻|[乱亂]?[译譯])|大肥[鱼魚]翻"

    # 简体、繁体配置的取舍：先看语言，再看是否蓝光，最后看字幕组与压制组
    formats = [
        ("sub-tier-01", "字幕组 T1", scores(300, 300, 100), _groups(data, "sub", 1)),
        ("sub-tier-02", "字幕组 T2", scores(200, 200, 60), _groups(data, "sub", 2)),
        ("sub-tier-03", "字幕组 T3", scores(100, 100, 30), _groups(data, "sub", 3)),
        (
            "sub-disputed",
            "字幕组 有争议",
            scores(-50, -50, -20),
            _groups(data, "sub", 0),
        ),
        (
            "web-encoder",
            "WEB 压制 LoliHouse",
            scores(200, 200, 60),
            _groups(data, "web"),
        ),
        ("official-sub", "官方字幕搬运", scores(50, 50, 0), _groups(data, "official")),
        (
            "bluray",
            "蓝光片源",
            scores(300, 300, 0),
            [_source(f"蓝光 {value}", value) for value in BLURAY[app]],
        ),
        ("bd-tier-01", "蓝光压制 T1", scores(200, 200, 1000), _groups(data, "bd", 1)),
        ("bd-tier-02", "蓝光压制 T2", scores(150, 150, 700), _groups(data, "bd", 2)),
        ("bd-tier-03", "蓝光压制 T3", scores(100, 100, 400), _groups(data, "bd", 3)),
        ("bd-small", "蓝光压制 小体积", scores(50, 50, 100), _groups(data, "small")),
        ("bd-low", "蓝光压制 不推荐", scores(-350, -350, -300), _groups(data, "low")),
        ("sub-hans", "简体字幕", scores(350, 0, 50), [*hans, dual]),
        ("sub-hant", "繁体字幕", scores(0, 350, 50), [*hant, dual]),
        (
            "sub-soft",
            "内封字幕",
            every(20),
            [
                _title("中文标记", r"[内內][封挂掛]"),
                _title(
                    "英文标记",
                    rf"{_L}(?:(?:ASS|SRT|PGS)x\d|Multi-Subs|CHI[_&]JPN?|JPCN|JPSC_JPTC"
                    rf"|(?:CHS|GB|SC)(?:_JP)?[_& ](?:CHT|BIG5|TC)(?:_JP)?){_R}",
                ),
            ],
        ),
        (
            "sub-bilingual",
            "双语字幕",
            every(0),
            [
                _title("中文标记", r"[简簡繁]日|[双雙][语語]"),
                _title(
                    "英文标记",
                    rf"{_L}(?:CH[STI]|GB|BIG5)[_&](?:JPN?|JAP){_R}|{_L}JPN?_?(?:[ST]C|CN|CH[ST]){_R}",
                ),
            ],
        ),
        (
            "sub-external",
            "外挂字幕",
            scores(-50, -50, 0),
            # 番名里也会出现「开外挂」，只认字幕标记
            [
                _title(
                    "外挂",
                    r"[简簡繁中日英语語体體幕]\s*外[挂掛]|外[挂掛]\s*(?:[简簡繁中官字]|[\]】)）])",
                )
            ],
        ),
        (
            "no-chinese-sub",
            "无中文字幕",
            scores(BLOCK, BLOCK, 0),
            [
                *(
                    _title(f"不含 简体 {s['name']}", s["fields"]["value"], negate=True)
                    for s in hans
                ),
                *(
                    _title(f"不含 繁体 {s['name']}", s["fields"]["value"], negate=True)
                    for s in hant
                ),
                _title("不含 简繁双轨", dual["fields"]["value"], negate=True),
                _title("不含 中文字幕字样", GENERIC_ZH, negate=True),
                _title("不是已知的中文组", _known_subs(data), negate=True),
            ],
        ),
        ("machine-translated", "机翻字幕", every(BLOCK), [_title("机翻", machine)]),
        (
            "chinese-dub",
            "中文配音",
            every(BLOCK),
            [_title("国语或粤语", dub), original],
        ),
        ("ai-upscaled", "AI 拉伸", every(BLOCK), [_title("AI 拉伸", ai)]),
        ("av1", "AV1 编码", every(BLOCK), [_title("AV1", rf"{_L}AV1{_R}")]),
        (
            "bd-disc",
            "蓝光原盘",
            every(BLOCK),
            [_title("原盘", rf"{_L}(?:BDMV|BDISO|DVDISO){_R}|原[盘盤]")],
        ),
        (
            "webrip-sd",
            "标清 WebRip",
            every(BLOCK),
            [
                {**_title("480p 或 576p", sd), "required": True},
                _source("WebRip", WEBRIP[app], required=True),
            ],
        ),
        (
            "uncensored",
            "无修正",
            every(0),
            [
                _title(
                    "无修正",
                    r"[无無]修|[规規]制解除|未[删刪][减減]|[无無][圣聖]光|(?<![a-z])Uncen(?:sored)?(?![a-z])",
                )
            ],
        ),
    ]
    for number, value in enumerate((-51, 1, 2, 3, 4)):
        name = f"{'修正版' if number else '抢先版'} v{number}"
        pattern = rf"(?<![a-z])v{number}{_R}"
        formats.append((f"v{number}", name, every(value), [_title(name, pattern)]))
    if app == "radarr":
        cam = rf"[枪槍]版|{_L}(?:HD-?(?:CAM|TS)|CAMRip|TELESYNC){_R}"
        formats.append(("cam", "枪版", every(BLOCK), [_title("枪版", cam)]))
    return formats


# ───────────── 质量配置、体积与命名 ─────────────


def _profile(app: str, key: str, format_ids: dict[str, str]) -> Json:
    remux = "Bluray-1080p Remux" if app == "sonarr" else "Remux-1080p"
    web = ["HDTV-1080p", "WEBRip-1080p", "WEBDL-1080p"]
    # 没写分辨率的 WebRip（如北宇治字幕组）会被识别成 WEBRip-480p
    unlabeled = "WEBRip-480p"
    if key == "zh-bd":
        top = [
            {"name": "Bluray 1080p", "allowed": True, "items": [remux, "Bluray-1080p"]},
            {"name": "WEB 1080p", "allowed": True, "items": [*web, unlabeled]},
        ]
    else:
        items = [remux, "Bluray-1080p", *web, unlabeled]
        top = [{"name": "1080p", "allowed": True, "items": items}]
    hd = ["Bluray-720p", "HDTV-720p", "WEBRip-720p", "WEBDL-720p"]
    sd = ["Bluray-576p", "Bluray-480p", "WEBDL-480p", "DVD", "SDTV"]
    profile: Json = {
        "trash_id": _id(app, "profile", key),
        "name": PROFILES[key],
        "trash_score_set": key,
        "trash_quality_definition": {"anime": _id(app, "size")},
        "upgradeAllowed": True,
        "cutoff": top[0]["name"],
        "minFormatScore": -1000,
        "cutoffFormatScore": 10000,
        "minUpgradeFormatScore": 1,
        "items": [
            *top,
            {"name": "720p", "allowed": True, "items": hd},
            {"name": "SD", "allowed": True, "items": sd},
        ],
        "formatItems": format_ids,
    }
    if app == "radarr":
        # 「Original」会拒绝标着中文字幕的日本电影
        profile["language"] = "Any"
        del profile["trash_quality_definition"]
    return profile


def _size(app: str) -> Json:
    names = [
        *("SDTV", "WEBRip-480p", "WEBDL-480p", "DVD", "Bluray-480p", "Bluray-576p"),
        *("HDTV-720p", "WEBRip-720p", "WEBDL-720p", "Bluray-720p"),
        *("HDTV-1080p", "WEBRip-1080p", "WEBDL-1080p", "Bluray-1080p"),
        "Bluray-1080p Remux" if app == "sonarr" else "Remux-1080p",
    ]
    # 片长较短或 HEVC 小体积的正常发布低至 4 MB/分钟，下限取 3
    top = 1000 if app == "sonarr" else 2000
    limits = {"min": 3, "preferred": top - 5, "max": top}
    return {
        "trash_id": _id(app, "size"),
        "type": "anime-zh",
        "qualities": [{"quality": name, **limits} for name in names],
    }


_INFO = (
    "{[Quality Full]}{[Mediainfo AudioCodec}{ Mediainfo AudioChannels]}"
    "{MediaInfo AudioLanguages}{MediaInfo SubtitleLanguages}"
    "[{Mediainfo VideoCodec }{MediaInfo VideoBitDepth}bit]{-Release Group}"
)


def _naming(app: str) -> Json:
    """方案名带 zh，与 TRaSH Guides 一起使用时不会覆盖官方方案。"""
    if app == "sonarr":
        head = "{Series CleanTitleWithoutYear} {(Series Year)}"
        episode = " - {Episode CleanTitle:60} "
        return {
            "season": {"zh": "Season {season:00}"},
            "series": {
                "zh": head,
                "zh-emby-tvdb": f"{head} [tvdb-{{TvdbId}}]",
                "zh-jellyfin-tvdb": f"{head} [tvdbid-{{TvdbId}}]",
                "zh-plex-tvdb": f"{head} {{tvdb-{{TvdbId}}}}",
            },
            "episodes": {
                "standard": {
                    "zh": f"{head} - S{{season:00}}E{{episode:00}}{episode}{_INFO}"
                },
                "daily": {"zh": f"{head} - {{Air-Date}}{episode}{_INFO}"},
                "anime": {
                    "zh": f"{head} - S{{season:00}}E{{episode:00}}"
                    f" - {{absolute:000}}{episode}{_INFO}"
                },
            },
        }
    title = "{Movie CleanTitle:ZH}"
    return {
        "folder": {
            "zh": f"{title} ({{Release Year}})",
            "zh-emby-tmdb": f"{title} ({{Release Year}}) [tmdb-{{TmdbId}}]",
            "zh-jellyfin-tmdb": f"{title} ({{Release Year}}) [tmdbid-{{TmdbId}}]",
            "zh-plex-tmdb": f"{title} ({{Release Year}}) {{tmdb-{{TmdbId}}}}",
        },
        "file": {"zh": f"{title} {{(Release Year)}} - {{{{Edition Tags}}}} {_INFO}"},
    }


# ───────────── 文档表格 ─────────────

NOTES = {
    "sub-tier-01": "分级见组名页，下同",
    "sub-disputed": "只轻微降分，不屏蔽",
    "web-encoder": "与字幕组合作时两项相加",
    "official-sub": "ANi、天月、Nix-Raws 等，更新快",
    "bluray": "蓝光配置靠画质排序，不需要加分",
    "bd-small": "7³ACG",
    "bd-low": "DBD-Raws",
    "sub-hans": "含简繁双轨",
    "sub-hant": "含简繁双轨",
    "sub-bilingual": "默认只作标记，按喜好加分",
    "no-chinese-sub": "蓝光配置不要求字幕",
    "machine-translated": "只认标题写明的",
    "chinese-dub": "国语、粤语配音的日本动画；不影响国漫和双语音轨",
    "ai-upscaled": "AI2160p、4320p 等",
    "av1": "设备支持 AV1 时改成 0",
    "bd-disc": "BDMV、ISO，无法直接导入",
    "webrip-sd": "只屏蔽写明 480p、576p 的 WebRip",
    "uncensored": "默认只作标记，按喜好加分",
    "cam": "仅 Radarr",
    "v0": "赶在正式版之前的发布",
    "v1": "同分时优先更新的修正版，下同",
}


def _score_table(data: Json) -> str:
    lines = [
        "| 自定义格式 | 简体 | 繁體 | 蓝光 | 说明 |",
        "| :--- | ---: | ---: | ---: | :--- |",
    ]
    for slug, name, scores, _ in _formats(data, "radarr"):
        cells = [f"{scores[key]:+d}" if scores[key] else "0" for key in PROFILES]
        lines.append(f"| {name} | {' | '.join(cells)} | {NOTES.get(slug, '')} |")
    return "\n".join(lines)


def _group_table(data: Json) -> str:
    sources = data["sources"]
    lines: list[str] = []

    def cell(group: Json) -> str:
        names = [f"`{n}`" for n in group.get("match", []) if n != group["name"]]
        points = [
            f"[{label}]({sources[key]['url']}) {group[key]:+d}".replace("+0", "0")
            for key, label in (("s1", "S1"), ("maj", "横评"))
            if key in group
        ]
        short = {
            "s1": "S1",
            "maj": "横评",
            "sommio": "异闻录",
            "hupu": "虎扑",
            "dews": "甜酱",
        }
        for ref in group.get("refs", []):
            points.append(f"[{short.get(ref, '讨论帖')}]({sources[ref]['url']})")
        columns = (
            group["name"],
            "、".join(names),
            "、".join(points),
            group.get("note", ""),
        )
        return f"| {' | '.join(column or '—' for column in columns)} |"

    sections: list[tuple[str, str, int | None]] = [
        ("字幕组 T1", "sub", 1),
        ("字幕组 T2", "sub", 2),
        ("字幕组 T3", "sub", 3),
        ("字幕组：评价有争议", "sub", 0),
        ("字幕组：资料不足", "sub", None),
        ("WEB 压制", "web", None),
        ("蓝光压制 T1", "bd", 1),
        ("蓝光压制 T2", "bd", 2),
        ("蓝光压制 T3", "bd", 3),
        ("小体积蓝光", "small", None),
        ("不推荐的蓝光", "low", None),
        ("官方字幕搬运", "official", None),
    ]
    for title, role, tier in sections:
        rows = [g for g in data["group"] if g["role"] == role and g.get("tier") == tier]
        lines += [f"### {title}", ""]
        if role == "sub" and tier is None:
            lines += [
                "能认出是中文字幕组，但找不到足够的公开评价，不加分也不减分。",
                "",
            ]
        lines += ["| 组名 | 其他写法 | 依据 | 说明 |", "| --- | --- | --- | --- |"]
        lines += [cell(group) for group in rows]
        lines.append("")
    return "\n".join(lines).strip()


# ───────────── 输出 ─────────────


_TABLE_START = "<!-- 以下表格由 scripts/build_anime_zh_guide.py 生成 -->"
_TABLE_END = "<!-- 表格结束 -->"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def build() -> dict[Path, str]:
    """返回全部生成物：{路径: 内容}。"""
    data = tomllib.loads((ROOT / "groups.toml").read_text("utf-8"))
    files: dict[Path, str] = {}
    kinds = {
        "custom_formats": "cf",
        "qualities": "quality-size",
        "naming": "naming",
        "quality_profiles": "quality-profiles",
        "custom_format_groups": "cf-groups",
        "quality_profile_groups": "quality-profile-groups",
    }
    metadata: Json = {
        app: {
            **{kind: [f"docs/json/{app}/{name}"] for kind, name in kinds.items()},
            "conflicts": [f"docs/json/{app}/conflicts.json"],
        }
        for app in APPS
    }
    files[ROOT / "metadata.json"] = _dump({"json_paths": metadata})

    for app in APPS:
        base = ROOT / "docs" / "json" / app
        ids: dict[str, str] = {}
        for slug, name, scores, specifications in _formats(data, app):
            ids[name] = _id(app, "cf", slug)
            files[base / "cf" / f"{slug}.json"] = _dump(
                {
                    "trash_id": ids[name],
                    "trash_scores": {"default": 0, **scores},
                    "name": name,
                    "includeCustomFormatWhenRenaming": False,
                    "specifications": specifications,
                }
            )

        profiles = {key: _profile(app, key, ids) for key in PROFILES}
        for key, profile in profiles.items():
            files[base / "quality-profiles" / f"{key}.json"] = _dump(profile)
        members = {p["name"]: p["trash_id"] for p in profiles.values()}
        files[base / "quality-profile-groups" / "groups.json"] = _dump(
            [
                {
                    "name": "中文动漫",
                    "profiles": {k: p["trash_id"] for k, p in profiles.items()},
                }
            ]
        )
        files[base / "cf-groups" / "optional.json"] = _dump(
            {
                "name": "[可选] 个人偏好",
                "trash_id": _id(app, "group", "optional"),
                "trash_description": "默认 0 分，只作标记。想优先下载时，自行改成正分。",
                "custom_formats": [
                    {"name": name, "trash_id": ids[name], "required": False}
                    for name in ("双语字幕", "无修正")
                ],
                "quality_profiles": {"include": members},
            }
        )
        files[base / "quality-size" / "anime.json"] = _dump(_size(app))
        files[base / "naming" / f"{app}-naming.json"] = _dump(_naming(app))
        files[base / "conflicts.json"] = _dump({"custom_formats": []})

    tables = {
        "anime-zh.md": _score_table(data),
        "anime-zh-groups.md": _group_table(data),
    }
    for name, table in tables.items():
        before, start, rest = (DOCS / name).read_text("utf-8").partition(_TABLE_START)
        _, end, after = rest.partition(_TABLE_END)
        if not (start and end):
            raise ValueError(f"{name} 缺少表格标记")
        files[DOCS / name] = f"{before}{start}\n\n{table}\n\n{end}{after}"
    return files


def main() -> int:
    files = build()
    stale = [
        p for p, text in files.items() if not p.exists() or p.read_text("utf-8") != text
    ]
    extra = [p for p in (ROOT / "docs").rglob("*.json") if p not in files]
    if "--check" in sys.argv[1:]:
        for path in (*stale, *extra):
            print(f"需要重新生成：{path}")
        return 1 if stale or extra else 0
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
    for path in extra:
        print(f"多余的文件，请确认后删除：{path}")
    print(f"共 {len(files)} 个文件，更新 {len(stale)} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
