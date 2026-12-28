"""模拟 Sonarr / Radarr 的配置接口，校验规则与官方实现一致。"""

import copy
import json
from typing import Any

import httpx2

type Resource = dict[str, Any]

# 名称按默认优先级从差到优排列；括号内的画质属于同一个默认分组
_RADARR_QUALITIES: list[tuple[int, str]] = [
    (0, "Unknown"), (24, "WORKPRINT"), (25, "CAM"), (26, "TELESYNC"),
    (27, "TELECINE"), (29, "REGIONAL"), (28, "DVDSCR"), (1, "SDTV"), (2, "DVD"),
    (23, "DVD-R"), (8, "WEBDL-480p"), (12, "WEBRip-480p"), (20, "Bluray-480p"),
    (21, "Bluray-576p"), (4, "HDTV-720p"), (5, "WEBDL-720p"), (14, "WEBRip-720p"),
    (6, "Bluray-720p"), (9, "HDTV-1080p"), (3, "WEBDL-1080p"), (15, "WEBRip-1080p"),
    (7, "Bluray-1080p"), (30, "Remux-1080p"), (16, "HDTV-2160p"),
    (18, "WEBDL-2160p"), (17, "WEBRip-2160p"), (19, "Bluray-2160p"),
    (31, "Remux-2160p"), (22, "BR-DISK"), (10, "Raw-HD"),
]  # fmt: skip
_SONARR_QUALITIES: list[tuple[int, str]] = [
    (0, "Unknown"), (1, "SDTV"), (12, "WEBRip-480p"), (8, "WEBDL-480p"), (2, "DVD"),
    (13, "Bluray-480p"), (22, "Bluray-576p"), (4, "HDTV-720p"), (9, "HDTV-1080p"),
    (10, "Raw-HD"), (14, "WEBRip-720p"), (5, "WEBDL-720p"), (6, "Bluray-720p"),
    (15, "WEBRip-1080p"), (3, "WEBDL-1080p"), (7, "Bluray-1080p"),
    (20, "Bluray-1080p Remux"), (16, "HDTV-2160p"), (17, "WEBRip-2160p"),
    (18, "WEBDL-2160p"), (19, "Bluray-2160p"), (21, "Bluray-2160p Remux"),
]  # fmt: skip


