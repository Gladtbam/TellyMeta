import type { DefaultUserPolicy, ServerConfig, ServerCreate, ServerUpdate } from '@/api/types'
import { localInputToTimestamp, timestampToLocalInput } from '@/lib/format'
import { serverKind } from '@/lib/server'

/** 接口以固定掩码代表已保存的 API Key。 */
const API_KEY_MASK = '******'
const SECONDS_PER_HOUR = 3600
const BYTES_PER_GIB = 1024 ** 3

type PointsMode = 'fixed' | 'ratio'

/** 服务器表单；时长与流量使用便于填写的单位，留空的数字为 null。 */
export interface ServerForm {
  server_type: string
  name: string
  url: string
  public_url: string
  api_key: string
  is_enabled: boolean

  qb_username: string
  qb_torrent_limit: number | null
  qb_server_id: number | null
  allow_nfo: boolean
  enable_mkv_process: boolean
  path_mappings: { remote: string; local: string }[]

  registration_mode: string
  registration_count_limit: number | null
  registration_deadline: string
  registration_external_url: string
  registration_external_parser: string
  registration_pin_announcement: boolean
  registration_pin_notify: boolean
  registration_expiry_months: number | null
  code_expiry_days: number | null
  tos: string

  nsfw_enabled: boolean
  allow_subtitle_upload: boolean
  enable_llm_translate: boolean
  allow_request: boolean
  request_points_mode: PointsMode
  request_points_fixed: number | null
  request_points_ratio: number | null
  rename_points_mode: PointsMode
  rename_points_fixed: number | null
  rename_points_ratio: number | null
  enable_watch_time: boolean
  enable_watch_time_renewal: boolean
  renewal_threshold_hours: number | null
  enable_traffic: boolean
  enable_traffic_alert: boolean
  enable_traffic_auto_suspend: boolean
  traffic_quota_gib: number | null
  allow_traffic_pack: boolean
  traffic_pack_points_mode: PointsMode
  traffic_pack_points_fixed: number | null
  traffic_pack_points_ratio: number | null
  traffic_pack_size_gib: number | null

  policy: Omit<DefaultUserPolicy, 'max_bitrate_mbps' | 'max_concurrent_streams'> & {
    max_bitrate_mbps: number | null
    max_concurrent_streams: number | null
  }
}

const DEFAULT_POLICY: ServerForm['policy'] = {
  enabled: false,
  enable_media_playback: true,
  enable_video_transcoding: true,
  enable_audio_transcoding: true,
  enable_playback_remuxing: true,
  enable_content_downloading: true,
  enable_remote_access: true,
  enable_remote_control: false,
  is_hidden: true,
  max_bitrate_mbps: 0,
  max_concurrent_streams: 0,
  extra_json: '',
}

/** 换算单位并去除浮点误差，仅用于展示。 */
const scale = (value: number, unit: number) => Number((value / unit).toFixed(4))

/** 新增服务器的初始值。 */
export function newServerForm(): ServerForm {
  return {
    server_type: 'emby',
    name: '',
    url: '',
    public_url: '',
    api_key: '',
    is_enabled: true,
    qb_username: '',
    qb_torrent_limit: 43200,
    qb_server_id: null,
    allow_nfo: true,
    enable_mkv_process: true,
    path_mappings: [],
    registration_mode: 'default',
    registration_count_limit: 0,
    registration_deadline: '',
    registration_external_url: '',
    registration_external_parser: '',
    registration_pin_announcement: false,
    registration_pin_notify: true,
    registration_expiry_months: 1,
    code_expiry_days: 30,
    tos: '',
    nsfw_enabled: false,
    allow_subtitle_upload: true,
    enable_llm_translate: true,
    allow_request: false,
    request_points_mode: 'fixed',
    request_points_fixed: 0,
    request_points_ratio: 0,
    rename_points_mode: 'ratio',
    rename_points_fixed: 0,
    rename_points_ratio: 0.2,
    enable_watch_time: true,
    enable_watch_time_renewal: false,
    renewal_threshold_hours: 0,
    enable_traffic: false,
    enable_traffic_alert: true,
    enable_traffic_auto_suspend: false,
    traffic_quota_gib: 0,
    allow_traffic_pack: false,
    traffic_pack_points_mode: 'fixed',
    traffic_pack_points_fixed: 50,
    traffic_pack_points_ratio: 0.5,
    traffic_pack_size_gib: 10,
    policy: { ...DEFAULT_POLICY },
  }
}

