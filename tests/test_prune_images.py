"""发布流程清理旧镜像时，保留的版本必须完整可拉取。"""

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent / ".github" / "scripts" / "prune_images.py"
)
NOW = datetime(2027, 1, 31, tzinfo=UTC)
VARIANTS = ("", "-sqlite", "-postgres")


@pytest.fixture(scope="module")
def prune() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prune_images", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Registry:
    """模拟镜像仓库：每次发布写入三种镜像，每种含索引与两个架构的清单。"""

    def __init__(self, prune: ModuleType) -> None:
        self.prune = prune
        self.versions: list = []
        self.children: dict[str, set[str]] = {}

    def add(self, digest: str, age_days: float, *tags: str) -> None:
        created_at = NOW - timedelta(days=age_days)
        version = self.prune.ImageVersion(len(self.versions), digest, created_at, tags)
        self.versions.append(version)

    def publish(self, age_days: int, *, is_latest: bool = False) -> None:
        day = (NOW - timedelta(days=age_days)).strftime("%Y%m%d")
        for variant in VARIANTS:
            index = f"{day}{variant}"
            self.children[index] = {f"{index}-amd64", f"{index}-arm64"}
            for child in self.children[index]:
                self.add(child, age_days)
            tags = [f"{day}-abcdef0{variant}"]
            if is_latest:
                tags += [variant.removeprefix("-") or "latest", f"master{variant}"]
            self.add(index, age_days, *tags)

    def obsolete(self) -> set[str]:
        selected = self.prune.select_obsolete(
            self.versions, lambda digest: self.children.get(digest, set()), NOW
        )
        return {version.digest for version in selected}


@pytest.fixture
def registry(prune: ModuleType) -> Registry:
    return Registry(prune)


def test_keeps_complete_recent_releases(registry: Registry, prune: ModuleType):
    ages = range(2, 2 + prune.KEEP_RELEASES + 3)
    for age in ages:
        registry.publish(age, is_latest=age == 2)

    obsolete = registry.obsolete()

    expired_days = {(NOW - timedelta(days=age)).strftime("%Y%m%d") for age in ages[-3:]}
    assert {digest[:8] for digest in obsolete} == expired_days
    assert len(obsolete) == 3 * len(VARIANTS) * 3, "过期版本的索引与各架构清单一并删除"


def test_keeps_named_tags_and_recent_uploads(registry: Registry):
    registry.publish(2, is_latest=True)
    registry.add("v1", 900, "0.1.0", "0.1")
    registry.children["v1"] = {"v1-amd64"}
    registry.add("v1-amd64", 900)
    registry.add("orphan", 30)
    registry.add("uploading", 0.1)
    assert registry.obsolete() == {"orphan"}


def test_deletes_nothing_when_unsure(registry: Registry, prune: ModuleType):
    registry.add("a", 30)
    registry.add("b", 30)
    assert registry.obsolete() == set(), "没有任何标签说明数据异常"

    registry.publish(2, is_latest=True)

    def unavailable(_digest: str) -> set[str]:
        raise OSError("registry is down")

    with pytest.raises(OSError, match="registry is down"):
        prune.select_obsolete(registry.versions, unavailable, NOW)
