"""整理同步页面显示的内容：指南提供的选项，以及服务器的当前配置。"""

from models.trash_guides import (
    TrashFormatGroupDto,
    TrashFormatOptionDto,
    TrashGuideFormatDto,
    TrashGuideOptionsDto,
    TrashGuideProfileDto,
    TrashGuideQualityDto,
    TrashNamingPartDto,
    TrashNamingSchemeDto,
    TrashQualityLimitDto,
    TrashQualitySizeDto,
    TrashServerFormatDto,
    TrashServerProfileDto,
    TrashServerSizeDto,
    TrashServerStateDto,
)
from services.trash_guides.guide import Guide, plain_text
from services.trash_guides.planner import (
    NAMING_PARTS,
    ManagedState,
    Resource,
    ServerState,
    allowed_names,
    cutoff_name,
    match_formats,
)

# 指南自己测试用的分类，不提供选择
_TEST_CATEGORY = "TEST"


def describe_options(server_type: str, guide: Guide) -> TrashGuideOptionsDto:
    """整理指南为这种服务器提供的全部选项。"""
    app = guide.for_type(server_type)
    categories = {
        trash_id: category.name
        for category in app.categories
        if category.name != _TEST_CATEGORY
        for trash_id in category.profiles.values()
    }
    order = [key for key in categories if key in app.profiles]
    return TrashGuideOptionsDto(
        profiles=[
            TrashGuideProfileDto(
                id=key,
                name=app.profiles[key].name,
                description=plain_text(app.profiles[key].trash_description),
                category=categories[key],
                format_ids=list(app.profiles[key].formatItems.values()),
                score_set=app.profiles[key].trash_score_set,
                qualities=[
                    TrashGuideQualityDto(
                        name=item.name, allowed=item.allowed, members=item.items
                    )
                    for item in app.profiles[key].items
                ],
                cutoff=app.profiles[key].cutoff,
                upgrade_allowed=app.profiles[key].upgradeAllowed,
                min_format_score=app.profiles[key].minFormatScore,
                cutoff_format_score=app.profiles[key].cutoffFormatScore,
                min_upgrade_format_score=app.profiles[key].minUpgradeFormatScore,
                language=app.profiles[key].language,
            )
            for key in order
        ],
        formats=[
            TrashGuideFormatDto(
                id=item.trash_id, name=item.name, scores=item.trash_scores
            )
            for item in sorted(
                app.formats.values(), key=lambda item: item.name.casefold()
            )
        ],
        groups=[
            TrashFormatGroupDto(
                id=group.trash_id,
                name=group.name,
                description=plain_text(group.trash_description),
                default=group.default,
                profile_ids=[key for key in order if group.applies_to(key)],
                formats=[
                    TrashFormatOptionDto(
                        id=item.trash_id,
                        name=item.name,
                        required=item.required,
                        default=item.default,
                    )
                    for item in group.custom_formats
                ],
            )
            for group in app.groups.values()
        ],
        conflicts=app.conflicts,
        quality_sizes=[
            TrashQualitySizeDto(
                id=size.trash_id,
                type=size.type,
                qualities=[
                    TrashQualityLimitDto(**limit.model_dump())
                    for limit in size.qualities
                ],
            )
            for size in app.sizes.values()
        ],
        naming=[
            TrashNamingPartDto(
                key=part,
                label=label,
                schemes=[
                    TrashNamingSchemeDto(id=scheme, format=value)
                    for scheme, value in app.naming[part].items()
                ],
            )
            for part, (label, _key, _switch) in NAMING_PARTS[server_type].items()
            if part in app.naming
        ],
    )


def describe_server(
    server_type: str, guide: Guide | None, managed: ManagedState, state: ServerState
) -> TrashServerStateDto:
    """整理服务器的当前配置，并标出哪些格式来自指南。"""
    # 每个质量配置都列出服务器上的全部格式
    names = {
        item["name"]
        for profile in state.profiles
        for item in profile.get("formatItems") or []
    }
    formats = guide.for_type(server_type).formats if guide else {}
    format_ids = {
        name: trash_id
        for trash_id, name in match_formats(formats, managed, names).items()
    }
    return TrashServerStateDto(
        formats=[
            TrashServerFormatDto(name=name, format_id=format_ids.get(name))
            for name in sorted(names, key=str.casefold)
        ],
        profiles=[_describe_profile(item, managed) for item in state.profiles],
        sizes={
            item["quality"]["name"]: TrashServerSizeDto(
                min=item.get("minSize") or 0,
                preferred=item.get("preferredSize"),
                max=item.get("maxSize"),
            )
            for item in state.definitions
        },
        naming={
            part: state.naming.get(key) or ""
            for part, (_label, key, _switch) in NAMING_PARTS[server_type].items()
        },
    )


def _describe_profile(
    profile: Resource, managed: ManagedState
) -> TrashServerProfileDto:
    return TrashServerProfileDto(
        id=profile["id"],
        name=profile["name"],
        qualities=allowed_names(profile["items"]),
        cutoff=cutoff_name(profile),
        upgrade_allowed=bool(profile.get("upgradeAllowed")),
        min_format_score=profile.get("minFormatScore") or 0,
        cutoff_format_score=profile.get("cutoffFormatScore") or 0,
        min_upgrade_format_score=profile.get("minUpgradeFormatScore"),
        language=(profile.get("language") or {}).get("name"),
        scores={
            item["name"]: item["score"]
            for item in profile.get("formatItems") or []
            if item.get("score")
        },
        synced_formats=managed.scored.get(profile["id"], []),
    )
