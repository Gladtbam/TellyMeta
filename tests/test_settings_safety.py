"""设置与告警：一次误填不能让程序无法启动，外部内容不能让告警失效。"""

from datetime import timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from telethon.extensions import html as telegram_html

import bootstrap.initialization
import bootstrap.lifespan
from clients.jellyfin_client import JellyfinClient
from core.database import async_session
from core.time_utils import utc_now
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from services.notification_renderer import (
    ExternalServerErrorPayload,
    MediaAuthRiskPayload,
    NotificationRenderer,
)
from services.notification_service import attach_external_client_hooks
from tests.support import AppEnv, FakeTelegram, login

POLICY = {
    "verification_timeout_minutes": 5,
    "verification_max_failures": 3,
    "account_delete_grace_days": 7,
    "account_renew_advance_days": 7,
    "request_expire_days": 7,
}
WELCOME = {
    "join_welcome_enabled": True,
    "join_welcome_text": "欢迎",
    "welcome_message_keep_minutes": 5,
    "join_mute_minutes": 0,
}
OPS = schema.SCHEDULES
BAD_SETTINGS = [
    ("llm", {"ai_api_key": "k", "ai_base_url": "http://[::1/v1"}),
    ("llm", {"ai_api_key": "k", "ai_base_url": "https://api.open\nai.com/v1"}),
    ("llm", {"ai_api_key": "k", "ai_base_url": "api.openai.com/v1"}),
    ("llm", {"ai_api_key": "密钥", "ai_base_url": "https://api.openai.com/v1"}),
    ("ops", {**OPS, "schedule_request_expire_hours": 10**11}),
    ("ops", {**OPS, "schedule_nsfw_retry_minutes": 10**9}),
    ("ops", {**OPS, "db_backup_retention_days": 10**7}),
    ("traffic", {"udp_host": "a" * 70}),
    ("traffic", {"udp_host": "0..0.0.0"}),
    ("traffic", {"flush_interval_seconds": 10**12}),
    ("policy", {**POLICY, "account_delete_grace_days": 10**7}),
    ("policy", {**POLICY, "account_renew_advance_days": 10**7}),
    ("policy", {**POLICY, "request_expire_days": 10**7}),
    ("policy", {**POLICY, "verification_timeout_minutes": 10**12}),
    ("policy", {**POLICY, "verification_max_failures": 101}),
    ("policy", {**POLICY, "verification_max_failures": -1}),
    ("join_welcome", {**WELCOME, "welcome_message_keep_minutes": 1441}),
    ("join_welcome", {**WELCOME, "welcome_message_keep_minutes": -1}),
    ("join_welcome", {**WELCOME, "join_mute_minutes": 43201}),
    ("join_welcome", {**WELCOME, "join_mute_minutes": -1}),
    ("join_welcome", {**WELCOME, "join_welcome_text": " \n "}),
    ("join_welcome", {**WELCOME, "join_welcome_text": "字" * 1001}),
]


async def save(values: dict[str, str]) -> None:
    async with async_session() as session:
        for key, value in values.items():
            await ConfigRepository(session).set_settings(key, value)


@pytest.mark.parametrize(("page", "body"), BAD_SETTINGS)
async def test_harmful_settings_are_refused(
    api: httpx2.AsyncClient, page: str, body: dict[str, Any]
):
    async def current() -> dict[str, Any]:
        response = await api.get("/api/settings/system", headers=login(1))
        assert response.status_code == 200
        return response.json()

    before = await current()
    url = f"/api/settings/system/{page}"
    response = await api.post(url, json=body, headers=login(1))
    assert response.status_code in (200, 400, 422)
    assert not response.json()["success"]
    assert await current() == before


@pytest.mark.parametrize("value", ["NaN", "1e999"])
async def test_numbers_must_be_finite(api: httpx2.AsyncClient, value: str):
    """这两种写法都能通过 JSON 解析，保存后会让计价与翻译出错。"""
    headers = login(1) | {"Content-Type": "application/json"}
    for page, name in (("llm", "ai_temperature"), ("points", "points_discount_rate")):
        response = await api.post(
            f"/api/settings/system/{page}",
            content=f'{{"{name}": {value}}}',
            headers=headers,
        )
        assert response.status_code == 422, response.text


