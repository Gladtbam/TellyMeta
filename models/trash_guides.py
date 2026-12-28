"""TRaSH Guides 同步的设置与接口数据结构。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

type Score = Annotated[int, Field(ge=-1_000_000, le=1_000_000)]
type SizeValue = Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]


class TrashProfileSync(BaseModel):
    """一个质量配置的同步方式；只记录与指南不同的部分，其余跟随指南。"""

    profile_id: int
    # 为空时不使用推荐配置，只同步 extra_formats 中自己挑选的格式与分数
    guide_id: str = Field(max_length=64)
    # 自己挑选格式时使用的评分集；为空时使用默认分数
    score_set: str | None = Field(default=None, max_length=64)
    # 关闭时只同步自定义格式与评分，画质范围和升级条件保持不变
    sync_qualities: bool = True
    groups: dict[str, bool] = Field(default_factory=dict, max_length=200)
    formats: dict[str, bool] = Field(default_factory=dict, max_length=500)
    # 所选推荐配置没有提供、另外添加的指南格式；不使用推荐配置时是全部所选格式
    extra_formats: list[str] = Field(default_factory=list, max_length=500)
    # 格式的 trash_id → 自定义分数
    scores: dict[str, Score] = Field(default_factory=dict, max_length=500)
    # 将不在同步范围内的格式归零，包括用户自己添加的格式
    reset_unmatched: bool = False
    # 启用的画质，从最优到最差
    qualities: list[str] | None = Field(default=None, max_length=100)
    cutoff: str | None = Field(default=None, max_length=100)
    upgrade_allowed: bool | None = None
    min_format_score: Score | None = None
    cutoff_format_score: Score | None = None
    min_upgrade_format_score: Annotated[Score, Field(ge=1)] | None = None
    # 仅 Radarr
    language: Literal["Any", "Original"] | None = None


class TrashSizeLimit(BaseModel):
    """自定义的体积限制（MB/分钟）；为空的部分跟随指南，达到服务器上限时表示不限。"""

    min: SizeValue | None = None
    preferred: SizeValue | None = None
    max: SizeValue | None = None


class TrashSyncSettings(BaseModel):
    """一台 Sonarr / Radarr 的同步选择；各部分相互独立，默认都不同步。"""

    profiles: list[TrashProfileSync] = Field(default_factory=list, max_length=50)
    quality_size: str | None = Field(default=None, max_length=64)
    # 画质 → 自定义的体积限制
    sizes: dict[str, TrashSizeLimit] = Field(default_factory=dict, max_length=100)
    # 命名部分 → 方案，例如 {"file": "emby-tmdb"}
    naming: dict[str, str] = Field(default_factory=dict, max_length=10)
    # 命名部分 → 自定义的命名格式，代替所选方案
    custom_naming: dict[str, Annotated[str, Field(max_length=1000)]] = Field(
        default_factory=dict, max_length=10
    )


class TrashGuideStatusDto(BaseModel):
    """本地指南的版本与下载状态。"""

    revision: str | None = None
    published_at: datetime | None = None
    refreshing: bool = False
    error: str = ""


class TrashGuideQualityDto(BaseModel):
    name: str
    allowed: bool
    # 分组包含的画质；单个画质时为空
    members: list[str]


class TrashGuideProfileDto(BaseModel):
    id: str
    name: str
    description: str
    category: str
    # 该质量配置必定包含的格式，不受可选分组影响
    format_ids: list[str]
    score_set: str | None
    # 从最优到最差
    qualities: list[TrashGuideQualityDto]
    cutoff: str
    upgrade_allowed: bool
    min_format_score: int
    cutoff_format_score: int
    min_upgrade_format_score: int
    language: str | None


class TrashGuideFormatDto(BaseModel):
    id: str
    name: str
    # 评分集 → 分数；没有列出的评分集使用 ``default``
    scores: dict[str, int]


class TrashFormatOptionDto(BaseModel):
    id: str
    name: str
    required: bool
    default: bool


class TrashFormatGroupDto(BaseModel):
    id: str
    name: str
    description: str
    default: bool
    # 可以使用本分组的指南质量配置
    profile_ids: list[str]
    formats: list[TrashFormatOptionDto]


class TrashQualityLimitDto(BaseModel):
    quality: str
    min: float
    preferred: float
    max: float


class TrashQualitySizeDto(BaseModel):
    id: str
    type: str
    qualities: list[TrashQualityLimitDto]


class TrashNamingSchemeDto(BaseModel):
    id: str
    format: str


class TrashNamingPartDto(BaseModel):
    key: str
    label: str
    schemes: list[TrashNamingSchemeDto]


class TrashGuideOptionsDto(BaseModel):
    """指南为当前服务器类型提供的全部选项。"""

    profiles: list[TrashGuideProfileDto]
    formats: list[TrashGuideFormatDto]
    groups: list[TrashFormatGroupDto]
    # 每组中的格式只能选择一个
    conflicts: list[list[str]]
    quality_sizes: list[TrashQualitySizeDto]
    naming: list[TrashNamingPartDto]


class TrashServerFormatDto(BaseModel):
    """服务器上已有的一个自定义格式。"""

    name: str
    # 对应的指南格式；为空时是指南中没有的格式
    format_id: str | None


class TrashServerProfileDto(BaseModel):
    """服务器上的一个质量配置及其当前数值。"""

    id: int
    name: str
    # 启用的画质，从最优到最差
    qualities: list[str]
    cutoff: str
    upgrade_allowed: bool
    min_format_score: int
    cutoff_format_score: int
    # 旧版服务器没有
    min_upgrade_format_score: int | None
    # 仅 Radarr
    language: str | None
    # 格式名称 → 当前分数，不列出 0 分的格式
    scores: dict[str, int]
    # 由本程序写入过分数的格式名称；取消选择后会归零
    synced_formats: list[str]


class TrashServerSizeDto(BaseModel):
    """服务器当前的体积限制；首选与最大为空时表示不限。"""

    min: float
    preferred: float | None
    max: float | None


class TrashServerStateDto(BaseModel):
    """服务器的当前配置，用于和选择的内容对照。"""

    formats: list[TrashServerFormatDto] = []
    profiles: list[TrashServerProfileDto] = []
    # 画质 → 体积限制
    sizes: dict[str, TrashServerSizeDto] = {}
    # 命名部分 → 命名格式
    naming: dict[str, str] = {}


class TrashSyncResponse(BaseModel):
    """同步页面的全部数据。"""

    server_name: str
    server_type: Literal["sonarr", "radarr"]
    guide: TrashGuideStatusDto
    options: TrashGuideOptionsDto | None
    server: TrashServerStateDto
    server_error: str = ""
    settings: TrashSyncSettings
    applied_at: datetime | None = None
    can_restore: bool = False


class TrashChangeDto(BaseModel):
    name: str
    action: Literal["add", "update", "remove"]
    before: str = ""
    after: str = ""
    # 新值来自管理员自己的修改，而不是指南
    custom: bool = False


class TrashChangeGroupDto(BaseModel):
    section: Literal["profile", "scores", "sizes", "naming", "formats"]
    title: str
    changes: list[TrashChangeDto]
    # 所属的质量配置；其他部分为空
    profile_id: int | None = None


class TrashPreviewResponse(BaseModel):
    """将要写入的全部改动；``fingerprint`` 用于确认写入的正是看到的内容。"""

    fingerprint: str
    groups: list[TrashChangeGroupDto]
    # 需要管理员处理的问题
    issues: list[str]
    # 服务器不支持而跳过的内容，无需处理
    notes: list[str]
    # 会修改质量配置，已有影片可能因此重新下载
    may_redownload: bool


class TrashApplyRequest(BaseModel):
    fingerprint: str = Field(max_length=64)


class TrashActionResponse(BaseModel):
    message: str
