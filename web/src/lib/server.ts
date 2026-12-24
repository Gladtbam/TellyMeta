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
