"""比较指南与 Sonarr / Radarr 的当前配置，得出需要写入的改动。

只做计算，不访问网络和数据库。服务器资源使用原始 JSON，未知字段原样写回。
"""

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

from models.trash_guides import TrashProfileSync, TrashSyncSettings
from services.trash_guides.customize import (
    merge_profile,
    merge_scores,
    merge_size,
    missing_qualities,
    profile_problem,
    selected_formats,
    size_problem,
)
from services.trash_guides.guide import (
    AppGuide,
    GuideFormat,
    GuideProfile,
    GuideQualityItem,
)

type Resource = dict[str, Any]

# 命名部分 → (界面名称, 服务器字段, 需要一并开启的重命名开关)
NAMING_PARTS: dict[str, dict[str, tuple[str, str, str | None]]] = {
    "radarr": {
        "file": ("电影文件", "standardMovieFormat", "renameMovies"),
        "folder": ("电影文件夹", "movieFolderFormat", None),
    },
    "sonarr": {
        "standard": ("普通剧集", "standardEpisodeFormat", "renameEpisodes"),
        "daily": ("日播剧集", "dailyEpisodeFormat", "renameEpisodes"),
        "anime": ("动画剧集", "animeEpisodeFormat", "renameEpisodes"),
        "series": ("剧集文件夹", "seriesFolderFormat", None),
        "season": ("季文件夹", "seasonFolderFormat", None),
    },
}
# 首选体积达到“上限减去此值”时，表示不限制
_PREFERRED_MARGIN = {"radarr": 1, "sonarr": 5}
_FIRST_GROUP_ID = 1000

type Section = Literal["profile", "scores", "sizes", "naming", "formats"]


class ManagedState(BaseModel):
    """上次写入的内容。以名称记录：名称在服务器内唯一，更换服务器后也不会误改编号相同的格式。"""

    # 格式的 trash_id → 写入时的名称
    formats: dict[str, str] = {}
    # 质量配置 ID → 由本程序设置过评分的格式名称
    scored: dict[int, list[str]] = {}


@dataclass(slots=True)
class ServerState:
    """服务器的当前配置；没有启用同步的部分不读取。"""

    formats: list[Resource] = field(default_factory=list)
    profiles: list[Resource] = field(default_factory=list)
    languages: list[Resource] = field(default_factory=list)
    definitions: list[Resource] = field(default_factory=list)
    size_limit: float = 0
    naming: Resource = field(default_factory=dict)


@dataclass(slots=True)
class Change:
    name: str
    action: Literal["add", "update", "remove"]
    before: str = ""
    after: str = ""
    # 新值来自管理员自己的修改，而不是指南
    custom: bool = False


@dataclass(slots=True)
class ChangeGroup:
    section: Section
    title: str
    changes: list[Change]
    # 所属的质量配置；其他部分为空
    profile_id: int | None = None


@dataclass(slots=True)
class FormatWrite:
    trash_id: str
    body: Resource
    # 要覆盖的现有格式；为空时新建
    existing: Resource | None


@dataclass(slots=True)
class ProfileWrite:
    profile_id: int
    # 格式名称 → 分数；尚未创建的格式也以名称对应
    scores: dict[str, int]
    fields: Resource
    changed: bool


@dataclass(slots=True)
class SyncPlan:
    formats: list[FormatWrite] = field(default_factory=list)
    profiles: list[ProfileWrite] = field(default_factory=list)
    definitions: list[Resource] = field(default_factory=list)
    naming: Resource | None = None
    managed: ManagedState = field(default_factory=ManagedState)
    groups: list[ChangeGroup] = field(default_factory=list)
    # 需要管理员重新选择的问题
    issues: list[str] = field(default_factory=list)
    # 不需要处理的说明，例如旧版服务器不支持的画质
    notes: list[str] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return sum(len(group.changes) for group in self.groups)

    @property
    def fingerprint(self) -> str:
        """全部待写入内容的摘要；看到的差异与实际写入的内容不同时，摘要一定不同。"""
        content = [
            [[w.trash_id, w.body, w.existing] for w in self.formats],
            [[w.profile_id, w.scores, w.fields] for w in self.profiles if w.changed],
            self.definitions,
            self.naming,
            [
                [g.title, [[c.name, c.before, c.after] for c in g.changes]]
                for g in self.groups
            ],
            self.issues,
        ]
        encoded = json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(encoded).hexdigest()


