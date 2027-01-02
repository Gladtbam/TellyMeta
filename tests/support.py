"""测试公用的替身对象：模拟 Telegram、媒体服务器与调度器，不访问真实网络。

镜像检查也会导入本模块，因此不能依赖 pytest 等开发依赖。
"""

import asyncio
import hashlib
import hmac
import json
import re
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine
from telethon.errors import UserIsBlockedError
from telethon.tl.types import User

import core.task_utils as task_utils
from clients.emby_client import EmbyClient
from clients.jellyfin_client import JellyfinClient
from core.app_context import set_current_app
from core.config import get_settings
from core.database import Base, async_session
from core.telegram_manager import ChatAdmin
from core.time_utils import utc_now
from models.orm import MediaUser, ServerInstance, TelegramUser
from repositories.config_repo import ConfigRepository
from services.account_service import AccountService
from services.score_service import MessageTrackingState
from services.security_lock_service import SecurityLockService

GIB = 1024**3
MEDIA_KINDS = ("emby", "jellyfin")

NORMAL_LIBRARY = "00000000000000000000000000000001"
NSFW_LIBRARY = "00000000000000000000000000000003"
_LIBRARIES = {"normal": NORMAL_LIBRARY, "nsfw": NSFW_LIBRARY}


def _json(body: Any, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=body)


class FakeTelegram:
    """记录全部调用的 Telegram 客户端。"""

    def __init__(self, app: FastAPI | None = None) -> None:
        self.app = app
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.client = MagicMock()
        self.client.send_message = AsyncMock(return_value=SimpleNamespace(id=1))
        self.connected = True
        self.receiving = False
        self.creator_id = 42
        self.group_admins: list[int] = []
        self.members: set[int] = set()  # 可按昵称或用户名搜索到的群成员
        self.unreachable: set[int] = set()  # 向这些会话发送消息会失败

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_connected(self) -> bool:
        return self.connected

    def start_receiving(self) -> None:
        self.receiving = True

    def stop_receiving(self) -> None:
        self.receiving = False

    async def keep_connected(self) -> None:
        await asyncio.Event().wait()

    async def get_user_name(self, user_id: int, **_: Any) -> str:
        return f"user{user_id}"

    async def get_participant(self, _user_id: int) -> SimpleNamespace:
        return SimpleNamespace(participant=1)

    async def find_users(self, text: str, *, by_username: bool = False) -> set[int]:
        prefix = "name" if by_username else "user"
        return {uid for uid in self.members if text in f"{prefix}{uid}"}

    async def get_chat_admins(self) -> list[ChatAdmin]:
        return [
            ChatAdmin(
                User(user_id, first_name=f"user{user_id}", username=f"name{user_id}"),
                is_creator=user_id == self.creator_id,
            )
            for user_id in (self.creator_id, *self.group_admins)
        ]

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def record(*args: Any, **kwargs: Any) -> Any:
            if name.startswith("send") and kwargs.get("chat_id") in self.unreachable:
                raise UserIsBlockedError(None)
            self.calls.append((name, args, kwargs))
            return (
                SimpleNamespace(id=len(self.calls)) if name.startswith("send") else None
            )

        return record

    def take_recipients(self) -> list[int]:
        """返回自上次调用以来收到消息的会话 ID。"""
        sent: list[Any] = [
            kwargs.get("chat_id", args[0] if args else None)
            for name, args, kwargs in self.calls
            if name == "send_message"
        ]
        sent += [
            call.args[0] if call.args else call.kwargs.get("entity")
            for call in self.client.send_message.await_args_list
        ]
        self.calls.clear()
        self.client.reset_mock()
        return sorted(sent)


