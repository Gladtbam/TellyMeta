"""管理员运营概览。"""

from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import MEDIA_SERVER_TYPES
from models.schemas import (
    AccountCountsDto,
    ExpiringAccountDto,
    OverviewDto,
    OverviewServerDto,
    PendingRequestDto,
)
from repositories.issue_repo import IssueRepository
from repositories.overview_repo import OverviewRepository
from repositories.request_repo import RequestRepository
from repositories.server_repo import ServerRepository
from services.server_status_service import probe_servers

EXPIRING_DAYS = 7
_LIST_LIMIT = 20


async def build_overview(app: Any, session: AsyncSession) -> OverviewDto:
    """汇总账号、求片、报错与各媒体服务器的当前情况。"""
    now = utc_now()
    repo = OverviewRepository(session)
    counts = await repo.count_accounts(now)
    expiring_count, expiring = await repo.list_expiring(
        now, now + timedelta(days=EXPIRING_DAYS), _LIST_LIMIT
    )
    requests = RequestRepository(session)
    pending = await requests.get_pending(_LIST_LIMIT)
    followers = await requests.count_followers([req.id for req in pending])
    totals = await repo.sum_by_server()
    servers = [
        (server.id, server.name, server.server_type)
        for server in await ServerRepository(session).get_all_enabled()
        if server.server_type in MEDIA_SERVER_TYPES
    ]
    overview = OverviewDto(
        accounts=AccountCountsDto(
            total=sum(counts.values()),
            active=counts.get("active", 0),
            expired=counts.get("expired", 0),
            traffic_suspended=counts.get("traffic_suspended", 0),
            security_locked=counts.get("security_locked", 0),
            admin_suspended=counts.get("admin_suspended", 0),
        ),
        expiring_count=expiring_count,
        expiring=[
            ExpiringAccountDto(
                user_id=account.id,
                media_name=account.media_name,
                server_name=server_name,
                expires_at=account.expires_at,
                auto_renew=account.auto_renew,
            )
            for account, server_name in expiring
        ],
        pending_request_count=await requests.count_pending(),
        pending_requests=[
            PendingRequestDto(
                id=req.id,
                title=req.title or str(req.media_id),
                library_name=req.library_name,
                wanted_count=followers.get(req.id, 0) + 1,
                created_at=req.created_at,
            )
            for req in pending
        ],
        open_issue_count=await IssueRepository(session).count_open(),
        servers=[],
    )
    # 探测媒体服务器期间不占用数据库连接
    await session.rollback()
    online = await probe_servers(app, [server_id for server_id, _, _ in servers])
    overview.servers = [
        OverviewServerDto(
            id=server_id,
            name=name,
            server_type=server_type,
            is_online=online[server_id],
            account_count=totals.get(server_id, (0, 0))[0],
            cycle_traffic_bytes=totals.get(server_id, (0, 0))[1],
        )
        for server_id, name, server_type in servers
    ]
    return overview
