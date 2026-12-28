import type {
  TrashChange,
  TrashFormatGroup,
  TrashGuideFormat,
  TrashGuideProfile,
  TrashOptions,
  TrashPreview,
  TrashProfileChoice,
  TrashServerProfile,
  TrashServerState,
} from '@/api/types'

/** 自定义分数允许的范围，与服务端一致。 */
export const MAX_SCORE = 1_000_000

const SIZE_LABELS: Record<string, string> = {
  movie: '电影',
  series: '剧集',
  anime: '动画',
  'sqp-streaming': 'SQP 流媒体',
  'sqp-uhd': 'SQP UHD 蓝光',
}
export const sizeLabel = (type: string) => SIZE_LABELS[type] ?? type

const SCHEME_WORDS: Record<string, string> = {
  default: '默认',
  standard: '标准',
  original: '保留原文件名',
  'p2p-scene': 'P2P / Scene 发布名',
  plex: 'Plex',
  emby: 'Emby',
  jellyfin: 'Jellyfin',
  anime: '动画',
  edition: '版本名',
  alt: '备选',
  imdb: 'IMDb',
  tmdb: 'TMDB',
  tvdb: 'TVDB',
}
/** 将方案名（如 `emby-anime-tmdb`）转换为便于阅读的名称。 */
export const schemeLabel = (id: string) =>
  SCHEME_WORDS[id] ??
  id
    .split('-')
    .map((word) => SCHEME_WORDS[word] ?? word)
    .join(' · ')

const CATEGORY_LABELS: Record<string, string> = {
  Standard: '标准',
  Anime: '动画',
  French: '法语',
  German: '德语',
  SQP: 'SQP（特殊配置）',
}
export const categoryLabel = (name: string) => CATEGORY_LABELS[name] ?? name

const GROUP_WORDS: Record<string, string> = {
  Optional: '可选',
  Required: '基础',
  'Streaming Services': '流媒体平台',
  Unwanted: '排除',
  Audio: '音频',
  'HDR Formats': 'HDR',
  'Release Groups': '发布组',
  'Unwanted Formats': '不想要的版本',
  'Audio Channels': '声道',
  'Audio Formats': '音轨格式',
  General: '通用',
  Miscellaneous: '其他',
  Anime: '动画',
  Asian: '亚洲',
  Dutch: '荷兰',
  French: '法语',
  German: '德语',
  UK: '英国',
  HQ: '高质量',
  Resolutions: '分辨率',
  Accessibility: '无障碍版本',
  'Movie Versions': '电影版本',
  'Series Versions': '剧集版本',
  'Season Packs': '整季打包',
  'Language Profiles': '语言',
  'Anime Versions': '动画版本号',
  'Repack/Proper': '修正版',
}
/** 将 `[Streaming Services] General` 转换为 `流媒体平台 · 通用`；没有译名的部分保留原文。 */
export function groupLabel(name: string): string {
  const [, prefix, rest] = /^\[(.+?)\]\s*(.+)$/.exec(name) ?? []
  const parts = prefix && rest ? [prefix, rest] : [name]
  return parts.map((part) => GROUP_WORDS[part] ?? part).join(' · ')
}

const SCORE_SET_WORDS: Record<string, string> = {
  default: '默认',
  anime: '动画',
  french: '法语',
  german: '德语',
  sonarr: '',
  radarr: '',
  multi: 'MULTi',
  web: 'WEB',
  ma: 'MA',
  hybrid: 'Hybrid',
}
/** 将 `french-anime-multi` 转换为 `法语 动画 MULTi`。 */
export const scoreSetLabel = (id: string) =>
  id
    .split('-')
    .map((word) => SCORE_SET_WORDS[word] ?? (/\d/.test(word) ? word : word.toUpperCase()))
    .filter(Boolean)
    .join(' ')

/** 没有使用推荐配置，自己从指南的全部格式中挑选。 */
export const isPicked = (choice: TrashProfileChoice) => choice.guide_id === ''

/** 所选推荐配置可以使用的分组；不使用推荐配置时是全部分组，同类的排在一起。 */
export const groupsOf = (options: TrashOptions, guide: TrashGuideProfile | null) =>
  guide
    ? options.groups.filter((group) => group.profile_ids.includes(guide.id))
    : [...options.groups].sort((a, b) => a.name.localeCompare(b.name))

export const isGroupOn = (choice: TrashProfileChoice, group: TrashFormatGroup) =>
  choice.groups?.[group.id] ?? group.default

/** 记录与默认值不同的选择；改回默认值时删除记录，以后跟随指南变化。 */
export function setChoice(record: Record<string, boolean>, id: string, value: boolean, fallback: boolean) {
  if (value === fallback) delete record[id]
  else record[id] = value
}

/** 推荐配置必定包含、不能取消的格式。 */
export const isFixed = (guide: TrashGuideProfile | null, format: TrashFormatGroup['formats'][number]) =>
  guide !== null && (format.required || guide.format_ids.includes(format.id))

/** 当前选择包含的全部格式，与服务端的计算方式一致。 */
export function selectedFormatIds(
  options: TrashOptions,
  guide: TrashGuideProfile | null,
  choice: TrashProfileChoice,
): string[] {
  const selected = new Set(guide?.format_ids)
  for (const group of guide ? groupsOf(options, guide) : []) {
    if (!isGroupOn(choice, group)) continue
    for (const format of group.formats) {
      if (isFixed(guide, format) || (choice.formats?.[format.id] ?? format.default)) selected.add(format.id)
    }
  }
  for (const id of choice.extra_formats ?? []) selected.add(id)
  // 指南已移除的格式不再同步
  return options.formats.map((format) => format.id).filter((id) => selected.has(id))
}