export function toServerForm(server: ServerConfig): ServerForm {
  return {
    server_type: server.server_type,
    name: server.name,
    url: server.url,
    public_url: server.public_url ?? '',
    api_key: API_KEY_MASK,
    is_enabled: server.is_enabled,
    qb_username: server.qb_username ?? '',
    qb_torrent_limit: server.qb_torrent_limit,
    qb_server_id: server.qb_server_id ?? null,
    allow_nfo: server.allow_nfo,
    enable_mkv_process: server.enable_mkv_process,
    path_mappings: server.path_mappings.map(({ remote, local }) => ({ remote, local })),
    registration_mode: server.registration_mode ?? 'default',
    registration_count_limit: server.registration_count_limit,
    registration_deadline: timestampToLocalInput(server.registration_time_limit),
    registration_external_url: server.registration_external_url ?? '',
    registration_external_parser: server.registration_external_parser ?? '',
    registration_pin_announcement: server.registration_pin_announcement,
    registration_pin_notify: server.registration_pin_notify,
    registration_expiry_months: server.registration_expiry_months,
    code_expiry_days: server.code_expiry_days,
    tos: server.tos ?? '',
    nsfw_enabled: Boolean(server.nsfw_enabled),
    allow_subtitle_upload: server.allow_subtitle_upload,
    enable_llm_translate: server.enable_llm_translate,
    allow_request: server.allow_request,
    request_points_mode: server.request_points_mode as PointsMode,
    request_points_fixed: server.request_points_fixed,
    request_points_ratio: server.request_points_ratio,
    rename_points_mode: server.rename_points_mode as PointsMode,
    rename_points_fixed: server.rename_points_fixed,
    rename_points_ratio: server.rename_points_ratio,
    enable_watch_time: server.enable_watch_time,
    enable_watch_time_renewal: server.enable_watch_time_renewal,
    renewal_threshold_hours: scale(server.watch_time_renewal_threshold_seconds, SECONDS_PER_HOUR),
    enable_traffic: server.enable_traffic,
    enable_traffic_alert: server.enable_traffic_alert,
    enable_traffic_auto_suspend: server.enable_traffic_auto_suspend,
    traffic_quota_gib: scale(server.traffic_quota_bytes, BYTES_PER_GIB),
    allow_traffic_pack: server.allow_traffic_pack,
    traffic_pack_points_mode: server.traffic_pack_points_mode as PointsMode,
    traffic_pack_points_fixed: server.traffic_pack_points_fixed,
    traffic_pack_points_ratio: server.traffic_pack_points_ratio,
    traffic_pack_size_gib: server.traffic_pack_size_gib,
    policy: { ...DEFAULT_POLICY, ...server.default_user_policy },
  }
}

export function toPolicyPayload(policy: ServerForm['policy']): DefaultUserPolicy {
  return {
    ...policy,
    max_bitrate_mbps: policy.max_bitrate_mbps ?? 0,
    max_concurrent_streams: policy.max_concurrent_streams ?? 0,
    extra_json: policy.extra_json.trim(),
  }
}

/**
 * 转换为新增服务器的请求体，仅包含该类型适用的字段。
 * 数字留空仅可能出现在未显示的选项中，此时回退到默认值。
 */
export function toCreatePayload(form: ServerForm): Partial<ServerCreate> {
  const payload: Partial<ServerCreate> = {
    server_type: form.server_type,
    name: form.name.trim(),
    url: form.url.trim(),
    api_key: form.api_key.trim(),
    is_enabled: form.is_enabled,
  }

  switch (serverKind(form.server_type)) {
    case 'downloader':
      return {
        ...payload,
        qb_username: form.qb_username.trim(),
        qb_torrent_limit: form.qb_torrent_limit ?? 43200,
      }
    case 'arr':
      return {
        ...payload,
        qb_server_id: form.qb_server_id,
        allow_nfo: form.allow_nfo,
        enable_mkv_process: form.enable_mkv_process,
        path_mappings: form.path_mappings
          .map(({ remote, local }) => ({ remote: remote.trim(), local: local.trim() }))
          .filter(({ remote, local }) => remote && local),
      }
    case 'media':
      return {
        ...payload,
        public_url: form.public_url.trim(),
        registration_mode: form.registration_mode,
        registration_count_limit: form.registration_count_limit ?? 0,
        registration_time_limit: localInputToTimestamp(form.registration_deadline),
        registration_external_url: form.registration_external_url.trim(),
        registration_external_parser: form.registration_external_parser.trim(),
        registration_pin_announcement: form.registration_pin_announcement,
        registration_pin_notify: form.registration_pin_notify,
        registration_expiry_months: form.registration_expiry_months ?? 1,
        code_expiry_days: form.code_expiry_days ?? 30,
        tos: form.tos,
        nsfw_enabled: form.nsfw_enabled,
        allow_subtitle_upload: form.allow_subtitle_upload,
        enable_llm_translate: form.enable_llm_translate,
        allow_request: form.allow_request,
        request_points_mode: form.request_points_mode,
        request_points_fixed: form.request_points_fixed ?? 0,
        request_points_ratio: form.request_points_ratio ?? 0,
        rename_points_mode: form.rename_points_mode,
        rename_points_fixed: form.rename_points_fixed ?? 0,
        rename_points_ratio: form.rename_points_ratio ?? 0,
        enable_watch_time: form.enable_watch_time,
        enable_watch_time_renewal: form.enable_watch_time_renewal,
        watch_time_renewal_threshold_seconds: Math.round((form.renewal_threshold_hours ?? 0) * SECONDS_PER_HOUR),
        enable_traffic: form.enable_traffic,
        enable_traffic_alert: form.enable_traffic_alert,
        enable_traffic_auto_suspend: form.enable_traffic_auto_suspend,
        traffic_quota_bytes: Math.round((form.traffic_quota_gib ?? 0) * BYTES_PER_GIB),
        allow_traffic_pack: form.allow_traffic_pack,
        traffic_pack_points_mode: form.traffic_pack_points_mode,
        traffic_pack_points_fixed: form.traffic_pack_points_fixed ?? 50,
        traffic_pack_points_ratio: form.traffic_pack_points_ratio ?? 0.5,
        traffic_pack_size_gib: form.traffic_pack_size_gib ?? 10,
        default_user_policy: toPolicyPayload(form.policy),
      }
  }
}

/**
 * 仅提交改动过的字段。名额会随注册减少，NSFW 与默认策略会触发批量处理，
 * 因此不能用打开页面时的旧值覆盖；单位换算的舍入也不会改写未编辑的值。
 */
export function toUpdatePayload(form: ServerForm, saved: ServerForm): ServerUpdate {
  const previous = toCreatePayload(saved) as Record<string, unknown>
  const changed = Object.entries(toCreatePayload(form)).filter(
    ([key, value]) => JSON.stringify(value) !== JSON.stringify(previous[key]),
  )
  return Object.fromEntries(changed) as ServerUpdate
}
