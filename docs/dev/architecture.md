# 代码结构

## 技术栈

* **后端**：Python 3.15、FastAPI、SQLAlchemy（异步）、Telethon、APScheduler
* **小程序**：Vue 3、TypeScript、Vite
* **数据库**：SQLite（`aiosqlite`）或 PostgreSQL（`asyncpg` 与 `psycopg`）；备份、恢复与数据库迁移使用 Python 自带的 `sqlite3` 与 `psycopg`

## 分层

依赖只能从上往下，下层不能导入上层：

| 目录 | 职责 |
| :--- | :--- |
| `main.py`、`bootstrap/` | 程序入口、启动与停止 |
| `bot/`、`routes/` | Telegram 指令与 HTTP 接口，只解析请求并调用服务 |
| `jobs/`、`workers/` | 定时任务与后台队列 |
| `services/` | 业务逻辑 |
| `clients/` | 访问 Emby、Jellyfin、Sonarr 等外部服务 |
| `repositories/` | 数据库查询 |
| `models/` | 数据表、接口模型与通知事件 |
| `core/` | 配置、数据库连接、加密、时间等基础设施 |

* 分层、循环导入与查询位置由 `tests/test_architecture.py` 自动检查。新建顶层目录时，需要在其中登记所属的层。
* 接口不自行捕获所有异常：业务上的失败返回 `Result` 或抛出 `ApiError`，连接外部服务器失败与其他意外错误由 `core/errors.py` 统一处理。
* 持久化的定时任务以 `模块:函数` 的形式存入数据库。移动或改名这些函数时，必须在原位置保留可导入的旧名称，否则升级后任务会被调度器删除。

## 常见改动从哪里开始

| 要做的事 | 位置 |
| :--- | :--- |
| 新增设置项 | `repositories/settings_schema.py` 中加一行，读取、保存和默认值都以它为准。键名发布后不能修改，并要登记到 `tests/test_settings_safety.py` |
| 新增接口 | 在 `routes/` 中编写，新文件要登记到 `routes/registry.py`，再重新生成前端类型 |
| 会扣积分或发放奖励的接口 | 使用 `routes/idempotency.py`，网络重试时不会重复执行 |
| 新增定时任务 | 在 `jobs/` 中编写，用 `jobs/session.py` 打开数据库会话 |
| 处理 Emby、Jellyfin 的新事件 | `workers/media_events.py`，两种服务器先整理成相同的内容再处理 |
| 通知的内容与去向 | 内容在 `services/notification_renderer/`，管理员看到和修改的路由在 `services/notification_route_service.py` |
| 用户资料与首页入口 | `services/user_profile.py`，成员首页、管理员的用户卡片和 `/info` 共用 |
| 需要随机数 | 使用 `core/randomness.py`，不要直接用标准库的 `random` |
| 群内置顶公告 | `services/pinned_announcement.py`，限时折扣与开放注册共用 |

## 实现要点

* **通知内容**：使用 Python 3.15 的 t-string（`TelegramMessage`）渲染，用户输入会自动转义，不使用模板文件。发送经过异步限流队列，并限制单个会话的频率。
* **账期**：以账号的 `anchor_day` 为基准按自然月计算。到期由定时任务精确触发，另有每日巡检兜底。
* **播放时长**：由 Webhook 驱动的状态机计算有效时长，Emby 有人播放时另外定时检测。
* **流量**：通过 UDP 接收 Nginx 的 JSON 日志，播放清单中的 `PlaySessionId` 用来把后续的分片归到对应的账号。
* **外部验证表达式**：使用标准库 `ast` 解析并限制可用的语法，不执行任意代码。
* **静态资源**：小程序页面使用 `no-cache` 与 `ETag`，更新后不会停留在旧版本。