def build_plan(
    server_type: str,
    guide: AppGuide,
    settings: TrashSyncSettings,
    managed: ManagedState,
    state: ServerState,
) -> SyncPlan:
    """计算从当前配置变为“指南 + 自己的修改”需要的全部改动。"""
    plan = SyncPlan(managed=managed.model_copy(deep=True))
    _plan_profiles(plan, guide, settings, managed, state)
    if settings.quality_size:
        _plan_sizes(plan, server_type, guide, settings, state)
    if settings.naming:
        _plan_naming(plan, server_type, guide, settings, state)
    # 新增的格式往往有几十个，放在最后，避免挡住质量配置的改动
    plan.groups.sort(key=lambda group: group.section == "formats")
    plan.groups = [group for group in plan.groups if group.changes]
    return plan


# --- 自定义格式与质量配置 ---


def _plan_profiles(
    plan: SyncPlan,
    guide: AppGuide,
    settings: TrashSyncSettings,
    managed: ManagedState,
    state: ServerState,
) -> None:
    profiles = {profile["id"]: profile for profile in state.profiles}
    active: list[tuple[TrashProfileSync, Resource, list[GuideFormat]]] = []
    wanted: dict[str, GuideFormat] = {}
    for sync in settings.profiles:
        profile = profiles.get(sync.profile_id)
        if profile is None:
            plan.issues.append("一个要同步的质量配置已在服务器上删除，请重新选择")
        elif sync.guide_id and sync.guide_id not in guide.profiles:
            plan.issues.append(
                f"「{profile['name']}」所选的推荐配置已从指南中移除，"
                "已保持现状，请重新选择"
            )
        else:
            formats = selected_formats(guide, sync)
            active.append((sync, profile, formats))
            wanted.update({item.trash_id: item for item in formats})

    new_names = _plan_formats(plan, wanted, managed, state)
    # 格式改名后，之前的评分记录也改用新名称
    for profile_id, names in plan.managed.scored.items():
        plan.managed.scored[profile_id] = [new_names.get(n, n) for n in names]
    for sync, profile, formats in active:
        _plan_profile(plan, guide, sync, profile, formats, new_names, state)


def match_formats(
    formats: dict[str, GuideFormat], managed: ManagedState, names: Collection[str]
) -> dict[str, str]:
    """在服务器已有的格式中找到指南格式，返回 ``{trash_id: 服务器上的名称}``。"""
    matched = {key: item.name for key, item in formats.items() if item.name in names}
    claimed = set(matched.values())
    for trash_id in [key for key in formats if key not in matched]:
        # 指南改名后，沿用之前写入的格式而不是再新建一个
        old_name = managed.formats.get(trash_id, "")
        if old_name in names and old_name not in claimed:
            matched[trash_id] = old_name
            claimed.add(old_name)
    return matched


def _plan_formats(
    plan: SyncPlan,
    wanted: dict[str, GuideFormat],
    managed: ManagedState,
    state: ServerState,
) -> dict[str, str]:
    """规划格式的新建与更新，返回 ``{服务器上的现有名称: 指南名称}``。"""
    current = {item["name"]: item for item in state.formats}
    matched = {
        trash_id: current[name]
        for trash_id, name in match_formats(wanted, managed, current).items()
    }

    changes: list[Change] = []
    for trash_id, item in wanted.items():
        existing = matched.get(trash_id)
        body = _format_body(item)
        if existing is None:
            changes.append(Change(item.name, "add"))
            plan.formats.append(FormatWrite(trash_id, body, None))
        elif not _same_format(existing, body):
            after = _describe_format_change(existing, item)
            if trash_id not in managed.formats:
                after += "（服务器上已有同名格式，内容会被替换）"
            changes.append(Change(item.name, "update", "", after))
            plan.formats.append(
                FormatWrite(trash_id, {"id": existing["id"], **body}, existing)
            )
        plan.managed.formats[trash_id] = item.name
    # 会被替换内容的现有格式排在新增的前面
    changes.sort(key=lambda change: change.action == "add")
    plan.groups.append(ChangeGroup("formats", "自定义格式", changes))
    return {item["name"]: wanted[i].name for i, item in matched.items()}


def _format_body(item: GuideFormat) -> Resource:
    return {
        "name": item.name,
        "includeCustomFormatWhenRenaming": item.includeCustomFormatWhenRenaming,
        "specifications": [
            {
                "name": spec.name,
                "implementation": spec.implementation,
                "negate": spec.negate,
                "required": spec.required,
                "fields": [
                    {"name": name, "value": value}
                    for name, value in spec.fields.items()
                ],
            }
            for spec in item.specifications
        ],
    }


