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
/** 各玩法页面共有的内容。 */
export type GameRound = Omit<SudokuRound, 'difficulty' | 'difficulty_label' | 'puzzle'>
export type OrderRound = Schemas['OrderRoundViewDto']
export type MemoryRound = Schemas['MemoryRoundViewDto']
export type LeaderboardBoard = NonNullable<UserInfo['leaderboards']>[number]
export type LeaderboardPeriod = NonNullable<
  NonNullable<paths['/api/miniapp/leaderboards/{board}']['get']['parameters']['query']>['period']
>

export type JoinPage = Schemas['JoinPageDto']
export type JoinNoticeContent = Schemas['JoinNoticeDto']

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

export type TrashSync = Schemas['TrashSyncResponse']
export type TrashSettings = Schemas['TrashSyncSettings']
export type TrashProfileChoice = Schemas['TrashProfileSync']
export type TrashOptions = Schemas['TrashGuideOptionsDto']
export type TrashFormatGroup = Schemas['TrashFormatGroupDto']
export type TrashChange = Schemas['TrashChangeDto']
export type TrashPreview = Schemas['TrashPreviewResponse']
export type TrashServerState = Schemas['TrashServerStateDto']
export type TrashServerProfile = Schemas['TrashServerProfileDto']

export type MyRequest = Schemas['MyRequestDto']
export type ScoreReason = Schemas['ScoreRecordDto']['reason']
export type MediaIssue = Schemas['MediaIssueDto']
export type AdminMediaIssue = Schemas['AdminMediaIssueDto']
export type MediaIssueKind = MediaIssue['kind']
export type MediaDevice = Schemas['MediaDeviceDto']

export type RedPacket = Schemas['RedPacketDto']
export type Lottery = Schemas['LotteryDto']
export type LotteryWin = Schemas['LotteryWinDto']
export type LotteryWinner = Schemas['LotteryWinnerDto']
export type GiveawayAudience = Lottery['audience']
export type PrizeKind = Schemas['LotteryPrizeInput']['kind']
export type PrizeStatus = LotteryWin['status']
export type BlindBox = Schemas['BlindBoxDto']
export type BlindBoxConfig = Schemas['BlindBoxConfigDto']
export type BoxPrize = Schemas['BoxPrizeDto']
export type BoxPrizeKind = BoxPrize['kind']
export type BoxValues = Schemas['BoxValuesDto']

/** 该接口在后端返回未声明模型的字典，类型在此手工维护。 */
export interface ArrResources {
  profiles: { id: number; name: string }[]
  folders: { path: string }[]
}
export type TrashGuideProfile = Schemas['TrashGuideProfileDto']
export type TrashGuideFormat = Schemas['TrashGuideFormatDto']
export type TrashQualitySize = Schemas['TrashQualitySizeDto']
export type TrashSizeLimit = Schemas['TrashSizeLimit']
