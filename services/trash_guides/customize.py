"""将管理员在本程序中的修改叠加到指南上：改过的部分优先，没有改过的跟随指南。"""

from collections.abc import Iterable

from models.trash_guides import TrashProfileSync, TrashSizeLimit, TrashSyncSettings
from services.trash_guides.guide import (
    AppGuide,
    GuideFormat,
    GuideProfile,
    GuideQualityLimit,
    GuideQualitySize,
)

# 设置中的名称 → 指南中的字段
_PROFILE_FIELDS = {
    "cutoff": "cutoff",
    "upgrade_allowed": "upgradeAllowed",
    "min_format_score": "minFormatScore",
    "cutoff_format_score": "cutoffFormatScore",
    "min_upgrade_format_score": "minUpgradeFormatScore",
    "language": "language",
}
_SIZE_FIELDS = ("min", "preferred", "max")


# --- 合并 ---


def selected_formats(guide: AppGuide, sync: TrashProfileSync) -> list[GuideFormat]:
    """返回某个质量配置应当包含的格式：必选格式、已开启分组中的格式与另外添加的格式。

    不使用推荐配置时，只包含自己挑选的格式。
    """
    selected: dict[str, None] = {}
    if sync.guide_id:
        selected |= dict.fromkeys(guide.profiles[sync.guide_id].formatItems.values())
    for group in guide.groups.values():
        if not group.applies_to(sync.guide_id):
            continue
        if not sync.groups.get(group.trash_id, group.default):
            continue
        for item in group.custom_formats:
            if item.required or sync.formats.get(item.trash_id, item.default):
                selected[item.trash_id] = None
    selected |= dict.fromkeys(sync.extra_formats)
    return [guide.formats[key] for key in selected if key in guide.formats]


def find_conflicts(guide: AppGuide, formats: Iterable[GuideFormat]) -> list[list[str]]:
    """返回同时选中的互斥格式名称。"""
    names = {item.trash_id: item.name for item in formats}
    found = [[names[i] for i in entry if i in names] for entry in guide.conflicts]
    return [entry for entry in found if len(entry) > 1]


def score_set(guide: AppGuide, sync: TrashProfileSync) -> str | None:
    """返回所用的评分集：由推荐配置决定，自己挑选格式时由管理员选择。"""
    if sync.guide_id:
        return guide.profiles[sync.guide_id].trash_score_set
    return sync.score_set


def merge_scores(
    guide: AppGuide, formats: Iterable[GuideFormat], sync: TrashProfileSync
) -> dict[str, int]:
    """返回 ``{格式名称: 分数}``。"""
    scores = score_set(guide, sync)
    return {
        item.name: sync.scores.get(item.trash_id, item.score(scores))
        for item in formats
    }


def merge_profile(profile: GuideProfile, sync: TrashProfileSync) -> GuideProfile:
    """返回叠加了自定义画质与升级条件的推荐配置。"""
    changes = {
        target: value
        for source, target in _PROFILE_FIELDS.items()
        if (value := getattr(sync, source)) is not None
    }
    if sync.qualities is not None:
        rest = {item.name: item for item in profile.items}
        enabled = [
            rest.pop(name) for name in dict.fromkeys(sync.qualities) if name in rest
        ]
        changes["items"] = [
            item.model_copy(update={"allowed": allowed})
            for items, allowed in ((enabled, True), (rest.values(), False))
            for item in items
        ]
    return profile.model_copy(update=changes)


def missing_qualities(profile: GuideProfile, sync: TrashProfileSync) -> list[str]:
    """返回自己启用、但指南中已经没有的画质。"""
    known = {item.name for item in profile.items}
    return [name for name in sync.qualities or [] if name not in known]


def merge_size(
    limit: GuideQualityLimit, custom: TrashSizeLimit | None
) -> GuideQualityLimit:
    """返回叠加了自定义数值的体积限制。"""
    if custom is None:
        return limit
    merged = limit.model_copy(update=custom.model_dump(exclude_none=True))
    if custom.preferred is None:
        # 只改了上下限时，指南的首选值跟着收进范围内
        merged.preferred = max(merged.min, min(merged.preferred, merged.max))
    return merged


# --- 检查 ---


def profile_problem(profile: GuideProfile) -> str:
    """返回合并后的画质设置不能使用的原因；可以使用时为空。"""
    allowed = {item.name for item in profile.items if item.allowed}
    if not allowed:
        return "至少要接受一种画质"
    if profile.cutoff not in allowed:
        return f"「画质升级到」所选的 {profile.cutoff} 不在接受的画质中"
    return ""


def size_problem(limit: GuideQualityLimit) -> str:
    """返回合并后的体积限制不能使用的原因；可以使用时为空。"""
    if limit.min <= limit.preferred <= limit.max:
        return ""
    return f"{limit.quality} 的体积应满足 最小 ≤ 首选 ≤ 最大"


