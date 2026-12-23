import type { Schemas } from './client'
import type { paths } from './schema'

export type UserInfo = Schemas['UserInfoDto']
export type MediaAccount = Schemas['MediaAccountDto']
export type AvailableServer = Schemas['AvailableServerDto']
export type PointsDiscount = Schemas['PointsDiscountInfoDto']
export type InboxItem = Schemas['NotificationInboxItemDto']
export type NotificationPreferences = Schemas['UserNotificationPreferencesDto']
export type OpsAlertLog = Schemas['OpsAlertLogDto']
export type MediaItem = Schemas['MediaItemDto']
export type SudokuRound = Schemas['SudokuRoundViewDto']
export type LeaderboardBoard = NonNullable<UserInfo['leaderboards']>[number]
export type LeaderboardPeriod = NonNullable<
  NonNullable<paths['/api/miniapp/leaderboards/{board}']['get']['parameters']['query']>['period']
>

export type SystemConfig = Schemas['SystemConfigResponse']
export type ServerConfig = Schemas['ServerDto']
export type ServerUpdate = Schemas['ServerUpdate']
export type ServerCreate = Schemas['ServerCreate']
export type DefaultUserPolicy = Schemas['DefaultUserPolicySpec']
export type NotificationRoutes = Schemas['NotificationRoutesResponse']
export type NotificationRoute = Schemas['NotificationRouteDto']
export type RouteCategoryMeta = Schemas['RouteCategoryMetaDto']
export type ServerRouteState = Schemas['ServerCategoryRouteStateDto']
export type RouteUpsert = Schemas['NotificationRouteUpsertDto']
export type GamesConfig = Schemas['ChatDropGamesConfigUpdateDto']
export type MediaAdminAccount = Schemas['MediaAdminAccountDto']
export type Library = Schemas['LibraryDto']

/** 以下两个接口在后端返回未声明模型的字典，类型在此手工维护。 */
export interface MediaRequest {
  id: number
  library_name: string
  media_type: string
  media_id: number
  title: string | null
  reserved_cost: number
  is_free: boolean
  cost_label: string
  status: string
  fail_reason: string | null
  created_at: string | null
}

export interface ArrResources {
  profiles: { id: number; name: string }[]
  folders: { path: string }[]
}
