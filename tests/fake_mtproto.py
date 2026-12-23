"""本机 MTProto 服务器：只实现真实 Telethon 客户端登录、收取消息所需的部分。"""

import asyncio
import gzip
import os
import struct
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from zlib import crc32

from telethon.crypto import AES, AuthKey
from telethon.extensions import BinaryReader
from telethon.network.mtprotostate import MTProtoState
from telethon.sessions import SQLiteSession
from telethon.tl import functions, types
from telethon.tl.core import GzipPacked
from telethon.tl.tlobject import TLObject

_VECTOR = 0x1CB5C415
_MESSAGE_CONTAINER = 0x73F1F8DC
_RPC_RESULT = 0xF35C6D01
_RPC_ERROR = 0x2144CA19
_PONG = 0x347773C5

_BOT = types.User(
    id=123,
    is_self=True,
    bot=True,
    bot_info_version=1,
    access_hash=1,
    first_name="bot",
    username="test_bot",
)


def _build_config() -> types.Config:
    """返回字段齐全的服务器配置；除日期外客户端都不关心具体取值。"""
    values: dict[str, Any] = dict.fromkeys(
        [
            "chat_size_max",
            "megagroup_size_max",
            "forwarded_count_max",
            "online_update_period_ms",
            "offline_blur_timeout_ms",
            "offline_idle_timeout_ms",
            "online_cloud_timeout_ms",
            "notify_cloud_delay_ms",
            "notify_default_delay_ms",
            "push_chat_period_ms",
            "push_chat_limit",
            "edit_time_limit",
            "revoke_time_limit",
            "revoke_pm_time_limit",
            "rating_e_decay",
            "stickers_recent_limit",
            "channels_read_media_period",
            "call_receive_timeout_ms",
            "call_ring_timeout_ms",
            "call_connect_timeout_ms",
            "call_packet_timeout_ms",
            "caption_length_max",
            "message_length_max",
            "webfile_dc_id",
        ],
        1,
    )
    now = datetime.now(UTC)
    return types.Config(
        date=now,
        expires=now + timedelta(days=1),
        test_mode=False,
        this_dc=2,
        dc_options=[],
        dc_txt_domain_name="",
        me_url_prefix="",
        **values,
    )


@dataclass
class _Connection:
    session_id: int = 0
    sent_packets: int = 0