/** 与 `id` 互斥、并且已经选中的格式。 */
export const conflictsWith = (options: TrashOptions, id: string, selected: Set<string>) =>
  options.conflicts.filter((entry) => entry.includes(id)).flatMap((entry) => entry.filter((other) => other !== id && selected.has(other)))

export const guideScore = (format: TrashGuideFormat, scoreSet: string | null) =>
  format.scores[scoreSet ?? 'default'] ?? format.scores.default ?? 0

/** 所用的评分集：由推荐配置决定，自己挑选格式时由管理员选择。 */
export const scoreSetOf = (guide: TrashGuideProfile | null, choice: TrashProfileChoice) =>
  guide ? guide.score_set : (choice.score_set ?? null)

/** 刚选择推荐配置时的状态：全部跟随指南的默认值；`guideId` 为空时不使用推荐配置，什么都不选。 */
export const newChoice = (profileId: number, guideId: string): TrashProfileChoice => ({
  profile_id: profileId,
  guide_id: guideId,
  sync_qualities: guideId !== '',
  reset_unmatched: false,
})

/** 推荐配置启用的画质，从最优到最差。 */
export const guideQualities = (guide: TrashGuideProfile) =>
  guide.qualities.filter((item) => item.allowed).map((item) => item.name)

/** 一个格式在质量配置中的分数：服务器现在的，以及写入后的。 */
export interface FormatScore {
  /** 服务器上没有这个格式时为空。 */
  current: number | null
  after: number | null
}
/** 与服务端规则一致：没有的格式写入 0 分时不算改动。 */
export const isScoreChanged = ({ current, after }: FormatScore) => (current ?? 0) !== (after ?? 0)

/** 对照服务器的当前分数，得出各格式写入后的分数。 */
export function compareScores(
  options: TrashOptions,
  guide: TrashGuideProfile | null,
  choice: TrashProfileChoice,
  server: TrashServerState,
  profile: TrashServerProfile,
) {
  const selected = new Set(selectedFormatIds(options, guide, choice))
  const scoreSet = scoreSetOf(guide, choice)
  const names = new Map((server.formats ?? []).flatMap((item) => (item.format_id ? [[item.format_id, item.name]] : [])))
  const synced = new Set(profile.synced_formats)

  function unselected(name: string): FormatScore {
    const current = profile.scores[name] ?? 0
    return { current, after: synced.has(name) || choice.reset_unmatched ? 0 : current }
  }
  const guideFormats = new Map(
    options.formats.map((format): [string, FormatScore] => {
      const name = names.get(format.id)
      if (!selected.has(format.id)) return [format.id, name === undefined ? { current: null, after: null } : unselected(name)]
      return [
        format.id,
        {
          current: name === undefined ? null : (profile.scores[name] ?? 0),
          after: choice.scores?.[format.id] ?? guideScore(format, scoreSet),
        },
      ]
    }),
  )
  /** 不在同步范围内、但有分数的格式。 */
  const others = (server.formats ?? [])
    .filter((item) => profile.scores[item.name] && !(item.format_id && selected.has(item.format_id)))
    .map((item) => ({ ...item, ...unselected(item.name) }))
  // 未选中的指南格式两边都有，只计一次
  const all = [...guideFormats.values(), ...others.filter((item) => !item.format_id)]
  return { guideFormats, others, changes: all.filter(isScoreChanged).length }
}

/** 按动作统计待写入的改动。 */
export function countActions(preview: TrashPreview | null): Record<TrashChange['action'] | 'total', number> {
  const counts = { add: 0, update: 0, remove: 0, total: 0 }
  for (const change of (preview?.groups ?? []).flatMap((group) => group.changes)) {
    counts[change.action] += 1
    counts.total += 1
  }
  return counts
}

/** 与指南不同的修改数量，不含可选格式的开关和自己挑选的格式。 */
export function countCustom(choice: TrashProfileChoice): number {
  const { cutoff, upgrade_allowed, min_format_score, cutoff_format_score, min_upgrade_format_score } = choice
  const rules = [cutoff, upgrade_allowed, min_format_score, cutoff_format_score, min_upgrade_format_score]
  const fields = choice.sync_qualities === false ? [] : [...rules, choice.language, choice.qualities]
  const added = choice.extra_formats ?? []
  const scored = Object.keys(choice.scores ?? {}).filter((id) => !isPicked(choice) || added.includes(id))
  return (
    fields.filter((value) => value !== null && value !== undefined).length +
    scored.length +
    (isPicked(choice) ? 0 : added.length) +
    Number(choice.reset_unmatched ?? false)
  )
}

/** 首选与最大体积达到该值时，指南表示不限。 */
const UNLIMITED = { radarr: { preferred: 1999, max: 2000 }, sonarr: { preferred: 995, max: 1000 } }
export function sizeText(serverType: 'radarr' | 'sonarr', field: 'min' | 'preferred' | 'max', value: number): string {
  return field !== 'min' && value >= UNLIMITED[serverType][field] ? '不限' : String(Number(value.toFixed(1)))
}
