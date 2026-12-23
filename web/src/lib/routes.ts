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

interface Option<T> {
  value: T
  label: string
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
  /** 可指定为接收人的管理员。 */
  admins: Option<number>[]
  events: Option<string>[]
  bindCommand: string
  status: { text: string; tone: Tone }
}

/** 路由指定的接收人；已失去权限的管理员不再计入，结果为空表示发给全部管理员。 */
export const selectedAdmins = (config: NotificationRoute | null, admins: Option<number>[]) =>
  (config?.admin_ids ?? []).filter((id) => admins.some((admin) => admin.value === id))

/** 管理员选项；重名时附上 ID 以便区分。 */
const adminOptions = ({ admins }: NotificationRoutes): Option<number>[] =>
  admins.map(({ id, name }) => ({
    value: id,
    label: admins.some((other) => other.id !== id && other.name === name) ? `${name}（${id}）` : name,
  }))

function describeTarget(config: NotificationRoute | null, mode: string, admins: Option<number>[]): string {
  if (mode === 'forum_topic' && config?.target_topic_id) return `话题 ${config.target_topic_id}`
  if (mode === 'admin_dm_group') {
    const count = selectedAdmins(config, admins).length
    if (count) return `${ROUTE_TARGETS[mode]} · ${count} 人`
  }
  return ROUTE_TARGETS[mode] ?? mode
}

const eventOptions = (meta: RouteCategoryMeta, serverType?: string) =>
  (meta.optional_events ?? [])
    .filter((event) => !serverType || !event.server_types?.length || event.server_types.includes(serverType))
    .map((event) => ({ value: event.event, label: event.label }))

export function globalRouteItems(data: NotificationRoutes): RouteItem[] {
  const admins = adminOptions(data)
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
      admins,
      events: eventOptions(meta),
      bindCommand: `/bind global ${meta.category}`,
      status: { text: describeTarget(config, mode, admins), tone: mode === 'disabled' ? 'neutral' : 'ok' },
    }
  })
}

export function serverRouteItems(
  data: NotificationRoutes,
  server: { id: number; server_type: string },
): RouteItem[] {
  const states = data.servers.find((item) => item.server_id === server.id)?.categories ?? {}
  const admins = adminOptions(data)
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
      admins,
      events: eventOptions(meta, server.server_type),
      bindCommand: `/bind ${server.id} ${BIND_NAMES[category]}`,
      status: {
        text: mode === 'inherit' ? '跟随全局' : describeTarget(config, mode, admins),
        tone: mode === 'inherit' || mode === 'disabled' ? 'neutral' : 'ok',
      },
    }
  })
}

/** 将测试接口返回的投递目标编码（如 `forum_topic:-100:8`、`admin_dm:5`）转换为文字。 */
export function describeDeliveredTarget(raw: string, admins: Option<number>[]): string {
  const [kind, chat, topic] = raw.split(':')
  if (!chat) return raw
  switch (kind) {
    case 'main_chat':
      return `主群（${chat}）`
    case 'forum_topic':
      return `群内话题（${chat} / ${topic}）`
    case 'chat':
      return `其他群组或频道（${chat}）`
    case 'admin_dm':
      return `管理员私聊（${admins.find((admin) => admin.value === Number(chat))?.label ?? chat}）`
    default:
      return raw
  }
}
