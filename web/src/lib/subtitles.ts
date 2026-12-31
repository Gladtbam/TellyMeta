import type { components } from '@/api/schema'

type SubtitleFormat = components['schemas']['SystemConfigResponse']['subtitle_formats'][number]

/** 可以上传的字幕格式，顺序与后端一致。 */
export const SUBTITLE_FORMATS: { value: SubtitleFormat; label: string }[] = [
  { value: 'ass', label: 'ASS / SSA' },
  { value: 'srt', label: 'SRT' },
  { value: 'vtt', label: 'VTT' },
  { value: 'sub', label: 'SUB / IDX' },
  { value: 'sup', label: 'SUP' },
]