async def test_startup_survives_harmful_saved_settings(
    live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """旧版本可能已经保存了这些值，升级后必须仍能启动，否则只能手动改数据库。"""
    await save(
        {
            ConfigRepository.KEY_ENABLE_LLM_TRANSLATE: "true",
            "system:ai_api_key": "k",
            "system:ai_base_url": "http://[::1/v1",
            "traffic:udp_host": "0..0.0.0",
            "ops:schedule_request_expire_hours": str(10**11),
            "ops:schedule_backup_db": "99",
            "policy:account_delete_grace_days": str(10**7),
        }
    )
    server_id, media = await live_env.add_media_server("emby")
    await live_env.add_user(9)
    await live_env.add_account(9, server_id, media.add_user("u9"))
    await live_env.update_account(
        9, server_id, expires_at=utc_now() - timedelta(minutes=5)
    )
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        assert app.state.scheduler.running
        assert app.state.ai_client is None
        jobs = {job.id for job in app.state.scheduler.get_jobs()}
        assert {"expire_pending_media_requests", "auto_backup_db"} <= jobs


async def test_old_unlimited_code_expiry_can_still_be_edited(
    api: httpx2.AsyncClient, live_env: AppEnv
):
    """旧版本允许填写任意有效期，升级后服务器设置仍要能打开并保存。"""
    server_id, _ = await live_env.add_media_server("emby", code_expiry_days=10**8)
    url = f"/api/settings/servers/{server_id}"
    assert (await api.get("/api/settings/servers", headers=login(1))).status_code == 200
    server = (await api.get(url, headers=login(1))).json()
    body = {"code_expiry_days": server["code_expiry_days"]}
    response = await api.patch(url, json=body, headers=login(1))
    assert response.status_code == 200 and response.json()["success"]


async def test_llm_key_is_not_sent_to_another_host(api: httpx2.AsyncClient):
    async def update(key: str, url: str) -> bool:
        body = {"ai_api_key": key, "ai_base_url": url}
        response = await api.post(
            "/api/settings/system/llm", json=body, headers=login(1)
        )
        return response.status_code < 400 and response.json()["success"]

    assert await update("secret", "https://api.openai.com/v1")
    assert not await update("******", "http://attacker.test/v1")
    assert await update("******", "https://api.openai.com/v2")
    assert await update("other", "http://attacker.test/v1")


def test_login_attack_alert_fits_in_one_message():
    """用户名由攻击者填写；过长的消息会被 Telegram 拒绝，并使后续告警进入冷却。"""
    rendered = NotificationRenderer.render(
        MediaAuthRiskPayload(
            server_name="Emby",
            username="<b>" * 3000,
            client_name="C" * 5000,
            device_name="😀" * 5000,
            remote_ip="203.0.113.7",
            failure_count=3,
            window_minutes=5,
        )
    )
    text, _ = telegram_html.parse(rendered.telegram_html)
    assert len(text.encode("utf-16-le")) // 2 < 1000
    assert "203.0.113.7" in text and "Emby" in text


def test_any_oversized_notification_is_shortened():
    rendered = NotificationRenderer.render(
        ExternalServerErrorPayload(
            server_name="😀<b>" * 3000,
            server_type="emby",
            operation="GET /",
            status_code=500,
            error_message="x",
        )
    )
    text, _ = telegram_html.parse(rendered.telegram_html)
    assert 1000 < len(text.encode("utf-16-le")) // 2 <= 4096


async def test_endpoint_error_does_not_hide_an_outage(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    keys: list[str] = []

    async def capture(_app: Any, _payload: Any, **kwargs: Any) -> bool:
        keys.append(kwargs["source_key"])
        return True

    monkeypatch.setattr(
        "services.notification_service.emit_notification_safely", capture
    )

    async def skip(_delay: float) -> None:
        return None

    monkeypatch.setattr("clients.base_client.asyncio.sleep", skip)
    is_down = False

    def handle(_request: httpx2.Request) -> httpx2.Response:
        if is_down:
            raise httpx2.ConnectError("refused")
        return httpx2.Response(500)

    http = httpx2.AsyncClient(
        base_url="http://m", transport=httpx2.MockTransport(handle)
    )
    client = JellyfinClient(http, "k", "jf")
    attach_external_client_hooks(
        client, app=env.app, server_id=1, server_name="jf", server_type="jellyfin"
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get("/Users")
    is_down = True
    with pytest.raises(httpx2.ConnectError):
        await client.get("/Users")
    endpoint_key, outage_key = keys[0], keys[-1]
    assert endpoint_key != outage_key


async def test_old_plaintext_is_purged_after_a_crash(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """加密已提交但旧值尚未从文件中清除时中断，下次启动要继续清理。"""
    results = iter([False, True])
    calls = 0

    async def purge() -> bool:
        nonlocal calls
        calls += 1
        return next(results)

    monkeypatch.setattr(bootstrap.initialization, "_purge_sqlite_free_pages", purge)
    key = ConfigRepository.KEY_SECRET_PURGE_PENDING
    await save({key: "true"})
    for expected in (1, 2, 2):
        ConfigRepository.cache.pop(key, None)  # 每次启动时缓存都是空的
        await bootstrap.initialization._purge_old_secrets()
        assert calls == expected


# 已经发布的设置键名。改名或删除会让服务器上保存过的设置悄悄变回默认值，
# 确实要改时必须同时用数据库升级脚本迁移旧数据，再更新这里。
PUBLISHED_KEYS = {
    "account": """
        blocked_username_words blocked_usernames
    """,
    "blind_box": """
        config
    """,
    "community": """
        announcement message_counts restart_notices
    """,
    "game": """
        allow_admin_participate allowed_topic_ids bomb_duration_seconds
        bomb_enabled bomb_max_number bomb_participation_reward bomb_weight
        boss_attack_interval_seconds boss_duration_seconds boss_enabled
        boss_max_attacks boss_players boss_weight
        card_follow_messages
        chest_duration_seconds chest_enabled chest_slots chest_weight
        cooldown_minutes daily_award_limit max_messages
        memory_duration_seconds memory_enabled memory_max_winners
        memory_pairs memory_weight min_active_users min_messages
        order_count order_duration_seconds order_enabled order_max_attempts
        order_max_winners order_min_solve_seconds order_weight
        quiz_duration_seconds quiz_enabled quiz_max_attempts
        quiz_server_ids quiz_weight reward_code_renew_enabled
        reward_code_renew_weight reward_code_signup_enabled
        reward_code_signup_weight reward_extend_days reward_extend_enabled
        reward_extend_weight reward_points_enabled reward_points_max
        reward_points_min reward_points_weight reward_traffic_enabled
        reward_traffic_ratio reward_traffic_weight riddle_duration_seconds
        riddle_enabled riddle_max_attempts riddle_weight sudoku_difficulty
        sudoku_duration_seconds sudoku_enabled sudoku_max_winners
        sudoku_min_solve_seconds sudoku_weight trigger_probability
    """,
    "giveaway": """
        members_can_send_red_packets red_packet_daily_points
        red_packet_expire_hours red_packet_min_shares topic_id
    """,
    "human_check": """
        turnstile_secret_key turnstile_site_key
    """,
    "join_notice": """
        answer enabled min_seconds question text url wrong_answers
    """,
    "join_welcome": """
        enabled mute_minutes text
    """,
    "leaderboard": """
        enable enable_watch_time
    """,
    "moderation": """
        blocked_keywords blocked_messages command_blacklist
        command_filter_mode command_whitelist unscored_messages
    """,
    "ops": """
        db_backup_retention_days schedule_backup_db schedule_ban_expired
        schedule_cleanup_cache schedule_cleanup_inactive
        schedule_delete_banned schedule_nsfw_retry_minutes
        schedule_request_expire_hours schedule_settle_scores
        schedule_watch_time_leaderboard_time
        schedule_watch_time_leaderboard_weekday
    """,
    "points": """
        checkin_consecutive_bonus checkin_lucky_interval checkin_max
        checkin_min discount_apply_generate_code discount_apply_register
        discount_apply_rename discount_apply_renew discount_apply_request
        discount_apply_traffic_pack discount_enabled discount_end_at
        discount_pin_announcement discount_pin_chat_id
        discount_pin_message_id discount_pin_notify discount_rate
        discount_start_at enable_chat enable_checkin enable_generate_code
        enable_register enable_rename enable_renew enable_request
        enable_spam enable_traffic_pack enable_warn message_daily_cap
        message_interval_seconds message_mode message_pool
        message_pool_per_speaker renew_fixed renew_max renew_min renew_mode
        spam_threshold
    """,
    "policy": """
        account_delete_grace_days account_renew_advance_days
        newcomer_wait_days request_expire_days verification_max_failures
        verification_timeout_minutes welcome_message_keep_minutes
    """,
    "riddle": """
        custom disabled use_builtin
    """,
    "subtitle": """
        daily_mb daily_uploads formats
    """,
    "system": """
        ai_api_key ai_base_url ai_concurrency ai_model ai_rpd ai_rpm
        ai_temperature ai_tpm enable_alt_detection enable_chat_drop_games
        enable_cleanup_inactive_users enable_llm_translate
        enable_mkv_process enable_points enable_verification
        mkv_exclude_keywords pending_nsfw_revokes secret_purge_pending
        tmdb_api_key trash_guides_unsupported tvdb_api_key unverified_members
    """,
    "traffic": """
        enable flush_interval_seconds udp_host udp_port
    """,
    "watch_time": """
        daily_cap_seconds disconnect_grace_seconds enable
        heartbeat_interval_seconds
    """,
}


def test_published_setting_keys_never_change():
    defined = {
        setting.key
        for group in vars(schema).values()
        if isinstance(group, dict)
        for setting in group.values()
        if isinstance(setting, schema.Setting)
    }
    defined |= {schema.schedule_key(name) for name in schema.SCHEDULES}
    defined |= {
        value
        for name, value in vars(ConfigRepository).items()
        if name.startswith("KEY_") and isinstance(value, str)
    }
    published = {
        f"{prefix}:{name}"
        for prefix, names in PUBLISHED_KEYS.items()
        for name in names.split()
    }
    assert published <= defined, "这些设置的键名不见了"
    assert defined <= published, "新增了设置，请把键名登记到 PUBLISHED_KEYS"
