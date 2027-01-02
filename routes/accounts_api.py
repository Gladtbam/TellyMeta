"""成员对自己媒体账号的操作，以及上传字幕。"""

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.database import get_db
from core.task_utils import create_background_task
from core.telegram_manager import TelethonClientWarper
from models.schemas import (
    AutoRenewToggleDto,
    MediaNameUpdateDto,
    RedeemCodeDto,
    SignupDto,
    ToggleResponse,
    TrafficPackRedeemDto,
    TrafficPackRedeemResponse,
)
from repositories.binding_repo import BindingRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from routes.auth import (
    require_group_member,
    require_owned_media_account,
)
from routes.dependencies import (
    get_radarr_clients,
    get_sonarr_clients,
    get_telethon_client,
)
from routes.idempotency import IdempotencyKey, run_idempotent, run_sensitive_action
from services.account_service import AccountService
from services.external_accounts import is_account_unavailable
from services.subtitle_quota import UploadAllowance
from services.subtitle_upload import run_subtitle_upload_flow

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])


@router.post("/redeem_code", response_model=ToggleResponse)
async def redeem_code(
    request: Request,
    payload: RedeemCodeDto,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> dict[str, Any]:
    """使用兑换码（注册码/续期码）；注册码没有附带用户名时不会被使用，``needs_media_name`` 为真"""
    code = payload.code.strip()
    account_service = AccountService(request.app, session)
    return await run_sensitive_action(
        request,
        user_id=user_id,
        action="redeem_code",
        target=code,
        key=key,
        client=client,
        # 结果已在此私聊发送或当场显示，不再另发回执
        operation=lambda: account_service.redeem_code(
            user_id, code, media_name=payload.media_name, emit_receipt=False
        ),
        label="兑换成功",
        private_label="详细信息",
        session=session,
    )


@router.post("/signup/{server_id}", response_model=ToggleResponse)
async def signup_account(
    request: Request,
    server_id: int,
    payload: SignupDto,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> dict[str, Any]:
    """注册账户"""
    if await ServerRepository(session).get_by_id(server_id) is None:
        return {"success": False, "message": "服务器不存在"}

    account_service = AccountService(request.app, session)
    return await run_sensitive_action(
        request,
        user_id=user_id,
        action="signup",
        target=str(server_id),
        key=key,
        client=client,
        operation=lambda: account_service.register(
            user_id,
            payload.media_name,
            server_id,
            emit_receipt=False,
            verification_input=payload.verification_input,
            human_check_token=payload.human_check_token,
        ),
        label="注册成功",
        private_label="详细信息",
        session=session,
        server_id=server_id,
    )


@router.post("/accounts/{server_id}/toggle_nsfw", response_model=ToggleResponse)
async def toggle_account_nsfw(
    request: Request,
    server_id: int,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool | str]:
    """切换账户 NSFW 状态"""
    service = AccountService(request.app, session)
    result = await service.toggle_nsfw_policy(user_id, server_id)
    return {"success": result.success, "message": result.message}


@router.post("/accounts/{server_id}/rename", response_model=ToggleResponse)
async def rename_account(
    request: Request,
    server_id: int,
    body: MediaNameUpdateDto,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """修改媒体账号的登录用户名"""

    async def _run() -> dict[str, Any]:
        result = await AccountService(request.app, session).rename_account(
            user_id, server_id, body.media_name
        )
        return {"success": result.success, "message": result.message}

    return await run_idempotent(
        request,
        user_id=user_id,
        action="rename",
        target=str(server_id),
        key=key,
        executor=_run,
    )


@router.post("/accounts/{server_id}/reset_password", response_model=ToggleResponse)
async def reset_account_password(
    request: Request,
    server_id: int,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> dict[str, Any]:
    """重置账户密码"""
    service = AccountService(request.app, session)
    return await run_sensitive_action(
        request,
        user_id=user_id,
        action="reset_password",
        target=str(server_id),
        key=key,
        client=client,
        # 新密码已在此私聊发送或当场显示，不再另发回执
        operation=lambda: service.forget_password(
            user_id, server_id, emit_receipt=False
        ),
        label="密码重置成功",
        private_label="新密码",
        session=session,
        server_id=server_id,
    )


@router.post("/accounts/{server_id}/renew", response_model=ToggleResponse)
async def renew_account(
    request: Request,
    server_id: int,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """续期账户"""

    async def _run() -> dict[str, Any]:
        result = await AccountService(request.app, session).renew(
            user_id, server_id, use_score=True
        )
        return {"success": result.success, "message": result.message}

    return await run_idempotent(
        request,
        user_id=user_id,
        action="renew",
        target=str(server_id),
        key=key,
        executor=_run,
    )


@router.post(
    "/accounts/{server_id}/redeem_traffic_pack",
    response_model=TrafficPackRedeemResponse,
)
async def redeem_account_traffic_pack(
    request: Request,
    server_id: int,
    payload: TrafficPackRedeemDto | None = Body(default=None),
    key: IdempotencyKey = None,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """使用全局积分兑换指定媒体账号的持久化流量包，并在满足组合状态条件时自动解除超流停用

    Args:
        request: FastAPI 请求对象。
        server_id: 目标媒体服务器 ID。
        payload: 兑换份数负载（缺省兑换 1 包）。
        key: 客户端为本次兑换生成的标识，防止重试时重复扣分。
        user_id: 已校验归属权的当前 Telegram 用户 ID。
        session: 异步数据库会话。

    Returns:
        符合 ``TrafficPackRedeemResponse`` 契约的兑换结果字典。
    """
    quantity = payload.quantity if payload is not None else 1

    async def _run() -> dict[str, Any]:
        service = AccountService(request.app, session)
        result = await service.redeem_traffic_pack(
            user_id, server_id, quantity=quantity
        )
        extra = result.extra_data if isinstance(result.extra_data, dict) else {}
        return {
            "success": bool(result.success),
            "message": result.message,
            "added_bytes": int(extra.get("added_bytes", 0)),
            "cost_score": int(extra.get("cost_score", 0)),
            "remaining_score": extra.get("remaining_score"),
            "traffic_pack_bytes": int(extra.get("traffic_pack_bytes", 0)),
            "is_traffic_suspended": bool(extra.get("is_traffic_suspended", False)),
            "unsuspended": bool(extra.get("unsuspended", False)),
        }

    return await run_idempotent(
        request,
        user_id=user_id,
        action="redeem_traffic_pack",
        target=str(server_id),
        key=key,
        executor=_run,
    )


@router.post("/accounts/{server_id}/toggle_auto_renew", response_model=ToggleResponse)
async def toggle_account_auto_renew(
    request: Request,
    server_id: int,
    payload: AutoRenewToggleDto | None = Body(default=None),
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """切换或设置指定媒体账号的自动续期开关

    Args:
        request: FastAPI 请求对象
        server_id: 目标媒体服务器 ID
        payload: 可选状态负载；为空时按当前状态取反
        user_id: 已校验归属权的当前 Telegram 用户 ID
        session: 异步数据库会话

    Returns:
        包含操作结果、最新 ``new_state`` 与提示消息的字典
    """
    service = AccountService(request.app, session)
    result = await service.toggle_auto_renew(
        user_id,
        server_id,
        enabled=payload.enabled if payload is not None else None,
    )
    if not result.success:
        return {"success": False, "message": result.message}
    new_state = (
        bool(result.extra_data.get("auto_renew"))
        if isinstance(result.extra_data, dict)
        else None
    )
    return {
        "success": True,
        "key": "auto_renew",
        "new_state": new_state,
        "message": result.message,
    }


@router.post("/accounts/{server_id}/generate_code", response_model=ToggleResponse)
async def generate_account_code(
    request: Request,
    server_id: int,
    code_type: str,
    key: IdempotencyKey = None,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> dict[str, Any]:
    """生成激活码（注册码/续期码）"""
    if code_type not in ("signup", "renew"):
        return {"success": False, "message": "无效的码类型"}

    service = AccountService(request.app, session)
    return await run_sensitive_action(
        request,
        user_id=user_id,
        action="generate_code",
        target=f"{server_id}:{code_type}",
        key=key,
        client=client,
        operation=lambda: service.generate_code(user_id, code_type, server_id),
        label="激活码生成成功",
        private_label="激活码",
        session=session,
        server_id=server_id,
    )


@router.delete("/accounts/{server_id}", response_model=ToggleResponse)
async def delete_account(
    request: Request,
    server_id: int,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool | str]:
    """删除账户绑定"""
    service = AccountService(request.app, session)
    result = await service.delete_account(user_id, server_id)
    return {"success": result.success, "message": result.message}


@router.post("/tools/{server_id}/upload_subtitle", response_model=ToggleResponse)
async def trigger_upload_subtitle(
    request: Request,
    server_id: int,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
    radarr_clients: dict[int, RadarrClient] = Depends(get_radarr_clients),
    sonarr_clients: dict[int, SonarrClient] = Depends(get_sonarr_clients),
) -> dict[str, bool | str]:
    """触发上传字幕流程"""
    server_repo = ServerRepository(session)
    server = await server_repo.get_by_id(server_id)

    if not server:
        return {"success": False, "message": "服务器不存在"}

    if not server.allow_subtitle_upload:
        return {"success": False, "message": "该服务器未开放字幕上传功能"}

    account = await MediaRepository(session).get_by_id(user_id, server_id)
    if account is None or is_account_unavailable(account):
        return {
            "success": False,
            "message": "您的媒体账号已停用或过期，恢复后才能上传字幕",
        }

    allowance = UploadAllowance.for_user(request.app, user_id)
    if reason := allowance.refusal():
        return {"success": False, "message": reason}

    if not radarr_clients and not sonarr_clients:
        return {"success": False, "message": "媒体服务器未配置"}

    bindings = await BindingRepository(session).get_by_media_id(server_id)
    has_bound_client = any(
        b.arr_id in radarr_clients or b.arr_id in sonarr_clients for b in bindings
    )
    if not bindings or not has_bound_client:
        return {
            "success": False,
            "message": "该媒体服务器未绑定可用的 Sonarr/Radarr 实例，无法上传字幕",
        }

    create_background_task(
        run_subtitle_upload_flow(request.app, user_id, server_id, allowance)
    )
    return {"success": True, "message": "请返回 Telegram 聊天窗口，查看上传指引。"}
