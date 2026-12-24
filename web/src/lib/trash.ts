import type {
  TrashFormatGroup,
  TrashGuideFormat,
  TrashGuideProfile,
  TrashOptions,
  TrashProfileChoice,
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

/** 所选推荐配置可以使用的分组。 */
export const groupsOf = (options: TrashOptions, guideId: string) =>
  options.groups.filter((group) => group.profile_ids.includes(guideId))

export const isGroupOn = (choice: TrashProfileChoice, group: TrashFormatGroup) =>
  choice.groups?.[group.id] ?? group.default

/** 记录与默认值不同的选择；改回默认值时删除记录，以后跟随指南变化。 */
export function setChoice(record: Record<string, boolean>, id: string, value: boolean, fallback: boolean) {
  if (value === fallback) delete record[id]
  else record[id] = value
}

/** 推荐配置必定包含、不能取消的格式。 */
export const isFixed = (guide: TrashGuideProfile, format: TrashFormatGroup['formats'][number]) =>
  format.required || guide.format_ids.includes(format.id)

/** 当前选择包含的全部格式，与服务端的计算方式一致。 */
export function selectedFormatIds(options: TrashOptions, guide: TrashGuideProfile, choice: TrashProfileChoice): string[] {
  const selected = new Set(guide.format_ids)
  for (const group of groupsOf(options, guide.id)) {
    if (!isGroupOn(choice, group)) continue
    for (const format of group.formats) {
      if (isFixed(guide, format) || (choice.formats?.[format.id] ?? format.default)) selected.add(format.id)
    }
  }
  for (const id of choice.extra_formats ?? []) selected.add(id)
  return [...selected]
}

export const guideScore = (format: TrashGuideFormat, scoreSet: string | null) =>
  format.scores[scoreSet ?? 'default'] ?? format.scores.default ?? 0

/** 与指南不同的修改数量，不含可选格式的开关。 */
export function countCustom(choice: TrashProfileChoice): number {
  const { cutoff, upgrade_allowed, min_format_score, cutoff_format_score, min_upgrade_format_score } = choice
  const rules = [cutoff, upgrade_allowed, min_format_score, cutoff_format_score, min_upgrade_format_score]
  const fields = choice.sync_qualities === false ? [] : [...rules, choice.language, choice.qualities]
  return (
    fields.filter((value) => value !== null && value !== undefined).length +
    Object.keys(choice.scores ?? {}).length +
    (choice.extra_formats?.length ?? 0) +
    Number(choice.reset_unmatched ?? false)
  )
}

/** 首选与最大体积达到该值时，指南表示不限。 */
const UNLIMITED = { radarr: { preferred: 1999, max: 2000 }, sonarr: { preferred: 995, max: 1000 } }
export function sizeText(serverType: 'radarr' | 'sonarr', field: 'min' | 'preferred' | 'max', value: number): string {
  return field !== 'min' && value >= UNLIMITED[serverType][field] ? '不限' : String(Number(value.toFixed(1)))
}
