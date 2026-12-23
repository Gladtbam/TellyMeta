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
