export const SERVER_TYPE_LABELS: Record<string, string> = {
  emby: 'Emby',
  jellyfin: 'Jellyfin',
  sonarr: 'Sonarr',
  radarr: 'Radarr',
  qbittorrent: 'qBittorrent',
}

export type ServerKind = 'media' | 'arr' | 'downloader'

export function serverKind(type: string): ServerKind {
  if (type === 'emby' || type === 'jellyfin') return 'media'
  return type === 'qbittorrent' ? 'downloader' : 'arr'
}

/** 本机、局域网与容器主机名；用于提醒填写对外地址，不要求覆盖全部内网写法。 */
export function isPrivateUrl(url: string): boolean {
  if (!URL.canParse(url)) return false
  const { hostname } = new URL(url)
  if (/^(127|10)\.|^192\.168\.|^172\.(1[6-9]|2\d|3[01])\./.test(hostname)) return true
  return !hostname.includes('.') || /\.(local|lan|home|internal)$/.test(hostname)
}

export type MediaServerType = 'emby' | 'jellyfin'

/** 账号接口返回 `Emby`，服务器接口返回 `emby`；服务器已删除等无法识别的情况返回空。 */
export function mediaServerType(type: string): MediaServerType | null {
  const name = type.toLowerCase()
  return name === 'emby' || name === 'jellyfin' ? name : null
}

/** 提醒在第三方播放器中选对类型：两者的登录界面相似，选错后只会提示连接失败。 */
export function playerHint(type: MediaServerType): string {
  const other = type === 'emby' ? 'jellyfin' : 'emby'
  return `在播放器中请选 ${SERVER_TYPE_LABELS[type]}，不要选 ${SERVER_TYPE_LABELS[other]}`
}