def _normalized_specs(resource: Resource) -> list[str]:
    """忽略条件顺序、界面用字段与空值后的条件内容。"""

    def normalize(value: Any) -> Any:
        if isinstance(value, bool):
            return value
        # 服务器可能以数字或字符串返回同一个选项
        return str(
            int(value) if isinstance(value, float) and value.is_integer() else value
        )

    return sorted(
        json.dumps(
            [
                spec["name"],
                spec["implementation"],
                bool(spec.get("negate")),
                bool(spec.get("required")),
                {
                    entry["name"]: normalize(entry.get("value"))
                    for entry in spec.get("fields") or []
                    if entry.get("value") not in (None, False, "")
                },
            ],
            sort_keys=True,
            ensure_ascii=False,
        )
        for spec in resource.get("specifications") or []
    )


def _same_format(current: Resource, body: Resource) -> bool:
    return (
        current["name"] == body["name"]
        and bool(current.get("includeCustomFormatWhenRenaming"))
        == body["includeCustomFormatWhenRenaming"]
        and _normalized_specs(current) == _normalized_specs(body)
    )


def _describe_format_change(current: Resource, item: GuideFormat) -> str:
    body = _format_body(item)
    parts: list[str] = []
    if current["name"] != item.name:
        parts.append(f"由「{current['name']}」改名")
    if _normalized_specs(current) != _normalized_specs(body):
        parts.append("匹配条件有更新")
    if (
        bool(current.get("includeCustomFormatWhenRenaming"))
        != item.includeCustomFormatWhenRenaming
    ):
        verb = "写入" if item.includeCustomFormatWhenRenaming else "不再写入"
        parts.append(f"重命名时{verb}文件名")
    return "，".join(parts)


def _plan_profile(
    plan: SyncPlan,
    guide: AppGuide,
    sync: TrashProfileSync,
    profile: Resource,
    formats: list[GuideFormat],
    new_names: dict[str, str],
    state: ServerState,
) -> None:
    scores = merge_scores(guide, formats, sync)
    custom = {item.name for item in formats if item.trash_id in sync.scores}
    # 格式即将改名时，按新名称对应现有分数
    current: dict[str, int] = {}
    for item in profile.get("formatItems") or []:
        name: str = item["name"]
        current[new_names.get(name, name)] = item.get("score") or 0
    for name in plan.managed.scored.get(sync.profile_id, []):
        # 曾经由本程序评分、现已不在所选范围内的格式归零；用户自己的格式不动
        if name in current:
            scores.setdefault(name, 0)
    if sync.reset_unmatched:
        scores = dict.fromkeys(current, 0) | scores

    # 与服务器的校验规则相同：全部格式都匹配时，也要能达到最低总分
    final = (current | scores).values()
    reachable = max(sum(s for s in final if s > 0), max(final, default=0))
    settings: list[Change] = []
    fields: Resource = {}
    if sync.guide_id and sync.sync_qualities:
        target = guide.profiles[sync.guide_id]
        fields = _plan_profile_fields(
            plan, target, sync, profile, state, reachable, settings
        )
    changes: list[Change] = []
    kept = {item.name for item in formats}
    for name, score in scores.items():
        before = current.get(name)
        if before == score or (before is None and score == 0):
            continue
        action: Literal["add", "update", "remove"] = "update"
        if name not in kept:
            action = "remove"
        elif not before:
            action = "add"
        changes.append(
            Change(name, action, str(before or 0), str(score), name in custom)
        )
    minimum = fields.get("minFormatScore", profile.get("minFormatScore") or 0)
    if (settings or changes) and minimum > reachable:
        plan.issues.append(
            f"「{profile['name']}」已保持现状：服务器要求的最低总分是 {minimum}，"
            f"写入后全部格式加起来只有 {reachable} 分，"
            "请多选一些格式，或先调低最低总分"
        )
        return
    title, profile_id = f"质量配置「{profile['name']}」", sync.profile_id
    plan.groups += [
        ChangeGroup("profile", title, settings, profile_id),
        ChangeGroup("scores", f"{title}的分数", changes, profile_id),
    ]
    plan.profiles.append(
        ProfileWrite(profile_id, scores, fields, changed=bool(settings or changes))
    )
    plan.managed.scored[sync.profile_id] = sorted(kept)


