"""清理 ghcr.io 上的旧镜像，保留最近若干次发布供回退。

多架构镜像由带标签的索引和不带标签的各架构清单组成。直接删除“无标签版本”会让
旧标签看似存在却无法拉取，因此先读取需要保留的索引，再删除没有被引用的版本。

环境变量: ``GITHUB_TOKEN``、``PACKAGE_OWNER``、``OWNER_TYPE``、``PACKAGE_NAME``。
"""

import base64
import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# 每种镜像保留的发布次数
KEEP_RELEASES = 10
# 新版本先上传各架构清单、最后才写入索引，跳过近期版本以免删除正在发布的内容
MIN_AGE = timedelta(days=1)

# 每次发布的固定标签，例如 20261222-b752756、20261222-b752756-sqlite
RELEASE_TAG = re.compile(r"^\d{8}-[0-9a-f]{7,}(?P<variant>-sqlite|-postgres)?$")

MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


@dataclass(frozen=True, slots=True)
class ImageVersion:
    """镜像仓库中的一个版本，带标签的通常是多架构索引。"""

    id: int
    digest: str
    created_at: datetime
    tags: tuple[str, ...]


def _is_expired_release(
    version: ImageVersion, recent: dict[str, list[ImageVersion]]
) -> bool:
    """是否只有发布标签，且已超出该种镜像的保留数量。"""
    matches = [RELEASE_TAG.match(tag) for tag in version.tags]
    if not all(matches):
        return False
    return not any(
        version in recent[match["variant"] or ""][:KEEP_RELEASES]
        for match in matches
        if match
    )


def select_obsolete(
    versions: list[ImageVersion],
    load_children: Callable[[str], set[str]],
    now: datetime,
) -> list[ImageVersion]:
    """返回可以删除的版本。

    Args:
        versions: 仓库中的全部版本。
        load_children: 读取索引所引用的各架构清单摘要；失败时应抛出异常以中止清理。
        now: 当前时间。
    """
    recent: dict[str, list[ImageVersion]] = {}
    for version in sorted(versions, key=lambda v: v.created_at, reverse=True):
        for tag in version.tags:
            if match := RELEASE_TAG.match(tag):
                recent.setdefault(match["variant"] or "", []).append(version)

    kept = [v for v in versions if v.tags and not _is_expired_release(v, recent)]
    if not kept:
        # 正常情况下至少有 latest，全部没有标签说明数据异常
        return []
    used = {version.digest for version in kept}
    for version in kept:
        used |= load_children(version.digest)
    return [
        v for v in versions if v.digest not in used and now - v.created_at > MIN_AGE
    ]


def _request(url: str, headers: dict[str, str], method: str = "GET") -> Any:
    request = urllib.request.Request(url, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
    return json.loads(body) if body else None


def main() -> None:
    """删除不再被任何保留镜像引用的版本。"""
    token = os.environ["GITHUB_TOKEN"]
    owner = os.environ["PACKAGE_OWNER"].lower()
    package = os.environ["PACKAGE_NAME"].lower()
    scope = "orgs" if os.environ["OWNER_TYPE"] == "Organization" else "users"
    api_url = (
        f"https://api.github.com/{scope}/{owner}/packages/container/{package}/versions"
    )
    api_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }

    versions: list[ImageVersion] = []
    page = 1
    while items := _request(f"{api_url}?per_page=100&page={page}", api_headers):
        versions += [
            ImageVersion(
                id=item["id"],
                digest=item["name"],
                created_at=datetime.fromisoformat(item["created_at"]),
                tags=tuple(item["metadata"]["container"]["tags"]),
            )
            for item in items
        ]
        page += 1

    credentials = base64.b64encode(f"{owner}:{token}".encode()).decode()
    registry_token = _request(
        f"https://ghcr.io/token?scope=repository:{owner}/{package}:pull",
        {"Authorization": f"Basic {credentials}"},
    )["token"]

    def load_children(digest: str) -> set[str]:
        manifest = _request(
            f"https://ghcr.io/v2/{owner}/{package}/manifests/{digest}",
            {"Authorization": f"Bearer {registry_token}", "Accept": MANIFEST_TYPES},
        )
        return {child["digest"] for child in manifest.get("manifests", [])}

    obsolete = select_obsolete(versions, load_children, datetime.now(UTC))
    print(f"共 {len(versions)} 个版本，删除 {len(obsolete)} 个")
    for version in obsolete:
        print(f"删除 {version.digest} {' '.join(version.tags)}")
        _request(f"{api_url}/{version.id}", api_headers, method="DELETE")


if __name__ == "__main__":
    main()
