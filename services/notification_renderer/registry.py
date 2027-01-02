"""通知载荷联合类型、事件渲染器注册表与渲染入口。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from models.events import NotificationEvent
from services.notification_renderer.account import (
    AccountDeletedPayload,
    AdminUserActionPayload,
    AutoRenewFailedPayload,
    AutoRenewSuccessPayload,
    BillingCycleResetPayload,
    ExpiryBanPayload,
    GraceDeleteReminderPayload,
    LoginLockedPayload,
    PreExpiryReminderPayload,
    SecurityLockedPayload,
    SelfActionReceiptPayload,
    TrafficAutoSuspendedPayload,
    TrafficQuota80Payload,
    TrafficQuota100Payload,
    TrafficUnsuspendedPayload,
    WatchTimeRenewalEligiblePayload,
    _render_account_deleted,
    _render_account_deleted_for_admin,
    _render_admin_user_action,
    _render_auto_renew_failed,
    _render_auto_renew_success,
    _render_billing_cycle_reset,
    _render_expiry_ban,
    _render_expiry_ban_for_admin,
    _render_grace_delete_reminder,
    _render_login_locked,
    _render_pre_expiry_reminder,
    _render_security_locked,
    _render_self_action_receipt,
    _render_traffic_auto_suspended,
    _render_traffic_quota_80,
    _render_traffic_quota_100,
    _render_traffic_unsuspended,
    _render_watch_time_renewal_eligible,
)
from services.notification_renderer.arr import (
    RadarrDeletePayload,
    RadarrDownloadPayload,
    RadarrGrabPayload,
    RadarrMovieAddPayload,
    RadarrRenamePayload,
    SonarrDeletePayload,
    SonarrDownloadPayload,
    SonarrGrabPayload,
    SonarrRenamePayload,
    SonarrSeriesAddPayload,
    _render_radarr_delete,
    _render_radarr_download,
    _render_radarr_grab,
    _render_radarr_movie_add,
    _render_radarr_rename,
    _render_sonarr_delete,
    _render_sonarr_download,
    _render_sonarr_grab,
    _render_sonarr_rename,
    _render_sonarr_series_add,
)
from services.notification_renderer.base import RenderedNotification
from services.notification_renderer.community import (
    MemberLeftCleanupAuditPayload,
    ScoreSettlementReportPayload,
    ServiceAnnouncementPayload,
    SharedDevicePayload,
    SuspiciousBehaviorPayload,
    VerificationHelpPayload,
    VerificationRejectAuditPayload,
    VerificationRejectSummaryPayload,
    WatchTimeLeaderboardPayload,
    _render_member_left_cleanup_audit,
    _render_score_settlement_report,
    _render_service_announcement,
    _render_shared_device,
    _render_suspicious_behavior,
    _render_verification_help,
    _render_verification_reject_audit,
    _render_watch_time_leaderboard,
)
from services.notification_renderer.issues import (
    MediaIssueHandledPayload,
    MediaIssueSubmitPayload,
    _render_media_issue_handled,
    _render_media_issue_submit,
)
from services.notification_renderer.library import (
    EmbyLibraryNewPayload,
    JellyfinLibraryNewPayload,
    MediaLibraryDeletedPayload,
    _render_emby_library_new,
    _render_jellyfin_library_new,
    _render_media_library_deleted,
)
from services.notification_renderer.ops import (
    ArrHealthIssuePayload,
    ArrHealthRestoredPayload,
    ArrManualInteractionPayload,
    ArrTestPayload,
    BatchTrafficReleaseSummaryPayload,
    CleanupInactiveSummaryPayload,
    DbBackupFailedPayload,
    ExternalServerErrorPayload,
    ExternalServerRecoveredPayload,
    LifecycleRetryAlertPayload,
    MediaAuthRiskPayload,
    MediaSubtitleFailedPayload,
    MediaSystemTestPayload,
    MediaTaskFailedPayload,
    MediaUserLockedOutPayload,
    MkvPathUnmappedPayload,
    MkvProcessFailedPayload,
    NfoProcessFailedPayload,
    NsfwRevokeRetryAlertPayload,
    OrphanSessionsSummaryPayload,
    QbShareLimitFailedPayload,
    SecurityLockSummaryPayload,
    StartupCalibrationSummaryPayload,
    SystemTestPayload,
    TelegramDeliveryDegradedPayload,
    TranslatorErrorPayload,
    TrashGuidesRecoveredPayload,
    TrashGuidesUnsupportedPayload,
    TrashGuidesUpdatePayload,
    UserPolicySyncSummaryPayload,
    _render_arr_health_issue,
    _render_arr_health_restored,
    _render_arr_manual_interaction,
    _render_arr_test,
    _render_batch_traffic_release_summary,
    _render_cleanup_inactive_summary,
    _render_db_backup_failed,
    _render_external_server_error,
    _render_external_server_recovered,
    _render_lifecycle_retry_alert,
    _render_media_auth_risk,
    _render_media_subtitle_failed,
    _render_media_system_test,
    _render_media_task_failed,
    _render_media_user_locked_out,
    _render_mkv_path_unmapped,
    _render_mkv_process_failed,
    _render_nfo_process_failed,
    _render_nsfw_revoke_retry_alert,
    _render_orphan_sessions_summary,
    _render_qb_share_limit_failed,
    _render_security_lock_summary,
    _render_startup_calibration_summary,
    _render_system_test,
    _render_telegram_delivery_degraded,
    _render_translator_error,
    _render_trash_guides_recovered,
    _render_trash_guides_unsupported,
    _render_trash_guides_update,
    _render_user_policy_sync_summary,
)
from services.notification_renderer.requests import (
    RequestApprovedPayload,
    RequestArrFailedPayload,
    RequestCompletedPayload,
    RequestExpiredPayload,
    RequestFollowClosedPayload,
    RequestRejectedPayload,
    RequestSubmitPayload,
    _render_request_approved,
    _render_request_arr_failed,
    _render_request_completed,
    _render_request_expired,
    _render_request_follow_closed,
    _render_request_rejected,
    _render_request_submit,
)

NotificationPayload = (
    SonarrDownloadPayload
    | SonarrSeriesAddPayload
    | SonarrGrabPayload
    | SonarrRenamePayload
    | SonarrDeletePayload
    | RadarrDownloadPayload
    | RadarrMovieAddPayload
    | RadarrGrabPayload
    | RadarrRenamePayload
    | RadarrDeletePayload
    | EmbyLibraryNewPayload
    | JellyfinLibraryNewPayload
    | MediaLibraryDeletedPayload
    | RequestSubmitPayload
    | RequestApprovedPayload
    | RequestRejectedPayload
    | RequestCompletedPayload
    | RequestArrFailedPayload
    | RequestExpiredPayload
    | RequestFollowClosedPayload
    | MediaIssueSubmitPayload
    | MediaIssueHandledPayload
    | PreExpiryReminderPayload
    | AutoRenewSuccessPayload
    | AutoRenewFailedPayload
    | ExpiryBanPayload
    | GraceDeleteReminderPayload
    | AccountDeletedPayload
    | LoginLockedPayload
    | SecurityLockedPayload
    | WatchTimeRenewalEligiblePayload
    | BillingCycleResetPayload
    | TrafficQuota80Payload
    | TrafficQuota100Payload
    | TrafficAutoSuspendedPayload
    | TrafficUnsuspendedPayload
    | AdminUserActionPayload
    | SelfActionReceiptPayload
    | ArrManualInteractionPayload
    | ArrHealthIssuePayload
    | ArrHealthRestoredPayload
    | ArrTestPayload
    | MediaAuthRiskPayload
    | MediaUserLockedOutPayload
    | MediaTaskFailedPayload
    | MediaSubtitleFailedPayload
    | MediaSystemTestPayload
    | MkvProcessFailedPayload
    | MkvPathUnmappedPayload
    | NfoProcessFailedPayload
    | TranslatorErrorPayload
    | QbShareLimitFailedPayload
    | ExternalServerErrorPayload
    | ExternalServerRecoveredPayload
    | LifecycleRetryAlertPayload
    | NsfwRevokeRetryAlertPayload
    | DbBackupFailedPayload
    | CleanupInactiveSummaryPayload
    | StartupCalibrationSummaryPayload
    | OrphanSessionsSummaryPayload
    | UserPolicySyncSummaryPayload
    | SecurityLockSummaryPayload
    | TrashGuidesUpdatePayload
    | TrashGuidesUnsupportedPayload
    | TrashGuidesRecoveredPayload
    | BatchTrafficReleaseSummaryPayload
    | TelegramDeliveryDegradedPayload
    | ScoreSettlementReportPayload
    | WatchTimeLeaderboardPayload
    | ServiceAnnouncementPayload
    | VerificationRejectAuditPayload
    | VerificationRejectSummaryPayload
    | VerificationHelpPayload
    | SuspiciousBehaviorPayload
    | SharedDevicePayload
    | MemberLeftCleanupAuditPayload
    | SystemTestPayload
)


_RENDERERS: dict[NotificationEvent, Callable[[Any], RenderedNotification]] = {
    NotificationEvent.SONARR_DOWNLOAD: _render_sonarr_download,
    NotificationEvent.SONARR_SERIES_ADD: _render_sonarr_series_add,
    NotificationEvent.SONARR_GRAB: _render_sonarr_grab,
    NotificationEvent.SONARR_RENAME: _render_sonarr_rename,
    NotificationEvent.SONARR_DELETE: _render_sonarr_delete,
    NotificationEvent.RADARR_DOWNLOAD: _render_radarr_download,
    NotificationEvent.RADARR_MOVIE_ADD: _render_radarr_movie_add,
    NotificationEvent.RADARR_GRAB: _render_radarr_grab,
    NotificationEvent.RADARR_RENAME: _render_radarr_rename,
    NotificationEvent.RADARR_DELETE: _render_radarr_delete,
    NotificationEvent.EMBY_LIBRARY_NEW: _render_emby_library_new,
    NotificationEvent.JELLYFIN_LIBRARY_NEW: _render_jellyfin_library_new,
    NotificationEvent.MEDIA_LIBRARY_DELETED: _render_media_library_deleted,
    NotificationEvent.REQUEST_SUBMIT: _render_request_submit,
    NotificationEvent.REQUEST_APPROVED: _render_request_approved,
    NotificationEvent.REQUEST_REJECTED: _render_request_rejected,
    NotificationEvent.REQUEST_COMPLETED: _render_request_completed,
    NotificationEvent.REQUEST_ARR_FAILED: _render_request_arr_failed,
    NotificationEvent.REQUEST_EXPIRED: _render_request_expired,
    NotificationEvent.REQUEST_FOLLOW_CLOSED: _render_request_follow_closed,
    NotificationEvent.MEDIA_ISSUE_SUBMIT: _render_media_issue_submit,
    NotificationEvent.MEDIA_ISSUE_HANDLED: _render_media_issue_handled,
    NotificationEvent.PRE_EXPIRY_REMINDER: _render_pre_expiry_reminder,
    NotificationEvent.AUTO_RENEW_SUCCESS: _render_auto_renew_success,
    NotificationEvent.AUTO_RENEW_FAILED: _render_auto_renew_failed,
    NotificationEvent.EXPIRY_BAN: _render_expiry_ban,
    NotificationEvent.GRACE_DELETE_REMINDER: _render_grace_delete_reminder,
    NotificationEvent.ACCOUNT_DELETED: _render_account_deleted,
    NotificationEvent.SECURITY_LOCKED: _render_security_locked,
    NotificationEvent.LOGIN_LOCKED: _render_login_locked,
    NotificationEvent.WATCH_TIME_RENEWAL_ELIGIBLE: _render_watch_time_renewal_eligible,
    NotificationEvent.BILLING_CYCLE_RESET: _render_billing_cycle_reset,
    NotificationEvent.TRAFFIC_QUOTA_80: _render_traffic_quota_80,
    NotificationEvent.TRAFFIC_QUOTA_100: _render_traffic_quota_100,
    NotificationEvent.TRAFFIC_AUTO_SUSPENDED: _render_traffic_auto_suspended,
    NotificationEvent.TRAFFIC_UNSUSPENDED: _render_traffic_unsuspended,
    NotificationEvent.ADMIN_USER_ACTION: _render_admin_user_action,
    NotificationEvent.SELF_ACTION_RECEIPT: _render_self_action_receipt,
    NotificationEvent.ARR_MANUAL_INTERACTION: _render_arr_manual_interaction,
    NotificationEvent.ARR_HEALTH_ISSUE: _render_arr_health_issue,
    NotificationEvent.ARR_HEALTH_RESTORED: _render_arr_health_restored,
    NotificationEvent.ARR_TEST: _render_arr_test,
    NotificationEvent.MEDIA_AUTH_RISK: _render_media_auth_risk,
    NotificationEvent.MEDIA_USER_LOCKED_OUT: _render_media_user_locked_out,
    NotificationEvent.MEDIA_TASK_FAILED: _render_media_task_failed,
    NotificationEvent.MEDIA_SUBTITLE_FAILED: _render_media_subtitle_failed,
    NotificationEvent.MEDIA_SYSTEM_TEST: _render_media_system_test,
    NotificationEvent.MKV_PROCESS_FAILED: _render_mkv_process_failed,
    NotificationEvent.MKV_PATH_UNMAPPED: _render_mkv_path_unmapped,
    NotificationEvent.NFO_PROCESS_FAILED: _render_nfo_process_failed,
    NotificationEvent.TRANSLATOR_ERROR: _render_translator_error,
    NotificationEvent.QB_SHARE_LIMIT_FAILED: _render_qb_share_limit_failed,
    NotificationEvent.EXTERNAL_SERVER_ERROR: _render_external_server_error,
    NotificationEvent.EXTERNAL_SERVER_RECOVERED: _render_external_server_recovered,
    NotificationEvent.LIFECYCLE_RETRY_ALERT: _render_lifecycle_retry_alert,
    NotificationEvent.NSFW_REVOKE_RETRY_ALERT: _render_nsfw_revoke_retry_alert,
    NotificationEvent.DB_BACKUP_FAILED: _render_db_backup_failed,
    NotificationEvent.CLEANUP_INACTIVE_SUMMARY: _render_cleanup_inactive_summary,
    NotificationEvent.STARTUP_CALIBRATION_SUMMARY: _render_startup_calibration_summary,
    NotificationEvent.ORPHAN_SESSIONS_SUMMARY: _render_orphan_sessions_summary,
    NotificationEvent.USER_POLICY_SYNC_SUMMARY: _render_user_policy_sync_summary,
    NotificationEvent.SECURITY_LOCK_SUMMARY: _render_security_lock_summary,
    NotificationEvent.TRASH_GUIDES_UPDATE: _render_trash_guides_update,
    NotificationEvent.TRASH_GUIDES_UNSUPPORTED: _render_trash_guides_unsupported,
    NotificationEvent.TRASH_GUIDES_RECOVERED: _render_trash_guides_recovered,
    NotificationEvent.BATCH_TRAFFIC_RELEASE_SUMMARY: _render_batch_traffic_release_summary,
    NotificationEvent.TELEGRAM_DELIVERY_DEGRADED: _render_telegram_delivery_degraded,
    NotificationEvent.SCORE_SETTLEMENT_REPORT: _render_score_settlement_report,
    NotificationEvent.WATCH_TIME_LEADERBOARD: _render_watch_time_leaderboard,
    NotificationEvent.SERVICE_ANNOUNCEMENT: _render_service_announcement,
    NotificationEvent.VERIFICATION_REJECT_AUDIT: _render_verification_reject_audit,
    NotificationEvent.VERIFICATION_HELP: _render_verification_help,
    NotificationEvent.SUSPICIOUS_BEHAVIOR: _render_suspicious_behavior,
    NotificationEvent.SHARED_DEVICE: _render_shared_device,
    NotificationEvent.MEMBER_LEFT_CLEANUP_AUDIT: _render_member_left_cleanup_audit,
    NotificationEvent.SYSTEM_TEST: _render_system_test,
}


# 同时发给用户与管理员的事件：用户版本以“您”称呼且不含身份，管理员需要单独的版本
_ADMIN_RENDERERS: dict[
    NotificationEvent, Callable[[Any, int, str], RenderedNotification]
] = {
    NotificationEvent.EXPIRY_BAN: _render_expiry_ban_for_admin,
    NotificationEvent.ACCOUNT_DELETED: _render_account_deleted_for_admin,
}


# 模块加载期强制校验所有 NotificationEvent 均已注册对应强类型渲染器
assert len(_RENDERERS) == len(NotificationEvent) and set(_RENDERERS) == set(
    NotificationEvent
), f"通知渲染器未覆盖全部事件: {set(NotificationEvent) - set(_RENDERERS)}"


class NotificationRenderer:
    """强类型通知渲染器入口类。"""

    @staticmethod
    def render(payload: NotificationPayload) -> RenderedNotification:
        """将强类型通知载荷渲染为 Telegram HTML 与站内摘要产物。

        Args:
            payload: 与 ``NotificationEvent`` 对应的强类型载荷实例。

        Returns:
            包含标题、纯文本摘要、转义后 Telegram HTML 及可选附件/按钮的 ``RenderedNotification``。

        Raises:
            ValueError: 当载荷对应的通知事件尚未注册渲染器时抛出。
        """
        renderer = _RENDERERS.get(payload.event)
        if renderer is None:
            raise ValueError(f"未注册通知事件渲染器: {payload.event.value}")
        return renderer(payload)

    @staticmethod
    def has_admin_version(event: NotificationEvent) -> bool:
        """返回事件是否有单独的管理员版本。"""
        return event in _ADMIN_RENDERERS

    @staticmethod
    def render_for_admin(
        payload: NotificationPayload, *, user_id: int, user_name: str
    ) -> RenderedNotification:
        """渲染发给管理员的版本，并写明所属的 Telegram 用户。"""
        return _ADMIN_RENDERERS[payload.event](payload, user_id, user_name)
