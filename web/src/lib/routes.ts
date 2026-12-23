import type { NotificationRoute, NotificationRoutes, RouteCategoryMeta } from '@/api/types'
import type { Tone } from './account'

export const ROUTE_TARGETS: Record<string, string> = {
  inherit: '跟随全局设置',
  disabled: '不发送',
  main_chat: '主群',
  forum_topic: '群内话题',
  chat_or_channel: '其他群组或频道',
  admin_dm_group: '管理员私聊',
}

/** 每类服务器可单独配置的通知。 */
const SERVER_CATEGORIES: Record<string, string[]> = {
  emby: ['media_library', 'ops_alert', 'account_lifecycle'],
  jellyfin: ['media_library', 'ops_alert', 'account_lifecycle'],
  sonarr: ['media_library', 'media_request', 'ops_alert'],
  radarr: ['media_library', 'media_request', 'ops_alert'],
  qbittorrent: ['ops_alert'],
}

/** `/bind <服务器ID> <类型>` 指令中的类型名称。 */
const BIND_NAMES: Record<string, string> = {
  media_library: 'notify',
  media_request: 'request',
  ops_alert: 'ops',
  account_lifecycle: 'lifecycle',
}

/** 一条可编辑的通知路由，全局与单台服务器共用。 */
export interface RouteItem {
  category: string
  label: string
  description: string
  serverId: number | null
  /** 当前选择的投递目标；`inherit` 表示跟随全局。 */
  mode: string
  config: NotificationRoute | null
  /** 供选择的投递目标。 */
  targets: string[]
  supportsEscalation: boolean
  events: { value: string; label: string }[]
  bindCommand: string
  status: { text: string; tone: Tone }
}

function describeTarget(config: NotificationRoute | null, mode: string): string {
  if (mode === 'forum_topic' && config?.target_topic_id) return `话题 ${config.target_topic_id}`
  return ROUTE_TARGETS[mode] ?? mode
}

const eventOptions = (meta: RouteCategoryMeta, serverType?: string) =>
  (meta.optional_events ?? [])
    .filter((event) => !serverType || !event.server_types?.length || event.server_types.includes(serverType))
    .map((event) => ({ value: event.event, label: event.label }))

export function globalRouteItems(data: NotificationRoutes): RouteItem[] {
  return data.categories.map((meta) => {
    const config = data.global_routes.find((route) => route.category === meta.category) ?? null
    const mode = config?.target_type ?? 'disabled'
    return {
      category: meta.category,
      label: meta.label,
      description: meta.description,
      serverId: null,
      mode,
      config,
      targets: meta.allowed_target_types,
      supportsEscalation: meta.supports_escalate_admin_dm,
      events: eventOptions(meta),
      bindCommand: `/bind global ${meta.category}`,
      status: { text: describeTarget(config, mode), tone: mode === 'disabled' ? 'neutral' : 'ok' },
    }
  })
}

export function serverRouteItems(
  data: NotificationRoutes,
  server: { id: number; server_type: string },
): RouteItem[] {
  const states = data.servers.find((item) => item.server_id === server.id)?.categories ?? {}
  const metas = data.server_categories?.length ? data.server_categories : data.categories

  return (SERVER_CATEGORIES[server.server_type] ?? []).flatMap((category) => {
    const meta = metas.find((item) => item.category === category)
    if (!meta) return []
    const state = states[category]
    const inherits = meta.inherits_global

    let config: NotificationRoute | null = null
    if (state?.is_override) config = state.override ?? null
    // 旧版按服务器保存的话题仍在生效，展示为当前配置，保存后转为正式路由
    else if (!inherits && state?.source === 'legacy_topic') config = state.effective
    const mode = config?.target_type ?? (inherits ? 'inherit' : 'disabled')

    const copy = meta.server_type_labels?.[server.server_type]
    return {
      category,
      label: copy?.label ?? meta.label,
      description: copy?.description ?? meta.description,
      serverId: server.id,
      mode,
      config,
      targets: inherits ? ['inherit', ...meta.allowed_target_types] : meta.allowed_target_types,
      supportsEscalation: meta.supports_escalate_admin_dm,
      events: eventOptions(meta, server.server_type),
      bindCommand: `/bind ${server.id} ${BIND_NAMES[category]}`,
      status: {
        text: mode === 'inherit' ? '跟随全局' : describeTarget(config, mode),
        tone: mode === 'inherit' || mode === 'disabled' ? 'neutral' : 'ok',
      },
    }
  })
}

/** 将测试接口返回的投递目标编码（如 `forum_topic:-100:8`）转换为文字。 */
export function describeDeliveredTarget(raw: string): string {
  const [kind = '', chat, topic] = raw.split(':')
  if (kind === 'forum_topic' && chat && topic) return `群内话题（${chat} / ${topic}）`
  const label = ROUTE_TARGETS[kind] ?? raw
  return chat && ROUTE_TARGETS[kind] ? `${label}（${chat}）` : label
}