def normalize_settings(
    server_type: str, guide: AppGuide, settings: TrashSyncSettings
) -> None:
    """检查选择是否有效，并去掉与指南相同的部分，使其以后跟随指南变化。

    Raises:
        ValueError: 选择无效；消息可直接展示给管理员。
    """
    profile_ids = [item.profile_id for item in settings.profiles]
    if len(set(profile_ids)) != len(profile_ids):
        raise ValueError("同一个质量配置只能选择一个推荐配置")
    for item in settings.profiles:
        if item.guide_id:
            _normalize_profile(server_type, guide, item)
        else:
            _normalize_picked(guide, item)
    _normalize_sizes(guide, settings)
    _normalize_naming(guide, settings)


def _normalize_picked(guide: AppGuide, sync: TrashProfileSync) -> None:
    """整理不使用推荐配置的选择：只保留所选格式与分数，其余部分不同步。"""
    known = {name for item in guide.formats.values() for name in item.trash_scores}
    if sync.score_set == "default":
        sync.score_set = None
    if sync.score_set and sync.score_set not in known:
        raise ValueError("所选的分数标准已不在指南中，请重新选择")
    sync.sync_qualities = False
    sync.groups, sync.formats, sync.qualities = {}, {}, None
    for source in _PROFILE_FIELDS:
        setattr(sync, source, None)
    sync.extra_formats = [
        key for key in dict.fromkeys(sync.extra_formats) if key in guide.formats
    ]
    _normalize_scores(guide, sync)


def _normalize_scores(guide: AppGuide, sync: TrashProfileSync) -> None:
    if conflicts := find_conflicts(guide, selected_formats(guide, sync)):
        raise ValueError(f"以下格式只能选择一个：{'、'.join(conflicts[0])}")
    scores = score_set(guide, sync)
    sync.scores = {
        key: value
        for key, value in sync.scores.items()
        if key in guide.formats and value != guide.formats[key].score(scores)
    }


def _normalize_profile(
    server_type: str, guide: AppGuide, sync: TrashProfileSync
) -> None:
    profile = guide.profiles.get(sync.guide_id)
    if profile is None:
        raise ValueError("所选的推荐配置已不在指南中，请重新选择")
    sync.score_set = None
    sync.groups = {
        key: value
        for key, value in sync.groups.items()
        if key in guide.groups and value != guide.groups[key].default
    }
    # 同一个格式可能出现在多个分组中，各分组的默认值不一定相同
    defaults: dict[str, set[bool]] = {}
    for group in guide.groups.values():
        if group.applies_to(sync.guide_id):
            for entry in group.custom_formats:
                defaults.setdefault(entry.trash_id, set()).add(entry.default)
    sync.formats = {
        key: value
        for key, value in sync.formats.items()
        if key in defaults and defaults[key] != {value}
    }
    included = defaults.keys() | set(profile.formatItems.values())
    sync.extra_formats = [
        key
        for key in dict.fromkeys(sync.extra_formats)
        if key in guide.formats and key not in included
    ]
    _normalize_scores(guide, sync)
    if server_type != "radarr":
        sync.language = None
    for source, target in _PROFILE_FIELDS.items():
        if getattr(sync, source) == getattr(profile, target):
            setattr(sync, source, None)
    if sync.qualities == [item.name for item in profile.items if item.allowed]:
        sync.qualities = None
    if missing := missing_qualities(profile, sync):
        raise ValueError(
            f"「{profile.name}」选择的画质 {'、'.join(missing)} 已不在指南中，请重新选择"
        )
    if sync.sync_qualities and (
        problem := profile_problem(merge_profile(profile, sync))
    ):
        raise ValueError(f"「{profile.name}」{problem}")


def _normalize_sizes(guide: AppGuide, settings: TrashSyncSettings) -> None:
    if not settings.quality_size:
        settings.sizes = {}
        return
    size: GuideQualitySize | None = guide.sizes.get(settings.quality_size)
    if size is None:
        raise ValueError("所选的文件大小限制已不在指南中，请重新选择")
    custom: dict[str, TrashSizeLimit] = {}
    for limit in size.qualities:
        item = settings.sizes.get(limit.quality)
        if item is None:
            continue
        for field in _SIZE_FIELDS:
            if getattr(item, field) == getattr(limit, field):
                setattr(item, field, None)
        if item.model_dump(exclude_none=True):
            custom[limit.quality] = item
            if problem := size_problem(merge_size(limit, item)):
                raise ValueError(problem)
    settings.sizes = custom


def _normalize_naming(guide: AppGuide, settings: TrashSyncSettings) -> None:
    for part, scheme in settings.naming.items():
        if scheme not in guide.naming.get(part, {}):
            raise ValueError("所选的命名方案已不在指南中，请重新选择")
    settings.custom_naming = {
        part: text
        for part, value in settings.custom_naming.items()
        if part in settings.naming
        and (text := value.strip())
        and text != guide.naming[part][settings.naming[part]]
    }