class FakeArrServer:
    """有状态的 Sonarr / Radarr，只实现自定义格式、质量配置、体积限制与命名。"""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.qualities = _RADARR_QUALITIES if kind == "radarr" else _SONARR_QUALITIES
        self.max_size: int | None = 2000 if kind == "radarr" else 1000
        self.down = False
        # 成功处理这么多次写入后开始返回 500
        self.fail_after: int | None = None
        # 以这个原因拒绝修改质量配置
        self.reject_profiles: str | None = None
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.formats: dict[int, Resource] = {}
        self.profiles: dict[int, Resource] = {}
        self._next_format_id = 1
        self.definitions: list[Resource] = [
            {
                "id": index,
                "quality": {"id": quality_id, "name": name},
                "title": name,
                "weight": index,
                "minSize": 0,
                "maxSize": 100,
                "preferredSize": 95,
            }
            for index, (quality_id, name) in enumerate(self.qualities, 1)
        ]
        self.naming: Resource = {"id": 1, "replaceIllegalCharacters": True}
        if kind == "radarr":
            self.naming |= {
                "renameMovies": False,
                "standardMovieFormat": "{Movie Title}",
                "movieFolderFormat": "{Movie Title} ({Release Year})",
            }
        else:
            self.naming |= {
                "renameEpisodes": False,
                "standardEpisodeFormat": "{Series Title}",
                "dailyEpisodeFormat": "{Series Title}",
                "animeEpisodeFormat": "{Series Title}",
                "seriesFolderFormat": "{Series Title}",
                "seasonFolderFormat": "Season {season}",
            }

    # --- 准备数据 ---

    def add_profile(self, name: str, **fields: Any) -> int:
        """新增与默认安装相同的质量配置：WEB 720p 与 1080p 已分组，启用两种画质。"""
        items: list[Resource] = []
        for quality_id, quality in self.qualities:
            leaf = {
                "quality": {"id": quality_id, "name": quality},
                "items": [],
                "allowed": quality == "HDTV-1080p",
            }
            group = {"720p": 1001, "1080p": 1002}.get(quality.partition("-")[2])
            if not quality.startswith("WEB") or group is None:
                items.append(leaf)
                continue
            if items[-1].get("id") != group:
                items.append(
                    {
                        "id": group,
                        "name": f"WEB {quality.partition('-')[2]}",
                        "items": [],
                        "allowed": group == 1002,
                    }
                )
            items[-1]["items"].append(leaf | {"allowed": group == 1002})
        profile_id = len(self.profiles) + 1
        self.profiles[profile_id] = {
            "id": profile_id,
            "name": name,
            "upgradeAllowed": False,
            "cutoff": 9,
            "items": items,
            "minFormatScore": 0,
            "cutoffFormatScore": 0,
            "minUpgradeFormatScore": 1,
            "formatItems": [
                {"format": item["id"], "name": item["name"], "score": 0}
                for item in self.formats.values()
            ],
            **fields,
        }
        if self.kind == "radarr":
            self.profiles[profile_id].setdefault("language", {"id": -1, "name": "Any"})
        return profile_id

    def add_format(self, name: str, value: str = "custom") -> int:
        """新增用户自己的自定义格式。"""
        return self._insert_format(
            {
                "name": name,
                "includeCustomFormatWhenRenaming": False,
                "specifications": [
                    {
                        "name": name,
                        "implementation": "ReleaseTitleSpecification",
                        "negate": False,
                        "required": False,
                        "fields": [{"name": "value", "value": value}],
                    }
                ],
            }
        )["id"]

    # --- 读取结果 ---

    def scores(self, profile_id: int) -> dict[str, int]:
        """返回质量配置中不为 0 的评分。"""
        return {
            item["name"]: item["score"]
            for item in self.profiles[profile_id]["formatItems"]
            if item["score"]
        }

    def allowed(self, profile_id: int) -> list[str]:
        """返回启用的画质，从最优到最差。"""
        return [
            item["quality"]["name"] if item.get("quality") else item["name"]
            for item in reversed(self.profiles[profile_id]["items"])
            if item["allowed"]
        ]

    def format_names(self) -> list[str]:
        return [item["name"] for item in self.formats.values()]

    def snapshot(self) -> Any:
        """返回全部配置的副本，用于比较是否有改动。"""
        return copy.deepcopy(
            [self.formats, self.profiles, self.definitions, self.naming]
        )

    # --- 接口 ---

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.removeprefix("/api/v3/")
        if self.down:
            raise httpx2.ConnectError("refused", request=request)
        if request.method == "GET":
            self.reads.append(path)
            return self._read(path)
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            return httpx2.Response(500, json={"message": "database is locked"})
        response = self._write(request.method, path, json.loads(request.content))
        if response.is_success:
            self.writes.append(f"{request.method} {path}")
        return response

    def _read(self, path: str) -> httpx2.Response:
        resources: dict[str, Any] = {
            "customformat": list(self.formats.values()),
            "qualityprofile": list(self.profiles.values()),
            "qualitydefinition": self.definitions,
            "config/naming": self.naming,
        }
        if self.max_size is not None:
            resources["qualitydefinition/limits"] = {"min": 0, "max": self.max_size}
        if self.kind == "radarr":
            resources["language"] = [
                {"id": -1, "name": "Any"},
                {"id": -2, "name": "Original"},
                {"id": 2, "name": "French"},
            ]
        if path not in resources:
            return httpx2.Response(404, json={"message": "NotFound"})
        return httpx2.Response(200, json=resources[path])

    def _write(self, method: str, path: str, body: Any) -> httpx2.Response:
        section, _, key = path.rpartition("/")
        match method, section or path:
            case "POST", "customformat":
                if error := self._check_format(body, None):
                    return _rejected(error)
                return httpx2.Response(201, json=self._insert_format(body))
            case "PUT", "customformat":
                if int(key) not in self.formats or body["id"] != int(key):
                    return httpx2.Response(404, json={"message": "NotFound"})
                if error := self._check_format(body, int(key)):
                    return _rejected(error)
                self.formats[int(key)] = _stored_format(int(key), body)
                for profile in self.profiles.values():
                    for item in profile["formatItems"]:
                        if item["format"] == int(key):
                            item["name"] = body["name"]
            case "PUT", "qualityprofile":
                if error := self.reject_profiles or self._check_profile(body):
                    return _rejected(error)
                self.profiles[int(key)] = body
            case "PUT", "qualitydefinition":
                limit = self.max_size or 400
                for definition in body:
                    if (definition["maxSize"] or 0) > limit:
                        return _rejected("Max size out of range")
                updated = {item["id"]: item for item in body}
                self.definitions = [
                    updated.get(item["id"], item) for item in self.definitions
                ]
            case "PUT", "config/naming":
                self.naming = body
            case _:
                return httpx2.Response(405, json={"message": "MethodNotAllowed"})
        return httpx2.Response(202, json=body)

    def _insert_format(self, body: Resource) -> Resource:
        format_id = self._next_format_id
        self._next_format_id += 1
        self.formats[format_id] = _stored_format(format_id, body)
        for profile in self.profiles.values():
            profile["formatItems"].insert(
                0, {"format": format_id, "name": body["name"], "score": 0}
            )
        return self.formats[format_id]

    def _check_format(self, body: Resource, format_id: int | None) -> str | None:
        if any(
            item["name"] == body["name"] and item["id"] != format_id
            for item in self.formats.values()
        ):
            return "Must be unique."
        return None if body["specifications"] else "Must contain at least one Condition"

    def _check_profile(self, body: Resource) -> str | None:
        items = body["items"]
        groups = [item for item in items if not item.get("quality")]
        leaves = [item for item in items if item.get("quality")]
        group_ids = [item.get("id") for item in groups]
        used = [
            leaf["quality"]["id"]
            for item in items
            for leaf in (item["items"] if item in groups else [item])
        ]
        scores = [item["score"] for item in body["formatItems"]]
        cutoff = [
            item
            for item in items
            if (item["quality"]["id"] if item.get("quality") else item.get("id"))
            == body["cutoff"]
        ]
        rules = {
            "Must contain at least one allowed quality": any(
                item["allowed"] for item in items
            ),
            "Groups must contain multiple qualities": all(
                len(item["items"]) > 1 for item in groups
            ),
            "Individual qualities should not be named": not any(
                item.get("name") for item in leaves
            ),
            "Groups must have a unique ID": all(group_ids)
            and len(set(group_ids)) == len(group_ids),
            "Qualities can only be used once": len(set(used)) == len(used),
            "Must contain all qualities": set(used) == {q for q, _ in self.qualities},
            "Cutoff must be an allowed quality or group": len(cutoff) == 1
            and cutoff[0]["allowed"],
            "All Custom Formats need to be present": {
                item["format"] for item in body["formatItems"]
            }
            == self.formats.keys(),
            "Minimum upgrade score must be at least 1": body["minUpgradeFormatScore"]
            >= 1,
            "Minimum Custom Format Score can never be satisfied": body["minFormatScore"]
            <= max(sum(s for s in scores if s > 0), max(scores, default=0)),
        }
        return next((message for message, ok in rules.items() if not ok), None)


def _stored_format(format_id: int, body: Resource) -> Resource:
    """与真实服务器一样，在返回的条件中附加界面用字段。"""
    return {
        "id": format_id,
        "name": body["name"],
        "includeCustomFormatWhenRenaming": body["includeCustomFormatWhenRenaming"],
        "specifications": [
            {
                **spec,
                "implementationName": spec["implementation"],
                "infoLink": "https://wiki.servarr.com",
                "fields": [
                    {"order": index, "label": entry["name"], "type": "textbox", **entry}
                    for index, entry in enumerate(spec["fields"])
                ],
            }
            for spec in body["specifications"]
        ],
    }


def _rejected(message: str) -> httpx2.Response:
    return httpx2.Response(400, json=[{"propertyName": "", "errorMessage": message}])
