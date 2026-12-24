# 上游 API 模型

对接 Radarr、Sonarr、Jellyfin 与 Emby 的 REST API 模型（`models/radarr.py` 等）由 [scripts/generate_openapi_models.py](https://github.com/Gladtbam/TellyMeta/blob/master/scripts/generate_openapi_models.py) 根据官方 OpenAPI 文档裁剪生成，请不要手动修改。Webhook 模型在 `models/*_webhook.py` 中手动维护。

## 当前适配的版本

| 服务 | API 版本 | OpenAPI 规范 | 上游文档 |
| :--- | :--- | :--- | :--- |
| Radarr | `3.0.0`（API v3） | `3.0.4` | [openapi.json](https://raw.githubusercontent.com/Radarr/Radarr/develop/src/Radarr.Api.V3/openapi.json) |
| Sonarr | `3.0.0`（API v3） | `3.0.1` | [openapi.json](https://raw.githubusercontent.com/Sonarr/Sonarr/main/src/Sonarr.Api.V3/openapi.json) |
| Jellyfin | `12.4.0` | `3.0.4` | [jellyfin-openapi-stable.json](https://api.jellyfin.org/openapi/jellyfin-openapi-stable.json) |
| Emby | `4.10.2.0` | `3.0.1` | [openapi_v3.json](https://raw.githubusercontent.com/MediaBrowser/Emby.SDK/refs/heads/master/Resources/OpenApi/openapi_v3.json) |

## 更新

* **自动**：GitHub Actions 每周检查上游变化并创建 Pull Request，也可以在 Actions 页面手动运行 [Sync OpenAPI Models](https://github.com/Gladtbam/TellyMeta/actions/workflows/sync-openapi-models.yml)，选择全部或单个服务。
* **手动**：需要可用的 `uvx` 或 `datamodel-codegen`。

```bash
uv run python -m scripts.generate_openapi_models radarr
uv run python -m scripts.generate_openapi_models sonarr
uv run python -m scripts.generate_openapi_models jellyfin
uv run python -m scripts.generate_openapi_models emby
```
