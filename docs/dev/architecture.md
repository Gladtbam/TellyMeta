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
* 持久化的定时任务以 `模块:函数` 的形式存入数据库。移动或改名这些函数时，必须在原位置保留可导入的旧名称，否则升级后任务会被调度器删除。

## 实现要点

* **通知内容**：使用 Python 3.15 的 t-string（`TelegramMessage`）渲染，用户输入会自动转义，不使用模板文件。发送经过异步限流队列，并限制单个会话的频率。
* **账期**：以账号的 `anchor_day` 为基准按自然月计算。到期由定时任务精确触发，另有每日巡检兜底。
* **播放时长**：由 Webhook 驱动的状态机计算有效时长，Emby 有人播放时另外定时检测。
* **流量**：通过 UDP 接收 Nginx 的 JSON 日志，播放清单中的 `PlaySessionId` 用来把后续的分片归到对应的账号。
* **外部验证表达式**：使用标准库 `ast` 解析并限制可用的语法，不执行任意代码。
* **静态资源**：小程序页面使用 `no-cache` 与 `ETag`，更新后不会停留在旧版本。