class FakeScheduler:
    """只记录任务的调度器。"""

    def __init__(self) -> None:
        self.jobs: dict[str, Any] = {}
        self.running = True

    def add_job(
        self, _func: Any, trigger: Any = None, **kwargs: Any
    ) -> SimpleNamespace:
        self.jobs[kwargs["id"]] = kwargs.get("run_date") or trigger
        return SimpleNamespace(id=kwargs["id"])

    def get_job(self, job_id: str, jobstore: str | None = None) -> Any:
        return self.jobs.get(job_id)

    def remove_job(self, job_id: str) -> None:
        self.jobs.pop(job_id)

    def get_jobs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(id=job_id) for job_id in self.jobs]


class FakeMediaServer:
    """有状态的 Emby/Jellyfin：不允许停用管理员，停用或改密会吊销登录凭据。"""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.users: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, str]] = []
        self.down = False
        self.fail_policy = False
        self.failing_users: set[str] = set()
        self.lost_replies: set[str] = set()  # 这些路径会被执行，但客户端收不到响应
        self.sessions: list[dict[str, Any]] = []
        self.probes = 0
        self.delay = 0.0
        self.in_flight = 0
        self.peak_requests = 0

    @staticmethod
    def _key(media_id: str) -> str:
        return media_id.replace("-", "")

    def add_user(
        self, name: str, *, admin: bool = False, disabled: bool = False
    ) -> str:
        media_id = str(uuid.uuid4()) if self.kind == "jellyfin" else uuid.uuid4().hex
        self.users[self._key(media_id)] = {
            "Id": media_id,
            "Name": name,
            "HasPassword": True,
            "HasConfiguredPassword": True,
            "password": "original",
            "token": "session-token",
            # 含一项数据模型中没有的字段，用来发现丢失的设置
            "Configuration": {"SubtitleMode": "Always", "FutureOption": "kept"},
            "Policy": {
                "IsAdministrator": admin,
                "IsDisabled": disabled,
                "IsHidden": False,
                "EnableAllFolders": True,
                "EnabledFolders": [],
                "AuthenticationProviderId": "auth",
                "PasswordResetProviderId": "reset",
                "SyncPlayAccess": "None",
            },
        }
        return media_id

    def add_session(self, media_id: str, device: str, **fields: Any) -> str:
        """登记一台在线设备，返回会话 ID。"""
        session_id = f"session-{device}"
        internal = {"InternalDeviceId": len(self.sessions) + 1}
        self.sessions.append(
            {
                "Id": session_id,
                "UserId": self.user(media_id)["Id"],
                "DeviceId": device,
                "DeviceName": f"name-{device}",
                "Client": "Web",
                "RemoteEndPoint": "192.0.2.1",
                "LastActivityDate": "2026-12-01T00:00:00.0000000Z",
                **(internal if self.kind == "emby" else {}),
                **fields,
            }
        )
        return session_id

    def user(self, media_id: str) -> dict[str, Any]:
        return self.users[self._key(media_id)]

    def has_user(self, media_id: str) -> bool:
        return self._key(media_id) in self.users

    def is_disabled(self, media_id: str) -> bool:
        return self.user(media_id)["Policy"]["IsDisabled"]

    def fail_logins(self, media_id: str, times: int = 10) -> None:
        """连续输错密码：Jellyfin 默认 3 次后停用账号，Emby 满 10 次后只记录锁定时间。"""
        policy = self.user(media_id)["Policy"]
        for _ in range(times):
            if policy["IsDisabled"]:
                return
            count = policy.get("InvalidLoginAttemptCount", 0) + 1
            policy["InvalidLoginAttemptCount"] = count
            if self.kind == "jellyfin":
                limit = policy.setdefault("LoginAttemptsBeforeLockout", 3)
                policy["IsDisabled"] = 0 < limit <= count
            elif count >= 10:
                policy["LockedOutDate"] = 1_700_000_000

    def is_locked_out(self, media_id: str) -> bool:
        """账号当前是否不能登录，不考虑密码是否正确。"""
        policy = self.user(media_id)["Policy"]
        return policy["IsDisabled"] or bool(policy.get("LockedOutDate"))

    def can_login(self, media_id: str) -> bool:
        """使用原密码是否仍能登录。"""
        user = self.user(media_id)
        return not user["Policy"]["IsDisabled"] and user["password"] == "original"

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.in_flight += 1
        self.peak_requests = max(self.peak_requests, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            response = self._route(request)
            if request.url.path in self.lost_replies:
                raise httpx2.ReadTimeout("no reply", request=request)
            return response
        finally:
            self.in_flight -= 1

    def _dto(self, user: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in user.items() if k not in ("password", "token")}

    def _route(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            raise httpx2.ConnectError("server is down", request=request)
        method, path = request.method, request.url.path
        if method != "GET":
            self.writes.append((method, path))
        if (response := self._route_collection(request)) is not None:
            return response

        match = re.match(r"/Users/([^/]+)", path)
        media_id = match[1] if match else ""
        if path in ("/Users", "/Users/Password"):
            media_id = request.url.params["userId"]
        key = self._key(media_id)
        if key not in self.users:
            return httpx2.Response(404)
        if key in self.failing_users:
            return httpx2.Response(500)
        return self._route_user(key, request)

    def _route_devices(self, request: httpx2.Request) -> httpx2.Response:
        """Emby 按服务器分配的编号移除设备，Jellyfin 按客户端上报的设备 ID 移除。"""

        def device_key(session: dict[str, Any]) -> str:
            if self.kind == "emby":
                return f"device-{session['InternalDeviceId']}"
            return session["DeviceId"]

        if request.method == "GET":
            items = [
                {
                    "Id": device_key(session),
                    "InternalId": session.get("InternalDeviceId"),
                    "ReportedDeviceId": session["DeviceId"],
                    "IpAddress": session["RemoteEndPoint"],
                }
                for session in self.sessions
            ]
            return _json({"Items": items, "TotalRecordCount": len(items)})
        key = request.url.params["Id" if self.kind == "emby" else "id"]
        remaining = [item for item in self.sessions if device_key(item) != key]
        if len(remaining) == len(self.sessions):
            return httpx2.Response(404)
        self.sessions = remaining
        return httpx2.Response(204)

    def _route_collection(self, request: httpx2.Request) -> httpx2.Response | None:
        method, path = request.method, request.url.path
        is_jellyfin = self.kind == "jellyfin"
        if path == "/System/Info/Public":
            self.probes += 1
            return _json({"ServerName": self.kind})
        if path == "/Sessions":
            return _json(self.sessions)
        if path.endswith("/Playing/Stop"):
            return httpx2.Response(204)
        if path == "/Devices":
            return self._route_devices(request)
        if method == "POST" and path == "/Users/New":
            name = json.loads(request.content)["Name"]
            if self._is_name_taken(name):
                return httpx2.Response(400, text="A user with the name already exists.")
            created = self.add_user(name)
            return _json(self._dto(self.user(created)))
        users = [self._dto(user) for user in self.users.values()]
        if method == "GET" and path == "/Users" and is_jellyfin:
            return _json(users)
        if method == "GET" and path == "/Users/Query" and not is_jellyfin:
            return _json({"Items": users, "TotalRecordCount": len(users)})
        if "VirtualFolders" in path:
            folders = [
                {
                    "Name": name,
                    "ItemId": guid,
                    "Id": guid,
                    "Guid": guid,
                    "Locations": [],
                }
                for name, guid in _LIBRARIES.items()
            ]
            return _json(folders if is_jellyfin else {"Items": folders})
        if "SelectableMediaFolders" in path:
            return _json(
                [
                    {"Name": name, "Id": guid, "Guid": guid, "SubFolders": []}
                    for name, guid in _LIBRARIES.items()
                ]
            )
        return None

    def _is_name_taken(self, name: str, *, by_other_than: str = "") -> bool:
        return any(
            str(user["Name"]).casefold() == name.casefold()
            for key, user in self.users.items()
            if key != by_other_than
        )

    def _update_user(self, key: str, body: dict[str, Any]) -> httpx2.Response:
        """与真实服务器一样先改名，再用提交的内容覆盖用户设置。"""
        if self._is_name_taken(body["Name"], by_other_than=key):
            return httpx2.Response(400, text="A user with the name already exists.")
        self.users[key]["Name"] = body["Name"]
        if not body.get("Configuration"):
            return httpx2.Response(500)
        self.users[key]["Configuration"] = body["Configuration"]
        return httpx2.Response(204)

    def _route_user(self, key: str, request: httpx2.Request) -> httpx2.Response:
        user, method, path = self.users[key], request.method, request.url.path
        if method == "GET":
            return _json(self._dto(user))
        if method == "DELETE":
            del self.users[key]
            return httpx2.Response(204)
        body = json.loads(request.content or b"null")
        # Emby 与 Jellyfin 修改用户资料的接口地址不同
        if path == ("/Users" if self.kind == "jellyfin" else f"/Users/{user['Id']}"):
            return self._update_user(key, body)
        if path.endswith("Password"):
            user.update(password=body["NewPw"], token=None)
            return httpx2.Response(204)
        if not path.endswith("Policy"):
            return httpx2.Response(404)
        if self.fail_policy:
            return httpx2.Response(500)
        if body.get("IsDisabled") and user["Policy"]["IsAdministrator"]:
            return httpx2.Response(403, text="Administrators cannot be disabled.")
        if body.get("IsDisabled"):
            user["token"] = None
        user["Policy"] = {**user["Policy"], **body}
        return httpx2.Response(204)


@dataclass(slots=True)
class SentNotification:
    """一次被记录的通知。"""

    payload: Any
    user_id: int | None

    @property
    def name(self) -> str:
        return type(self.payload).__name__


@dataclass
class AppEnv:
    """单个用例使用的应用环境。"""

    app: FastAPI
    telegram: FakeTelegram
    scheduler: FakeScheduler
    notifications: list[SentNotification] = field(default_factory=list)

    async def add_user(self, *user_ids: int, score: int = 0, **fields: Any) -> None:
        async with async_session() as session:
            session.add_all(
                TelegramUser(id=user_id, score=score, **fields) for user_id in user_ids
            )
            await session.commit()

    async def add_server(self, **fields: Any) -> int:
        name = fields.setdefault("name", "server")
        fields = {
            "server_type": "emby",
            "url": "http://media.test",
            "api_key": "key",
            "webhook_token": f"{name}-token",
            **fields,
        }
        async with async_session() as session:
            server = ServerInstance(**fields)
            session.add(server)
            await session.commit()
            return server.id

    async def add_media_server(
        self, kind: str, **fields: Any
    ) -> tuple[int, FakeMediaServer]:
        """创建服务器并接入模拟的 Emby/Jellyfin。"""
        clients = self.app.state.media_clients
        fields.setdefault("name", f"{kind}{len(clients)}")
        server_id = await self.add_server(server_type=kind, **fields)
        fake = FakeMediaServer(kind)
        client_type = EmbyClient if kind == "emby" else JellyfinClient
        client = client_type(
            httpx2.AsyncClient(
                base_url="http://media.test",
                transport=httpx2.MockTransport(fake.handle),
            ),
            "key",
        )
        clients[server_id] = client
        return server_id, fake

    async def add_account(
        self, user_id: int, server_id: int, media_id: str, **fields: Any
    ) -> None:
        now = utc_now()
        fields = {
            "expires_at": now + timedelta(days=1),
            "anchor_day": 5,
            "cycle_started_at": now - timedelta(days=9),
            "next_reset_at": now + timedelta(days=9),
            **fields,
        }
        async with async_session() as session:
            if await session.get(TelegramUser, user_id) is None:
                session.add(TelegramUser(id=user_id, score=10**6))
                await session.flush()
            session.add(
                MediaUser(
                    id=user_id,
                    server_id=server_id,
                    media_id=media_id,
                    media_name=f"u{user_id}",
                    **fields,
                )
            )
            await session.commit()

    async def find_account(self, user_id: int, server_id: int) -> MediaUser | None:
        async with async_session() as session:
            return await session.get(MediaUser, (user_id, server_id))

    async def get_account(self, user_id: int, server_id: int) -> MediaUser:
        account = await self.find_account(user_id, server_id)
        assert account is not None
        return account

    async def update_account(self, user_id: int, server_id: int, **fields: Any) -> None:
        async with async_session() as session:
            account = await session.get(MediaUser, (user_id, server_id))
            for name, value in fields.items():
                setattr(account, name, value)
            await session.commit()

    async def account_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """在独立会话中调用 ``AccountService`` 的方法。"""
        async with async_session() as session:
            return await getattr(AccountService(self.app, session), method)(
                *args, **kwargs
            )

    async def lock_all(self) -> Any:
        """执行一键停用并等待后台处理完成。"""
        async with async_session() as session:
            result = await SecurityLockService(self.app, session).lock_all(
                operator_name="tester"
            )
        await self.settle()
        return result

    async def settle(self) -> None:
        """等待全部后台任务结束。"""
        while task_utils._background_tasks:
            await asyncio.gather(*task_utils._background_tasks)
            # 刚结束的任务稍后才会移出集合；全部已结束时 gather 立即返回，不让出执行权会一直空转
            await asyncio.sleep(0)

    def notified(self, name: str) -> list[SentNotification]:
        return [item for item in self.notifications if item.name == name]


async def wait_until(condition: Callable[[], bool]) -> None:
    """等待条件成立；不使用固定时长，慢的机器上也不会误报。"""
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - 状态由其他任务改变，无事件可等
            await asyncio.sleep(0.005)


@asynccontextmanager
async def open_app_env(directory: Path) -> AsyncIterator[AppEnv]:
    """创建使用独立 SQLite 文件的应用环境，退出时释放数据库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{directory / 'test.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def set_pragma(connection: Any, _record: Any) -> None:
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON"):
            connection.execute(f"PRAGMA {pragma}")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async_session.configure(bind=engine)

    app = FastAPI()
    env = AppEnv(app=app, telegram=FakeTelegram(app), scheduler=FakeScheduler())
    app.state.telethon_client = env.telegram
    app.state.scheduler = env.scheduler
    app.state.admin_ids = {1}
    app.state.creator_id = env.telegram.creator_id
    app.state.message_tracker = MessageTrackingState()
    app.state.db_engine = engine
    for name in ("media_clients", "sonarr_clients", "radarr_clients", "qb_clients"):
        setattr(app.state, name, {})
    for name in ("ai_client", "tmdb_client", "tvdb_client", "task_queue"):
        setattr(app.state, name, None)
    ConfigRepository.cache.update(
        {
            "system:enable_points": "true",
            "traffic:enable": "true",
            "watch_time:enable": "true",
            ConfigRepository.KEY_ENABLE_POINTS_TRAFFIC_PACK: "true",
            ConfigRepository.KEY_ENABLE_POINTS_RENEW: "true",
        }
    )
    set_current_app(app)
    try:
        yield env
    finally:
        set_current_app(None)
        runtime = getattr(app.state, "notification_runtime", None)
        if runtime is not None:
            await runtime.stop(drain_timeout=1)
        await engine.dispose()


def sign_init_data(
    user_id: Any,
    *,
    bot_token: str | None = None,
    age: int = 0,
    tamper: dict[str, str] | None = None,
) -> str:
    """生成小程序登录凭据；``tamper`` 在签名之后修改字段，用于伪造。"""
    fields = {
        "auth_date": str(int(time.time()) - age),
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
    }
    token = bot_token or get_settings().telegram_bot_token
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    message = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    fields["hash"] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields | (tamper or {}))


def login(user_id: int) -> dict[str, str]:
    """返回以指定用户身份访问接口所需的请求头。"""
    return {"X-Telegram-Init-Data": sign_init_data(user_id)}
