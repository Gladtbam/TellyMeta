# 数据目录与数据库

## 默认路径

没有设置 `data_dir` 与 `log_dir` 时，使用各操作系统的标准路径：

| 运行环境 | 数据目录 | 日志目录 |
| :--- | :--- | :--- |
| Docker / Linux（root） | `/var/lib/tellymeta` | `/var/log/tellymeta` |
| Linux（普通用户） | `~/.local/share/tellymeta` | `~/.local/state/tellymeta/logs` |
| macOS | `~/Library/Application Support/TellyMeta` | `~/Library/Logs/TellyMeta` |
| Windows | `%LOCALAPPDATA%\TellyMeta\data` | `%LOCALAPPDATA%\TellyMeta\logs` |

## 数据库

默认使用数据目录中的 SQLite，不需要任何设置。

### 使用 PostgreSQL

运行交互式向导，创建数据库与用户，并自动写入 `.env` 中的 `database_url`：

```bash
uv run python -m scripts.setup_postgres
```

也可以自己填写连接地址：

```ini
database_url=postgresql+asyncpg://user:password@localhost:5432/tellymeta
```

### 在 SQLite 与 PostgreSQL 之间迁移

先在 `.env` 的 `database_url` 中填写 PostgreSQL 的连接地址并**停止服务**，再把全部数据迁移过去。迁移期间服务仍在运行的话，新产生的数据会丢失。

::: code-group

```bash [Docker]
docker compose down &&
docker compose run --rm tellymeta python -m scripts.migrate_db &&
docker compose up -d
```

```bash [Python]
uv run python -m scripts.migrate_db
```

:::

Docker 需要使用 `latest` 镜像：`sqlite` 镜像没有 PostgreSQL 驱动。

连接地址需要加密连接时，可以在末尾加上 `?sslmode=require`。

## 时区

* **数据库**：所有时间统一以 UTC 保存，接口也输出 UTC 时间，由小程序按用户本地时区显示。
* **`timezone` 设置**：默认 `Asia/Shanghai`，用于定时任务、自然日与自然月的边界、日志，以及 Telegram 通知中的时间。

从早期使用本地时间的数据库升级时，会按当前的 `timezone` 把历史时间转换为 UTC。旧数据属于其他时区时，请在升级前设置环境变量 `MIGRATION_SOURCE_TIMEZONE`，例如 `Asia/Shanghai`。
