"""主群置顶公告：何时置顶，以及置顶时是否通知所有成员。"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from telethon import errors

from core.time_utils import utc_now
from tests.support import AppEnv, FakeTelegram, login

HOUR = 3600


@dataclass
class Announcement:
    """一种置顶公告：读取当前设置，并像小程序一样提交修改。"""

    api: httpx2.AsyncClient
    telegram: FakeTelegram
    read_url: str
    save_url: str
    save_method: str
    pin_field: str
    notify_field: str
    active: dict[str, Any]
    changed: dict[str, Any]
    ended: dict[str, Any]
    form: dict[str, Any] = field(default_factory=dict)

    async def saved(self) -> dict[str, Any]:
        response = await self.api.get(self.read_url, headers=login(1))
        assert response.status_code == 200
        return response.json()

    async def save(self, **changes: Any) -> None:
        self.form |= changes
        response = await self.api.request(
            self.save_method, self.save_url, json=self.form, headers=login(1)
        )
        assert response.status_code == 200 and response.json()["success"]

    def take_calls(self) -> list[tuple[str, bool | None]]:
        """返回自上次调用以来对群消息的操作，以及置顶时的通知方式。"""
        names = ("send_message", "edit_message", "pin_message", "unpin_message")
        calls = [
            (name, kwargs.get("notify"))
            for name, _, kwargs in self.telegram.calls
            if name in names
        ]
        self.telegram.calls.clear()
        return calls


@pytest.fixture(params=["registration", "discount"])
async def announcement(
    request: pytest.FixtureRequest, live_env: AppEnv, api: httpx2.AsyncClient
) -> AsyncIterator[Announcement]:
    telegram = live_env.app.state.telethon_client
    if request.param == "registration":
        server_id, _ = await live_env.add_media_server("jellyfin")
        url = f"/api/settings/servers/{server_id}"
        yield Announcement(
            api,
            telegram,
            read_url=url,
            save_url=url,
            save_method="PATCH",
            pin_field="registration_pin_announcement",
            notify_field="registration_pin_notify",
            active={"registration_mode": "count", "registration_count_limit": 5},
            changed={"registration_count_limit": 4},
            ended={"registration_mode": "close"},
        )
        return
    now = int(utc_now().timestamp())
    yield Announcement(
        api,
        telegram,
        read_url="/api/settings/system",
        save_url="/api/settings/system/points",
        save_method="POST",
        pin_field="points_discount_pin_announcement",
        notify_field="points_discount_pin_notify",
        active={
            "points_discount_enabled": True,
            "points_discount_rate": 0.8,
            "points_discount_end_at": str(now + HOUR),
        },
        changed={"points_discount_rate": 0.7},
        ended={"points_discount_enabled": False},
    )


async def test_pin_notifies_everyone_by_default(announcement: Announcement):
    """不改开关时与旧版本一致；没有这个字段的旧页面提交后也一样。"""
    assert (await announcement.saved())[announcement.notify_field] is True
    await announcement.save(**announcement.active, **{announcement.pin_field: True})
    assert announcement.take_calls() == [("send_message", None), ("pin_message", True)]
    assert (await announcement.saved())[announcement.notify_field] is True


async def test_pin_can_stay_silent(announcement: Announcement):
    await announcement.save(
        **announcement.active,
        **{announcement.pin_field: True, announcement.notify_field: False},
    )
    assert announcement.take_calls() == [("send_message", None), ("pin_message", False)]
    assert (await announcement.saved())[announcement.notify_field] is False


async def test_switching_notify_does_not_pin_again(announcement: Announcement):
    """公告已经置顶时，切换开关或修改内容都不能再次打扰群成员。"""
    await announcement.save(
        **announcement.active,
        **{announcement.pin_field: True, announcement.notify_field: False},
    )
    announcement.take_calls()
    await announcement.save(**{announcement.notify_field: True})
    await announcement.save(**announcement.changed)
    assert {name for name, _ in announcement.take_calls()} == {"edit_message"}

    await announcement.save(**announcement.ended)
    calls = announcement.take_calls()
    assert ("unpin_message", None) in calls
    assert not {"send_message", "pin_message"} & {name for name, _ in calls}

    await announcement.save(**announcement.active)
    assert ("pin_message", True) in announcement.take_calls()


@pytest.mark.parametrize("notify", [True, False])
async def test_republished_announcement_follows_the_switch(
    announcement: Announcement, monkeypatch: pytest.MonkeyPatch, notify: bool
):
    """公告被人删除后会重新发布，此时同样按开关决定是否通知。"""
    await announcement.save(
        **announcement.active,
        **{announcement.pin_field: True, announcement.notify_field: notify},
    )
    announcement.take_calls()

    async def deleted(*_args: Any, **_kwargs: Any) -> None:
        raise errors.MessageIdInvalidError(None)

    monkeypatch.setattr(announcement.telegram, "edit_message", deleted, raising=False)
    await announcement.save(**announcement.changed)
    assert announcement.take_calls() == [
        ("send_message", None),
        ("pin_message", notify),
    ]


async def test_nothing_is_sent_without_the_pin_switch(announcement: Announcement):
    await announcement.save(
        **announcement.active,
        **{announcement.pin_field: False, announcement.notify_field: True},
    )
    assert announcement.take_calls() == []