def _plan_profile_fields(
    plan: SyncPlan,
    target: GuideProfile,
    sync: TrashProfileSync,
    profile: Resource,
    state: ServerState,
    reachable: int,
    changes: list[Change],
) -> Resource:
    """返回画质范围与升级条件中需要修改的字段。"""
    name = profile["name"]
    if missing := missing_qualities(target, sync):
        plan.issues.append(
            f"「{name}」中您选择的画质 {'、'.join(missing)} 已从指南中移除，请重新选择"
        )
    target = merge_profile(target, sync)
    if problem := profile_problem(target):
        plan.issues.append(f"「{name}」只同步分数：{problem}，请重新选择")
        return {}
    items, unknown = build_quality_items(profile["items"], target.items)
    cutoff = next((_item_id(i) for i in items if _item_name(i) == target.cutoff), None)
    if cutoff is None or not any(item["allowed"] for item in items):
        plan.notes.append(
            f"服务器不支持「{target.name}」需要的画质，「{name}」只同步分数"
        )
        return {}
    if unknown:
        plan.notes.append(
            f"服务器没有以下画质，「{name}」中已跳过：{'、'.join(unknown)}"
        )

    fields: Resource = {}
    if _quality_order(items) != _quality_order(profile["items"]):
        before = "、".join(allowed_names(profile["items"]))
        after = "、".join(allowed_names(items))
        if before == after:
            before, after = "", "仅调整其他画质的顺序或分组"
        custom = sync.qualities is not None
        changes.append(
            Change("接受的画质（从优到劣）", "update", before, after, custom)
        )
        fields["items"] = items
    # 画质分组重建后编号可能变化，因此按名称比较，但始终写入编号
    fields["cutoff"] = cutoff
    old_cutoff = cutoff_name(profile)
    if old_cutoff != target.cutoff:
        custom = sync.cutoff is not None
        changes.append(
            Change("画质升级到", "update", old_cutoff, target.cutoff, custom)
        )

    def show_switch(value: Any) -> str:
        return "允许" if value else "不允许"

    for key, label, custom_value, show in (
        ("upgradeAllowed", "允许升级已有文件", sync.upgrade_allowed, show_switch),
        ("minFormatScore", "最低总分", sync.min_format_score, str),
        ("cutoffFormatScore", "总分升级到", sync.cutoff_format_score, str),
        (
            "minUpgradeFormatScore",
            "每次升级至少提高",
            sync.min_upgrade_format_score,
            str,
        ),
    ):
        value = getattr(target, key)
        # 旧版服务器没有的字段不写入
        if key not in profile or profile[key] == value:
            continue
        if key == "minFormatScore" and value > reachable:
            plan.issues.append(
                f"「{name}」的最低总分 {value} 高于全部格式加起来的 {reachable} 分，"
                "服务器不会接受，已保持现状，请调低"
            )
            continue
        custom = custom_value is not None
        changes.append(Change(label, "update", show(profile[key]), show(value), custom))
        fields[key] = value

    if target.language and "language" in profile:
        language = next(
            (item for item in state.languages if item["name"] == target.language), None
        )
        before = (profile["language"] or {}).get("name") or ""
        if language is None:
            plan.notes.append(f"服务器没有语言「{target.language}」，已跳过")
        elif before != target.language:
            custom = sync.language is not None
            changes.append(Change("语言", "update", before, target.language, custom))
            fields["language"] = {"id": language["id"], "name": language["name"]}
    return fields


def _item_name(item: Resource) -> str:
    return item["quality"]["name"] if item.get("quality") else item.get("name") or ""


def _item_id(item: Resource) -> int:
    return item["quality"]["id"] if item.get("quality") else item["id"]


def _quality_order(items: list[Resource]) -> list[tuple[str, bool, frozenset[str]]]:
    return [
        (
            _item_name(item),
            bool(item["allowed"]),
            frozenset(_item_name(member) for member in item.get("items") or []),
        )
        for item in items
    ]


def allowed_names(items: list[Resource]) -> list[str]:
    """返回启用的画质名称，从最优到最差。"""
    return [_item_name(item) for item in reversed(items) if item["allowed"]]


def cutoff_name(profile: Resource) -> str:
    """返回画质升级目标的名称；目标已不存在时为空。"""
    names = {_item_id(item): _item_name(item) for item in profile["items"]}
    return names.get(profile["cutoff"], "")


