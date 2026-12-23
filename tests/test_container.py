"""容器启动脚本与数据目录的选择；镜像本身由 .github/scripts/check-image.sh 检查。"""

import os
import subprocess
from pathlib import Path

import pytest

from core import config

ROOT = Path(__file__).resolve().parent.parent

STUBS = {
    "id": 'case "$1" in -u) echo "${FAKE_UID:-0}" ;; *) echo "0 44" ;; esac',
    "chown": 'printf "%s\\n" "$@" >> "$CALLS/chown"',
    "setpriv": 'printf "%s\\n" "$@" > "$CALLS/setpriv"',
}


class Container:
    """在本机运行启动脚本，切换用户的命令只做记录。"""

    def __init__(self, directory: Path) -> None:
        self.calls = directory / "calls"
        self.data = directory / "data"
        self.logs = directory / "logs"
        commands = directory / "bin"
        for path in (self.calls, self.data, self.logs, commands):
            path.mkdir()
        for name, body in STUBS.items():
            (commands / name).write_text(f"#!/bin/sh\n{body}\n")
            (commands / name).chmod(0o755)
        self.env = {
            "PATH": f"{commands}:{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "data_dir": str(self.data),
            "LOG_DIR": str(self.logs),
        }

    def start(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(ROOT / "docker/entrypoint.sh"), "echo", "started"],
            env=self.env | env,
            capture_output=True,
            text=True,
            check=False,
        )

    def lines(self, command: str) -> list[str]:
        path = self.calls / command
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def container(tmp_path: Path) -> Container:
    return Container(tmp_path)


def test_only_own_files_change_owner(container: Container):
    """数据目录可能是自定义的，其中也可能有其他程序的文件。"""
    own = [
        container.data / "tellymeta.db",
        container.data / "tellymeta-jobs.db",
        container.data / "telegram.session",
        container.logs / "app.log",
    ]
    other = [container.data / "postgres" / "PG_VERSION", container.data / "notes.txt"]
    (container.data / "postgres").mkdir()
    for path in own + other:
        path.touch()

    result = container.start(PUID="4321", PGID="4322")
    assert (result.returncode, result.stderr) == (0, "")
    changed = set(container.lines("chown")) - {"-h", "4321:4322"}
    folders = [container.data, container.data / "backups", container.logs]
    assert changed == {str(path) for path in own + folders}
    assert container.lines("setpriv") == [
        *("--reuid", "4321", "--regid", "4322", "--no-new-privs"),
        *("--groups", "44", "echo", "started"),
    ]


def test_custom_database_changes_owner(container: Container):
    """数据库改用其他名称时也要能由普通用户写入，但不影响同目录的其他文件。"""
    names = ("media.db", "media.db-wal", "media-jobs.db", "other.db")
    for name in names:
        (container.data / name).touch()
    url = f"sqlite+aiosqlite:///{container.data}/media.db?timeout=5"
    for env in ({"database_url": url}, {"DATABASE_URL": url}):
        (container.calls / "chown").unlink(missing_ok=True)
        assert container.start(PUID="4321", **env).stderr == ""
        changed = {Path(line).name for line in container.lines("chown")}
        assert changed & set(names) == set(names[:3])


def test_starts_when_data_cannot_be_prepared(container: Container):
    """NFS 等目录可能不允许 root 写入，此时仍由指定的用户尝试启动。"""
    container.data.chmod(0o500)
    result = container.start(PUID="4321")
    container.data.chmod(0o700)
    assert result.returncode == 0
    assert "无法修改" in result.stderr
    assert container.lines("setpriv")[-2:] == ["echo", "started"]


def test_without_puid_nothing_changes(container: Container):
    for env in ({}, {"FAKE_UID": "1000", "PUID": "4321"}):
        result = container.start(**env)
        assert result.stdout == "started\n"
    assert container.lines("chown") == container.lines("setpriv") == []
    assert container.start(PUID="emby").returncode == 1


def test_build_context_keeps_the_entrypoint():
    """发布流程使用 docker/.dockerignore，规则依次生效，以最后匹配的为准。"""
    rules = (ROOT / "docker/.dockerignore").read_text().splitlines()
    related = [rule for rule in rules if "docker" in rule and not rule.startswith("#")]
    assert related == ["docker/*", "!docker/entrypoint.sh"]
    assert (
        "install -m 755 docker/entrypoint.sh"
        in (ROOT / "docker/Dockerfile").read_text()
    )


@pytest.mark.parametrize(
    ("uid", "used_before", "expected"),
    [
        (1000, False, "/var/lib/tellymeta"),
        (1000, True, "{home}/.local/share/tellymeta"),
        (0, True, "/var/lib/tellymeta"),
    ],
)
def test_existing_data_is_found_after_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    uid: int,
    used_before: bool,
    expected: str,
):
    """以 ``user:`` 运行的旧部署把数据放在主目录中，更新后不能换成空目录。"""
    monkeypatch.setenv("TELLYMETA_SYSTEM_DIRS", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setattr(config.os, "geteuid", lambda: uid)
    monkeypatch.setattr(config.get_settings(), "data_dir", "")
    if used_before:
        (tmp_path / ".local/share/tellymeta").mkdir(parents=True)
    assert str(config.get_data_dir()) == expected.format(home=tmp_path)