class FakeMTProtoServer:
    """可随时断网、恢复、注销会话或停止响应的 Telegram 服务器。"""

    def __init__(self) -> None:
        self.port = 0
        self.requests: list[str] = []
        self.logins = 0
        # 会话是否已被注销、Bot Token 是否已失效、是否只接受连接而不响应
        self.session_revoked = False
        self.token_revoked = False
        self.silent = False
        # 收到后不作答的请求类型
        self.unanswered: set[str] = set()
        self._key = os.urandom(256)
        self._server: asyncio.Server | None = None
        self._connections: dict[asyncio.StreamWriter, _Connection] = {}
        self._pts = 1
        self._last_message_id = 0

    def create_session(self, path: Path) -> None:
        """写入已完成密钥交换、指向本服务器的会话文件。"""
        session = SQLiteSession(str(path))
        session.set_dc(2, "127.0.0.1", self.port)
        session.auth_key = AuthKey(self._key)
        session.save()
        session.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", self.port or None
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """模拟断网：拒绝新连接并断开已有连接。"""
        if self._server is not None:
            self._server.close()
            self._server = None
        self.drop_connections()

    def drop_connections(self) -> None:
        for writer in list(self._connections):
            writer.transport.abort()

    def deliver(self, text: str) -> None:
        """向在线的 Bot 发送一条私聊消息。"""
        self._pts += 1
        update = types.UpdateShortMessage(
            id=self._pts,
            user_id=_BOT.id,
            message=text,
            pts=self._pts,
            pts_count=1,
            date=datetime.now(UTC),
        )
        for writer in list(self._connections):
            self._send(writer, bytes(update))

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connection = self._connections[writer] = _Connection()
        try:
            while True:
                length, _ = struct.unpack("<ii", await reader.readexactly(8))
                packet = (await reader.readexactly(length - 8))[:-4]
                key, iv = MTProtoState._calc_key(self._key, packet[8:24], True)
                payload = AES.decrypt_ige(packet[24:], key, iv)
                connection.session_id = struct.unpack("<q", payload[8:16])[0]
                self._handle(writer, payload[16:])
        except asyncio.IncompleteReadError, OSError:
            pass
        finally:
            self._connections.pop(writer, None)
            writer.close()

    def _handle(self, writer: asyncio.StreamWriter, message: bytes) -> None:
        message_id, _, length = struct.unpack("<qii", message[:16])
        body = message[16 : 16 + length]
        constructor = struct.unpack("<I", body[:4])[0]
        if constructor == _MESSAGE_CONTAINER:
            rest = body[8:]
            for _ in range(struct.unpack("<i", body[4:8])[0]):
                size = 16 + struct.unpack("<i", rest[12:16])[0]
                self._handle(writer, rest[:size])
                rest = rest[size:]
            return
        if constructor == GzipPacked.CONSTRUCTOR_ID:
            body = gzip.decompress(BinaryReader(body[4:]).tgread_bytes())

        request: Any = BinaryReader(body).tgread_object()
        while hasattr(request, "query"):
            request = request.query
        if isinstance(request, types.MsgsAck) or self.silent:
            return
        if isinstance(request, functions.PingRequest):
            self._send(writer, struct.pack("<Iqq", _PONG, message_id, request.ping_id))
            return
        name = type(request).__name__
        self.requests.append(name)
        if name in self.unanswered:
            return
        self._send(
            writer, struct.pack("<Iq", _RPC_RESULT, message_id) + self._answer(request)
        )

    def _answer(self, request: TLObject) -> bytes:
        now = datetime.now(UTC)
        if isinstance(request, functions.help.GetConfigRequest):
            return bytes(_build_config())
        if isinstance(request, functions.auth.ImportBotAuthorizationRequest):
            self.logins += 1
            if self.token_revoked:
                return self._error(400, "ACCESS_TOKEN_EXPIRED")
            self.session_revoked = False
            return bytes(types.auth.Authorization(user=_BOT))
        if self.session_revoked:
            return self._error(401, "AUTH_KEY_UNREGISTERED")
        if isinstance(request, functions.users.GetUsersRequest):
            return struct.pack("<Ii", _VECTOR, 1) + bytes(_BOT)
        if isinstance(request, functions.updates.GetStateRequest):
            return bytes(
                types.updates.State(
                    pts=self._pts, qts=0, date=now, seq=0, unread_count=0
                )
            )
        if isinstance(request, functions.updates.GetDifferenceRequest):
            return bytes(types.updates.DifferenceEmpty(date=now, seq=0))
        return self._error(400, "NOT_IMPLEMENTED")

    @staticmethod
    def _error(code: int, message: str) -> bytes:
        return struct.pack("<Ii", _RPC_ERROR, code) + TLObject.serialize_bytes(message)

    def _send(self, writer: asyncio.StreamWriter, body: bytes) -> None:
        connection = self._connections[writer]
        # 服务器消息 ID 以时间为高位且除以 4 余 1
        self._last_message_id = max(
            self._last_message_id + 4, int(time.time() * 2**32) // 4 * 4 + 1
        )
        data = struct.pack(
            "<qqqii", 0, connection.session_id, self._last_message_id, 1, len(body)
        )
        data += body
        data += os.urandom(-(len(data) + 12) % 16 + 12)
        message_key = sha256(self._key[96:128] + data).digest()[8:24]
        key, iv = MTProtoState._calc_key(self._key, message_key, False)
        payload = (
            struct.pack("<Q", AuthKey(self._key).key_id)
            + message_key
            + AES.encrypt_ige(data, key, iv)
        )
        packet = struct.pack("<ii", len(payload) + 12, connection.sent_packets)
        packet += payload
        connection.sent_packets += 1
        writer.write(packet + struct.pack("<I", crc32(packet)))