def build_quality_items(
    current: list[Resource], target: list[GuideQualityItem]
) -> tuple[list[Resource], list[str]]:
    """按指南重排画质，返回 ``(画质列表, 服务器没有的画质)``。

    指南从最优到最差排列，服务器 API 从最差到最优。服务器独有的画质放在最差的位置并停用，
    因为服务器要求每种画质恰好出现一次。
    """
    qualities: dict[str, Resource] = {}
    groups: dict[str, Resource] = {}
    for item in current:
        members = item.get("items") or []
        if item.get("quality"):
            qualities[_item_name(item)] = item
        else:
            groups[item["name"]] = item
            qualities.update({_item_name(member): member for member in members})

    next_id = max([_FIRST_GROUP_ID, *(item["id"] for item in groups.values())]) + 1
    unknown: list[str] = []
    best_first: list[Resource] = []

    def take(name: str, allowed: bool) -> Resource | None:
        quality = qualities.pop(name, None)
        if quality is None:
            unknown.append(name)
            return None
        return {**quality, "allowed": allowed}

    for item in target:
        if not item.items:
            if single := take(item.name, item.allowed):
                best_first.append(single)
            continue
        members = [m for name in item.items if (m := take(name, item.allowed))]
        if len(members) == 1:
            best_first.append(members[0])  # 分组至少需要两种画质
        elif members:
            group = groups.get(item.name)
            if group is None:
                group = {"id": next_id, "name": item.name}
                next_id += 1
            best_first.append(
                {**group, "items": members[::-1], "allowed": item.allowed}
            )
    rest = [{**quality, "allowed": False} for quality in qualities.values()]
    # 停用且服务器没有的画质不影响结果，不需要提醒
    allowed = {
        name for item in target if item.allowed for name in (item.items or [item.name])
    }
    return rest + best_first[::-1], [name for name in unknown if name in allowed]


# --- 文件大小限制 ---


def _plan_sizes(
    plan: SyncPlan,
    server_type: str,
    guide: AppGuide,
    settings: TrashSyncSettings,
    state: ServerState,
) -> None:
    size = guide.sizes.get(settings.quality_size or "")
    if size is None:
        plan.issues.append("所选的文件大小限制已从指南中移除，已保持现状，请重新选择")
        return
    preferred_limit = state.size_limit - _PREFERRED_MARGIN[server_type]
    current = {item["quality"]["name"]: item for item in state.definitions}
    changes: list[Change] = []
    for item in size.qualities:
        definition = current.get(item.quality)
        if definition is None:
            continue
        custom = settings.sizes.get(item.quality)
        limit = merge_size(item, custom)
        if problem := size_problem(limit):
            plan.issues.append(f"{problem}，已保持现状，请重新调整")
            continue
        target = {
            "minSize": limit.min,
            "preferredSize": limit.preferred
            if limit.preferred < preferred_limit
            else None,
            "maxSize": limit.max if limit.max < state.size_limit else None,
        }
        # 旧版服务器没有首选体积
        target = {key: value for key, value in target.items() if key in definition}
        if all(_same_size(definition[key], value) for key, value in target.items()):
            continue
        updated = {**definition, **target}
        before, after = _show_size(definition), _show_size(updated)
        changes.append(
            Change(limit.quality, "update", before, after, custom is not None)
        )
        plan.definitions.append(updated)
    plan.groups.append(ChangeGroup("sizes", "文件大小限制（MB/分钟）", changes))


def _same_size(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left is right
    return abs(left - right) < 0.05


def _show_size(definition: Resource) -> str:
    def show(value: float | None) -> str:
        return "不限" if value is None else f"{value:g}"

    parts = [f"最小 {show(definition.get('minSize') or 0)}"]
    if "preferredSize" in definition:
        parts.append(f"首选 {show(definition['preferredSize'])}")
    parts.append(f"最大 {show(definition.get('maxSize'))}")
    return " · ".join(parts)


# --- 命名规则 ---


def _plan_naming(
    plan: SyncPlan,
    server_type: str,
    guide: AppGuide,
    settings: TrashSyncSettings,
    state: ServerState,
) -> None:
    updated = dict(state.naming)
    changes: list[Change] = []
    for part, (label, key, switch) in NAMING_PARTS[server_type].items():
        if part not in settings.naming:
            continue
        custom = settings.custom_naming.get(part)
        value = custom or guide.naming.get(part, {}).get(settings.naming[part])
        if value is None:
            plan.issues.append(
                f"所选的{label}命名方案已从指南中移除，已保持现状，请重新选择"
            )
            continue
        if switch and not updated.get(switch):
            changes.append(Change("导入时重命名文件", "update", "关闭", "开启"))
            updated[switch] = True
        before = state.naming.get(key) or ""
        if before != value:
            changes.append(Change(label, "update", before, value, custom is not None))
            updated[key] = value
    if changes:
        plan.naming = updated
    plan.groups.append(ChangeGroup("naming", "文件命名规则", changes))
