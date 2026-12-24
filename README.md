# 🌌 TellyMeta

**TellyMeta** 是一个集成了 Emby/Jellyfin、Sonarr、Radarr、qBittorrent 与 Nginx 流量采集能力的 **Telegram 媒体库管理与社区运营机器人**。

旨在简化媒体库的日常运营工作，提供自动求片、AI 元数据翻译、通知推送、账号全生命周期托管，以及可独立自由组合的**积分、播放时长保活、流量配额与当期流量包**三大运营体系。

[功能特性](#-功能特性) • [部署指南](#-部署指南) • [数据目录与数据库](#-数据目录与数据库) • [指令手册](#-指令手册) • [通知路由与 Webhook](#-统一通知路由与-webhook)

---

## ✨ 功能特性

### 🤖 自动化处理
* **多实例支持**：同时接管多个 Sonarr/Radarr、Emby/Jellyfin 与 qBittorrent 服务端，支持媒体库绑定、路径映射及按服多话题（Forum Topic）分流通知。
* **智能求片系统**：支持按标题或 TMDB/TVDB ID 搜索与去重检测，各媒体服务器可独立配置求片开关与定价模式（`0` 积分免费求片、固定积分或按续费积分比例）。影片已有人求时可以登记「我也想看」，不消耗积分，入库或被拒绝时一并通知；审核卡片会显示有几人想看。
* **TRaSH Guides 同步**：在小程序中为 Sonarr/Radarr 选择 [TRaSH Guides](https://trash-guides.info) 的推荐配置，包括质量配置与评分、文件大小限制和文件命名规则。每部分单独选择，**默认全部不同步**；分数、画质、体积和命名都可以在小程序中修改，与指南合并后再写入；写入前列出全部改动，确认后才会修改服务器，并可恢复到同步前。详见「[TRaSH Guides 同步](#-trash-guides-同步)」。
* **片源报错**：用户在小程序中反馈字幕缺失、音画不同步等问题，管理员收到处理卡片，处理后自动通知提交人。每人最多同时有 5 个待处理的问题。
* **AI 翻译与 NFO 维护**：集成 OpenAI 将元数据自动翻译为中文并缓存，支持按 Emby/Jellyfin 服务器独立控制 AI 翻译开关；内置 Python 标准库 XML 引擎，支持电影/剧集/分集 NFO 元数据重建与生成。
* **统一分层通知管线**：采用 Python 3.15 `t-string`（`TelegramMessage`）双端自动转义安全渲染，内置异步限流队列、单会话节流、30 分钟同源运维告警冷却与 30 天站内收件箱兜底；支持全局路由矩阵与各服务器独立「通知」页签分级管控，Webhook 支持 `X-Webhook-Token` 与 `Authorization: Bearer` 鉴权。
* **字幕助手与清理**：支持交互式 Zip 压缩包上传与剧集/电影自动匹配导入（含路径穿越与体积限制审计）；可选集成 MKVToolNix 自动清理内封多余字幕轨道（支持按 Sonarr/Radarr 服务器独立开关）。

### 💎 账号托管与三体系独立运营
> **积分、播放时长统计、Nginx 流量采集**支持各自独立开关与任意组合，关闭任一上层开关时保留持久化配置，并在前端界面、Bot 指令与私聊通知中自动隐藏已关闭能力。

* **自然月账期与事件驱动调度**：支持按服务器配置「有效自然月数」，基于账户 `anchor_day` 锚定自然月周期；采用 APScheduler 事件驱动精准调度器与每日兜底巡检，覆盖到期提醒、自动续期、过期封禁、删号清理及周期重置。
* **积分与 9 项细粒度子开关**：支持群组每日 `/checkin`（含连续签到奖励与多档幸运签到奖励：积分、激活码、延寿、当期流量包）、活跃发言积分结算，以及动态中位数或固定续费积分模式；内置 **9 项细粒度子开关**（`签到积分`、`群聊发言积分`、`积分自注册`、`积分续期`、`积分求片`、`积分生成激活码`、`积分兑换流量包`、`刷屏扣分`、`警告扣分`），同时保持免费求片、激活码兑换与仅记次警告独立运作。
* **播放时长统计、观看度与自动续期**：通过播放状态机与 Emby 按需心跳精确统计有效播放时长；支持配置单服时长保活门槛与用户可控的「自动续期」开关（到期时优先免积分时长续期，未达标时若该服开启积分续期则自动回退积分扣款）。用户在账号详情页通过 **「观看度」百分比进度条**（未达标不虚高显示 `100%`）查看保活进度并免积分续期，管理端保留精确时长统计。
* **积分明细**：记录每次积分变动的原因与余额，用户可查看自己的明细，管理员可在用户卡片中查看。明细从升级到该版本后开始记录，保留一年。
* **榜单**：群成员可在小程序查看积分、观看时长、签到与小游戏榜的前 20 名及自己的名次。观看时长榜会公开上榜者看了多久，**默认关闭**；在「系统设置 → 榜单」中开启后，每周还会在群里公布最近 7 天的前 10 名。
* **Nginx 流量配额、告警与当期流量包**：内置 asyncio UDP 监听接收 Nginx JSON syslog 报文，支持直连流、HLS/DASH 分片、下载流统计与 HLS 清单 `PlaySessionId` 预热归因；支持单服月基础流量配额（GiB）、80%/100% 超流告警及 **超流自动停用与安全解封**（与过期封禁严格隔离）。用户可按服兑换**当期流量包**，管理员可调整单账号**当期临时调额**，两者均在周期重置时清零，不跨周期囤积。
* **退群自动清理与入群验证**：支持退群用户媒体账号自动清理，以及入群图形验证码（含管理员邀请免验证）。

### 🛡️ 管理与安全
* **服务状态与维护公告**：小程序首页显示用户所在媒体服务器是否离线；管理员可发布维护公告，显示在首页并可同时发到群组，到预计结束时间后自动隐藏。
* **登录设备**：用户可查看正在使用自己账号的设备，并让陌生设备退出登录。
* **用户查询与账号停用**：管理员可在小程序中按昵称、`@用户名`、ID 或媒体账号名查找用户，并在用户卡片中停用、恢复单个媒体账号，或延长有效期以解封。被停用的账号有效期照常计算，续期和重置密码都不会使其恢复。
* **登录告警处理**：账号因多次输错密码被媒体服务器锁定，或出现异常登录时，管理员可直接在告警消息中解除锁定、停用或恢复账号。
* **运营概览**：管理员在一页中查看账号状态、即将到期的账号、服务器在线状态与流量、待审核求片和待处理报错。
* **Telegram Mini App 管理后台**：支持在小程序内统一管理服务器连接与独立策略（含单服「通知」页签、默认 `UserPolicy` JSON 模板与批量同步、按服 AI 翻译 / MKV 清理子开关）、系统开关与 9 项积分子开关、通知路由矩阵与近 30 天运维告警审计、AI/元数据/调度参数、用户详情卡片（含单账号流量临时调额）等。
* **高级注册与外部验证**：支持默认（积分/邀请码）、开放、名额限制、限时开放、关闭及外部验证（自定义安全表达式解析，每个验证码在每台服务器只能使用一次）注册模式，并支持为各服务器配置用户协议（TOS）。
* **媒体服务器管理员绑定**：在「服务器设置 → 高级」中将安装 Emby/Jellyfin 时创建的管理员账号绑定到本人，即可在小程序中重置密码；绑定账号长期有效，不受到期、流量与 NSFW 管控，解绑或退群清理均不会删除外部账号。
* **一键安全锁定**：怀疑媒体服务器被入侵时，在系统设置中一键停用全部媒体账号并通知用户，续期、兑换等操作均不会解除锁定，仅用户重置密码后恢复；服务器离线时自动重试，并汇报未绑定 Telegram 的账号。管理员账号无法被停用，改为更换随机密码。
* **密钥加密存储**：配置主密钥后，数据库与每日备份中的 API Key、qBittorrent 密码和 Webhook Token 均以密文保存，支持更换主密钥。
* **安全加强**：Webhook Token 鉴权、Python 3.15 `t-string` 自动转义渲染、标准库 AST 安全表达式求值、非交互关键动作幂等保护及静态资源 `no-cache` + `ETag` 强协商缓存。

## 🛠️ 技术栈

* **核心框架**: Python 3.15, FastAPI, SQLAlchemy (Async), Telethon, APScheduler
* **小程序**: Vue 3, TypeScript, Vite
* **数据库**: SQLite (`aiosqlite`) / PostgreSQL (`asyncpg` + `psycopg`)，按需选择依赖
* **媒体与反代**: Sonarr, Radarr, Emby, Jellyfin, Nginx (JSON syslog UDP 流量上报)
* **辅助工具**: qBittorrent, OpenAI, MKVToolNix (可选)

---

## 🚀 部署指南

### 方式一：Docker 部署 (推荐)

最简单、最稳定的部署方式，适合大多数用户。

> [!NOTE]
> **镜像标签说明**：
> * `ghcr.io/gladtbam/tellymeta:latest`：内置 SQLite 与 PostgreSQL 全部数据库驱动。
> * `ghcr.io/gladtbam/tellymeta:sqlite`：仅内置 SQLite 驱动，体积更精简。
> * `ghcr.io/gladtbam/tellymeta:postgres`：仅内置 PostgreSQL 驱动。
> * `ghcr.io/gladtbam/tellymeta:<日期>-<提交>`：某一次发布的固定版本，例如 `20261222-b752756`，精简版带 `-sqlite` 或 `-postgres` 后缀。每种镜像保留最近 10 次发布，全部标签见 [镜像列表](https://github.com/Gladtbam/TellyMeta/pkgs/container/tellymeta)。

1.  **创建目录与配置**
    创建 `docker-compose.yaml` 文件：

    ```yaml
    services:
      tellymeta:
        image: ghcr.io/gladtbam/tellymeta:latest
        container_name: tellymeta
        restart: unless-stopped
        ports:
          - "127.0.0.1:5080:5080" # 仅允许本机访问，由同机的 Nginx 对外提供 HTTPS
          # - "127.0.0.1:5140:5140/udp" # 如需接收同机 Nginx 的 syslog 流量日志可放开此 UDP 端口
        volumes:
          - ./data:/var/lib/tellymeta
          - ./logs:/var/log/tellymeta
        environment:
          - TZ=Asia/Shanghai
          - PUID=1000 # 运行程序的用户，见下方说明
          - PGID=1000
        env_file:
          - .env
    ```

> [!IMPORTANT]
> **端口默认只对本机开放**：`5080` 是未加密的 HTTP 端口，请由 Nginx 提供 HTTPS 访问，不要直接暴露到公网。
> * Emby、Sonarr 等在其他容器或机器上时，Webhook 请填写 Nginx 的 HTTPS 地址；与 TellyMeta 在同一 Docker 网络内也可填写 `http://tellymeta:5080`。
> * 必须让其他机器直接访问时，才把端口改为 `"5080:5080"`，并用防火墙限制来源。Docker 发布的端口通常不受 `ufw` 规则限制，请在云服务器安全组或 `DOCKER-USER` 链中设置。
> * 直接用 Python 运行时，程序默认监听所有网卡。Nginx 在同一台机器时，请在 `.env` 中设置 `listen_host=127.0.0.1`，否则用防火墙禁止外部访问 `5080` 与 `5140/udp`。

> [!NOTE]
> **运行用户**：`PUID` 与 `PGID` 应与媒体文件的所有者一致（可用 `id emby` 查看），否则无法合并 MKV、写入 NFO 与字幕。
> * 启动时会自动把数据与日志目录中本程序文件的归属改为该用户，已有部署直接加上这两项再重建容器即可；`backup_copy_dir` 指定的目录需要自行授权。
> * 需要额外的组权限时，使用 compose 的 `group_add`。
> * 不设置 `PUID` 时仍以 root 运行，不建议。

> [!WARNING]
> **从 v1 升级到 v2**：容器内默认数据与日志挂载路径已从 `/app/data`、`/app/logs` 变更为 `/var/lib/tellymeta` 与 `/var/log/tellymeta`。升级前请务必修改 `docker-compose.yaml` 中的挂载路径，否则将无法读取旧版数据库与 Session 文件。

2.  **环境变量配置**
    创建 `.env` 文件并填入基础信息（参考下文配置说明）。

3.  **启动服务**
    ```bash
    docker compose up -d
    ```
    `docker compose ps` 显示 `healthy` 表示运行正常。数据库、Telegram 连接或定时任务停止工作时会变为 `unhealthy`，原因见日志。Docker 只标记状态，不会因此自动重启容器。Telegram 断线后 Bot 会自动重连，无需重启。

#### 更新与回退

新版本启动时可能会升级数据库，而旧版本无法使用升级后的数据库。因此每次更新前请先停止服务并备份整个数据目录：

```bash
docker compose down
cp -a data data.bak
docker compose pull
docker compose up -d
```

如需退回旧版本：
1. 执行 `docker compose down`，把当前的 `data` 目录移到别处，再将 `data.bak` 复制为 `data`。
2. 将 `docker-compose.yaml` 中的 `latest` 改为之前版本的固定标签。
3. 执行 `docker compose up -d`。更新之后产生的数据不会保留。

> [!NOTE]
> **使用 PostgreSQL 时**，数据库不在 `data` 目录中，需要另外备份与恢复：
> * 停止服务之前，先执行 `docker compose exec tellymeta python -m scripts.backup_db`，看到“备份完成”后再继续。提示 `No module named scripts.backup_db` 说明当前版本还没有这个命令，这一次请改用 `pg_dump` 备份。
> * 回退时，先**删除并重新创建空的数据库**，再换回旧版本，按「备份与恢复」导回（`pg_dump` 的备份用 `psql` 或 `pg_restore` 导回）。旧版本不认识升级后的表结构，不能直接覆盖原来的数据库。

---

### 方式二：Python 直接部署 (非 Docker)

适合开发者或习惯使用宿主机环境的用户。

**前置要求**：
* Python 3.15
* [uv](https://github.com/astral-sh/uv) (推荐) 或 pip
* Node.js 22.12 或更高版本（用于构建小程序）

#### 1. 克隆代码
```bash
git clone https://github.com/gladtbam/TellyMeta.git
cd TellyMeta
```

#### 2. 安装依赖

> [!IMPORTANT]
> **从 v1 升级到 v2**：自 2.0.0 起，数据库驱动改为可选依赖（extras）。更新代码后不能再直接运行 `uv sync`，请根据所用数据库显式指定 `--extra` 或 `--all-extras`，否则会因缺少驱动无法启动。

**使用 uv (推荐，速度极快):**
```bash
# 仅使用 SQLite
uv sync --extra sqlite

# 仅使用 PostgreSQL（附带 aiosqlite，用于生成备份文件）
uv sync --extra postgres

# 同时安装 SQLite 与 PostgreSQL 驱动（如需执行数据库迁移）
uv sync --all-extras

# 生产部署若无需安装 ruff / pyright 等开发依赖，可追加 --no-dev
uv sync --no-dev --extra sqlite
```

**使用 pip:**
```bash
# 按需选择 [sqlite]、[postgres] 或 [sqlite,postgres]
pip install ".[sqlite]"
```

#### 3. 配置环境
复制示例配置文件：
```bash
cp .env.example .env
```
编辑 `.env` 文件，填入你的 Telegram API 信息等。

#### 4. 构建小程序
需要 Node.js 22.12 或更高版本。首次部署和每次更新代码后都要执行，未构建时小程序会显示“尚未构建”的提示，Bot 的其他功能不受影响。

```bash
cd web
npm ci
npm run build
cd ..
```

> [!TIP]
> Docker 镜像已包含构建好的小程序，无需执行此步骤。

<details>
<summary>开发与测试</summary>

提交前可在本地运行与发布流程相同的检查。测试使用独立的临时数据，不会读取 `.env`，也不会连接 Telegram 或媒体服务器：

```bash
uv sync --all-extras
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run pytest
```

默认只测试 SQLite。设置 `TEST_POSTGRES_URL=postgresql+psycopg://用户:密码@主机:5432/postgres` 后会同时测试 PostgreSQL，测试会自动创建并删除临时数据库。

小程序：

* `npm run dev`：启动开发服务器，`/api` 请求会转发到本机 `5080` 端口。
* `npm run gen:api`：修改后端接口后，重新生成 `web/src/api/schema.d.ts` 中的类型。

</details>

#### 5. 运行
```bash
# 如果使用 uv
uv run main.py

# 如果使用 pip (确保在虚拟环境中)
python main.py
```

#### 6. systemd 服务

以下以安装在 `/opt/TellyMeta`、使用 `emby` 用户运行为例。

**准备运行环境**：uv 默认把 Python 装在当前用户的主目录中，服务用户可能无权读取，因此改装到公共目录。如果已有 `.venv`，请先删除再执行。

```bash
cd /opt/TellyMeta
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev --extra sqlite
sudo chown root:emby .env && sudo chmod 640 .env
```

**设置数据目录**：全新部署时在 `.env` 中填写以下几项，目录由 systemd 自动创建。

```ini
data_dir = '/var/lib/tellymeta'
log_dir = '/var/log/tellymeta'
# Nginx 在同一台机器时，只允许本机访问
listen_host = '127.0.0.1'
```

> [!WARNING]
> 已有部署不要直接修改 `data_dir`，否则程序会使用新目录中的空数据库。请保持原来的设置，或先停止服务，把原目录中的全部文件移动到新目录后再修改。

**创建服务**：将 `User` 与 `Group` 改为 Emby / Jellyfin 的服务用户，程序才能读写媒体文件。

```bash
sudo tee /etc/systemd/system/tellymeta.service << 'EOF'
[Unit]
Description=TellyMeta
Wants=network-online.target
After=network-online.target postgresql.service

[Service]
Type=simple
User=emby
Group=emby
UMask=0002
WorkingDirectory=/opt/TellyMeta
ExecStart=/opt/TellyMeta/.venv/bin/python main.py
Restart=on-failure
RestartSec=5
SuccessExitStatus=143

# 自动创建 /var/lib/tellymeta 与 /var/log/tellymeta，归上面的用户所有
StateDirectory=tellymeta
StateDirectoryMode=0750
LogsDirectory=tellymeta
LogsDirectoryMode=0750

NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now tellymeta
```

**查看状态与日志**：

```bash
systemctl status tellymeta
journalctl -u tellymeta -f
curl -fsS http://127.0.0.1:5080/healthz
```

**执行维护命令**：需要以服务用户的身份运行，例如立即备份：

```bash
cd /opt/TellyMeta && sudo -u emby .venv/bin/python -m scripts.backup_db
```

**更新版本**：

```bash
cd /opt/TellyMeta &&
sudo -u emby .venv/bin/python -m scripts.backup_db &&
sudo systemctl stop tellymeta &&
sudo git pull &&
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev --extra sqlite &&
(cd web && sudo npm ci && sudo npm run build) &&
sudo systemctl start tellymeta
```

任何一步失败都不会继续执行。提示 `No module named scripts.backup_db` 说明当前版本还没有备份命令，这一次请先停止服务，复制整个数据目录（使用 PostgreSQL 时改用 `pg_dump`），再从 `sudo git pull` 开始执行。

---

## 🗄️ 数据目录与数据库

### 默认数据与日志路径

2.0.0 起不再默认写入项目根目录下的 `./data` 与 `./logs`，而是遵循各操作系统标准路径（可通过 `.env` 中的 `data_dir` 与 `log_dir` 自定义覆盖）：

| 运行环境 | 默认数据目录 (`data_dir`) | 默认日志目录 (`log_dir`) |
| :--- | :--- | :--- |
| **Docker / Linux (`root`)** | `/var/lib/tellymeta` | `/var/log/tellymeta` |
| **Linux (非 root 用户 / XDG)** | `~/.local/share/tellymeta` | `~/.local/state/tellymeta/logs` |
| **macOS** | `~/Library/Application Support/TellyMeta` | `~/Library/Logs/TellyMeta` |
| **Windows** | `%LOCALAPPDATA%\TellyMeta\data` | `%LOCALAPPDATA%\TellyMeta\logs` |

> [!CAUTION]
> **从 v1 迁移非 Docker 部署数据时，请先停止 TellyMeta 服务并做好备份！**
>
> 可使用内置脚本将旧版 `./data` 与 `./logs` 迁移到当前系统标准目录：
> ```bash
> uv run python -m scripts.migrate_dirs
> ```
> 若使用 `systemd` 以特定用户（如 `jellyfin`）运行服务，请**以同一服务用户身份**执行迁移（或迁移后修正目录属主与权限），避免出现目录位置不一致或只读数据库错误；也可直接在 `.env` 中显式指定 `data_dir` 与 `log_dir` 沿用旧目录。

### 数据库配置与迁移工具

* **初始化 PostgreSQL（可选）**：如需使用 PostgreSQL，可运行交互式向导创建数据库、用户并自动写入 `.env` 中的 `database_url`：
  ```bash
  uv run python -m scripts.setup_postgres
  ```
* **SQLite ↔ PostgreSQL 数据迁移**：支持在两种数据库之间进行全表数据迁移（执行前请安装 `--all-extras`）：
  ```bash
  uv run python -m scripts.migrate_db
  ```

### 备份与恢复

程序每天自动备份数据库（默认 04:00，保留 7 天，可在小程序的运维设置中修改），保存在数据目录的 `backups` 中。SQLite 与 PostgreSQL 的备份都是可独立使用的 SQLite 文件，不需要 `pg_dump`。备份失败时会发送运维告警。

* **保存到另一块磁盘（建议）**：备份默认与数据库在同一块磁盘上，磁盘损坏时会一起丢失。设置 `backup_copy_dir` 后，每次备份会再复制一份到该目录。Docker 部署还需要在 `docker-compose.yaml` 中挂载：
  ```yaml
  volumes:
    - /mnt/nas/tellymeta:/backup   # 并在 .env 中设置 backup_copy_dir=/backup
  ```
  目录需要事先建好，并且必须与数据目录在不同的磁盘上。目录不存在，或因磁盘未挂载而仍在原来的磁盘上时，不会复制，并发送运维告警。Docker 部署重新挂载磁盘后，需要重启容器才能识别。
* **立即备份**：文件名带时间，不会覆盖每日备份，也不会顺带清理旧备份。
  ```bash
  uv run python -m scripts.backup_db
  ```
* **恢复 SQLite**：停止服务，删除数据目录中的 `tellymeta.db`、`tellymeta.db-wal` 与 `tellymeta.db-shm`，把备份复制为 `tellymeta.db` 后启动；有同名的 `-jobs.db` 备份时，同样复制为 `tellymeta-jobs.db`。使用 systemd 部署时，请以服务用户复制（如 `sudo -u emby cp …`），否则文件归 root 所有，程序无法写入。
* **恢复 PostgreSQL**：停止服务，执行以下命令，数据库中的现有数据会被备份内容**覆盖**。较旧版本的备份会自动升级，备份文件本身不会改动。尚未触发的一次性定时任务（如入群验证超时）不在备份中。如果是为了退回旧版本，请先删除并重新创建空的数据库。
  ```bash
  uv run python -m scripts.migrate_db --source <备份文件> --truncate
  ```
  Docker 部署请使用以下命令，`data/backups` 中的备份在容器内位于 `/var/lib/tellymeta/backups`：
  ```bash
  docker compose run --rm tellymeta python -m scripts.migrate_db --source /var/lib/tellymeta/backups/<备份文件> --truncate
  ```

> [!IMPORTANT]
> 备份只包含数据库。请另外保存 `.env` 与 `encryption_key`，缺少主密钥时备份中的 API Key 无法解密。

### 密钥加密

设置 `encryption_key` 后，数据库中的媒体服务器 / Sonarr / Radarr API Key、qBittorrent 密码、AI / TMDB / TVDB API Key 与 Webhook Token 会使用 [Fernet](https://cryptography.io/en/latest/fernet/) 加密保存；未设置时仍以明文保存，并在启动时提示。

**启用**：生成主密钥，填入 `.env` 的 `encryption_key` 后重启，已有的明文会自动加密。

```bash
openssl rand -base64 32 | tr '+/' '-_'
```

> [!IMPORTANT]
> * 请另行备份主密钥，**不要与数据库备份放在一起**。主密钥丢失后无法恢复，只能重新填写全部 API Key。
> * 启用前生成的数据库备份仍是明文，确认运行正常后请删除数据目录 `backups` 中的旧备份；如果旧备份曾经外传，请到各服务重新生成 API Key。
> * 加密只能防止数据库或备份单独泄露。服务器本身被入侵时，攻击者可以同时读取 `.env`；数据目录中的 `telegram.session` 也未加密，请妥善保管整个数据目录。

* **更换主密钥**：将新密钥写在前面、旧密钥写在后面，以英文逗号分隔（`encryption_key=新密钥,旧密钥`）后重启，数据会自动改用新密钥加密。之后即可移除旧密钥，但恢复更换前的备份时仍需要它。
* **主密钥填错或缺失**：程序会拒绝启动且不修改数据，填回正确的主密钥即可。
* **主密钥丢失**：停止服务，填入新的主密钥，再执行以下命令清空无法解密的密钥。启动后在小程序设置中重新填写 API Key，并把新的 Webhook 地址更新到各服务器。不加 `--yes` 时只列出受影响的项目。
  ```bash
  uv run python -m scripts.reset_secrets --yes
  ```
  Docker 部署请使用 `docker compose run --rm tellymeta python -m scripts.reset_secrets --yes`。
* **数据库迁移工具**：`scripts.migrate_db` 需要在相同的 `encryption_key` 下运行。
* **退回旧版本**：旧版本无法读取密文，请先停止服务，在当前版本中执行 `uv run alembic downgrade c6d7e8f9a0b1` 解密并还原表结构，再切换版本。

### 时区与时间存储规范

* **全链路 UTC 存储**：数据库内所有时间字段统一以 **UTC** 存储（PostgreSQL 原生使用 `TIMESTAMPTZ`，SQLite 以规范化 UTC 存储），API 与 Mini App 接口输出标准 RFC 3339 UTC 时间戳，由浏览器按用户本地时区渲染。
* **业务与展示时区 (`timezone`)**：`.env` 中的 `timezone`（默认 `Asia/Shanghai`）用于控制进程日志时间、定时任务（Cron）触发、自然日/自然月账期边界计算及 Telegram 文本通知的时间格式化。
* **历史库升级提示**：若从早期使用本地无时区时间（naive datetime）的数据库升级，执行 Alembic 迁移时会按当前配置时区将历史时间转换至 UTC；如需显式指定旧数据所属源时区，可在升级前设置环境变量 `MIGRATION_SOURCE_TIMEZONE`（例如 `Asia/Shanghai`）。

---

## ⚙️ 基础配置说明 (.env)

无论哪种部署方式，都需要配置 `.env` 文件。

```ini
# --- 基础配置 ---
# 日志级别 (DEBUG/INFO/WARNING/ERROR)
log_level=INFO
# 服务运行端口
port=5080
# 监听地址；用 Python 直接部署且 Nginx 在同一台机器时建议改为 127.0.0.1，Docker 部署不要修改
# listen_host=0.0.0.0
# 业务与展示时区（用于定时任务、自然日/月边界、日志与 Telegram 文本展示；数据库底层统一按 UTC 存储）
timezone=Asia/Shanghai
# 代理设置 (可选)
# 格式: socks5://user:password@host:port / http://user:password@host:port
proxy=socks5://user:password@host:port

# --- 存储与数据库 (可选) ---
# 自定义数据目录与日志目录（留空则使用系统标准路径）
# data_dir=/var/lib/tellymeta
# log_dir=/var/log/tellymeta
# 每次备份额外复制到的目录，应位于另一块磁盘，详见「备份与恢复」
# backup_copy_dir=/backup
# 数据库连接串（留空则默认使用 data_dir 下的 SQLite）
# PostgreSQL 示例: postgresql+asyncpg://user:password@localhost:5432/tellymeta
# database_url=
# 主密钥 (建议设置)：加密数据库中的 API Key 与 Webhook Token，详见「密钥加密」
# 生成方法: openssl rand -base64 32 | tr '+/' '-_'
encryption_key=

# --- Telegram 配置 (必填) ---
# 从 https://my.telegram.org 获取
telegram_api_id=123456
telegram_api_hash=your_api_hash
# 从 @BotFather 获取
telegram_bot_token=your_bot_token
# 你的 Bot 用户名 (必需带 @，例如 @YourTellyBot)
telegram_bot_name=@YourBotName
# 管理员中心群组 ID (Bot 需加入该群组并通过 /chat_id 获取)
telegram_chat_id=-100xxxxxxxxxx
# 你的外网 HTTPS 访问地址 (用于开启 Telegram 核心设置面板，必需项)
# 例如: https://telly.yourdomain.com (结尾不要加斜杠)
telegram_webapp_url=https://your-public-domain.com

```

> [!IMPORTANT]
> 请通过反向代理（如 Nginx / NPM / Caddy）为 `telegram_webapp_url` 配置 **HTTPS** 证书，否则无法正常使用小程序功能。

## 🤖 小程序入口设置

在 `@BotFather` 中选择 `telegram_bot_name` 对应的机器人，进入 `Mini Apps` -> `Main App`（以及可选的 `Menu Button`），将 `URL` 填入 `telegram_webapp_url/webapp/`。

小程序是 `web/` 目录下的 Vue 3 + TypeScript 单页应用，跟随 Telegram 的浅色与深色主题：
* **个人中心 (`/webapp/`)**：维护公告、积分与签到摘要、媒体账号及服务器状态、可注册的媒体服务、兑换码入口。
* **账号详情 (`/webapp/account/<服务器 ID>`)**：登录信息、观看度与流量用量、续期与自动续期、流量包、激活码、字幕上传、重置密码与注销。
* **登录设备 (`/webapp/account/<服务器 ID>/devices`)**：查看正在使用账号的设备，并让其退出登录。
* **求片 (`/webapp/request/<服务器 ID>`、`/webapp/requests`)**：搜索并提交求片，登记「我也想看」，查看自己的求片进度。
* **片源报错 (`/webapp/issues`)**：提交片源问题并查看处理结果。
* **积分明细 (`/webapp/scores`)**：查看自己每次积分变动的原因。
* **榜单 (`/webapp/leaderboards`)**：积分、观看时长、签到与小游戏榜，仅群成员可见；对应功能关闭时不显示该榜单。
* **通知中心 (`/webapp/notifications`)**：近 30 天未能私聊送达的通知、提醒偏好，以及管理员的运维告警。
* **运营概览 (`/webapp/overview`)**：管理员查看账号、服务器、求片与报错的整体情况。
* **查找用户 (`/webapp/users`)**：管理员按昵称、`@用户名`、ID 或媒体账号名查找用户，也可按账号状态筛选。只能找到 Bot 记录过的用户。
* **系统设置 (`/webapp/settings`)**：管理员配置媒体服务器、账号与安全、运营、媒体处理、通知与运维。群组创建者始终是管理员：群组转让后，新创建者会在程序重启时自动获得权限，也可由现有管理员在「Bot 管理员」页面开启；原创建者的权限需要手动关闭。
* **用户卡片 (`/webapp/user/<用户 ID>`)**：管理员查看并管理单个用户，包括积分明细，以及停用、恢复和解锁媒体账号。
* **数独挑战 (`/webapp/sudoku`)**：群内限时小游戏。

旧版页面地址（如 `/webapp/miniapp.html`、`/webapp/settings.html`）会自动跳转到对应的新页面，已有的 BotFather 设置和历史消息中的按钮无需修改。

> [!TIP]
> 群组内使用 `/info` 打开用户详情卡片依赖 `Main App` 入口（`startapp` 参数跳转），请确保 `Main App` 已正确配置。

### 媒体服务器地址

在「系统设置 → 服务器 → 连接」中，Emby/Jellyfin 可以填写两个地址：

* **访问地址**：程序连接媒体服务器使用。在同一台机器或局域网时填写内网地址（如 `http://192.168.1.5:8096`），请求不经过反向代理，也不经过 `proxy` 设置的代理。
* **对外地址**：用户登录时使用，显示在小程序和注册、重置密码的消息中。留空则与访问地址相同。

更换访问地址的主机名后需要重新填写 API Key，只修改对外地址不需要。

> [!NOTE]
> 使用 Docker 部署时，`127.0.0.1` 指的是 TellyMeta 容器自身。请填写宿主机的局域网 IP；如果媒体服务器与 TellyMeta 在同一个 Docker 网络中，也可以填写容器名（如 `http://emby:8096`）。

### Nginx 配置

#### 1. 小程序与 Webhook 反向代理

将 `bot.example.com` 换成 `telegram_webapp_url` 中的域名，并填写证书路径。Telegram 只能打开 HTTPS 页面，且证书必须受信任，不能使用自签名证书。

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name bot.example.com;
    return 301 https://$server_name$request_uri;
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name bot.example.com;

    ssl_certificate     /etc/letsencrypt/live/bot.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bot.example.com/privkey.pem;

    # 与程序的上限一致，超过 4 MB 的请求由 Nginx 直接拒绝
    client_max_body_size 4m;

    location / {
        # Nginx 与 TellyMeta 在同一 Docker 网络内时，改为 http://tellymeta:5080
        proxy_pass http://127.0.0.1:5080;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # 只传递 Nginx 看到的真实地址，丢弃客户端自己填写的内容
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
    }
}
```

> [!NOTE]
> * 不要为该站点添加 `X-Frame-Options` 或限制 `frame-ancestors` 的响应头，否则网页版 Telegram 无法打开小程序。
> * 请使用独立的域名或子域名，不支持部署在子路径下。
> * Emby、Sonarr 等的 Webhook 使用小程序中复制的 HTTPS 地址即可，不需要额外配置。

修改后检查并重新加载：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

#### 2. 流媒体流量采集（可选）

在小程序的系统设置中开启「采集流量」后，Nginx 把 Emby / Jellyfin 的访问日志以 JSON 格式通过 UDP 发给 TellyMeta，用于统计每个账号的流量。

在 `http` 块中定义日志格式（例如保存为 `/etc/nginx/conf.d/tellymeta-log.conf`）：

```nginx
# 站点对应的服务器 ID（见小程序的服务器设置），填写 server_name 中的第一个域名
# 没有列出的站点按后台填写的访问地址和对外地址自动匹配
map $server_name $tellymeta_server_id {
    default "";
    # emby.example.com     1;
    # jellyfin.example.com 2;
}

log_format tellymeta escape=json
    '{"timestamp":"$time_iso8601",'
    '"server_id":"$tellymeta_server_id",'
    '"http_ip":"$remote_addr",'
    '"method":"$request_method",'
    '"url":"$request_uri",'
    '"status":$status,'
    '"body_bytes_sent":$body_bytes_sent,'
    '"host":"$server_name",'
    '"http_range":"$http_range",'
    '"http_user_agent":"$http_user_agent",'
    '"http_x_emby_token":"$http_x_emby_token",'
    '"http_x_mediabrowser_token":"$http_x_mediabrowser_token",'
    '"http_x_emby_device_id":"$http_x_emby_device_id",'
    '"http_x_mediabrowser_device_id":"$http_x_mediabrowser_device_id",'
    '"http_authorization":"$http_authorization",'
    '"http_x_emby_authorization":"$http_x_emby_authorization"}';
```

再在 Emby / Jellyfin 站点的 `server` 块中发送日志：

```nginx
access_log /var/log/nginx/access.log;
access_log syslog:server=127.0.0.1:5140,facility=local7,tag=tellymeta tellymeta;
```

* **保留第一行**：`server` 块中只要出现 `access_log`，就不再继承外层的设置，去掉第一行会导致该站点不再写入日志文件。
* **何时填写服务器 ID**：后台填写的访问地址和对外地址都不是这个域名时，无法自动匹配，需要在 `map` 中填写。
* **多台服务器共用一个域名**：在各自的 `location` 中用 `set $tellymeta_server_id 1;` 指定。
* **监听地址**：默认为 `0.0.0.0:5140`，可在小程序的「流量采集与配额」页面修改。程序不验证日志来源，用 Python 直接部署且 Nginx 在同一台机器时，请把监听地址改为 `127.0.0.1`。
* **Docker 部署**：监听地址保持 `0.0.0.0`，并在 `docker-compose.yaml` 中放开 `127.0.0.1:5140:5140/udp`。
* **日志内容**：其中包含用户的登录令牌，不要通过公网发送。

---

## 📝 指令手册

### 👤 用户指令
> 群组 `/help` 与指令可用性会随全局开关及积分细粒度子开关自动隐藏已禁用能力。

| 指令 | 描述 |
| :--- | :--- |
| `/start` | 启动机器人：若开启入群验证且未通过，发送图形验证码挑战；已通过则展示帮助信息 |
| `/checkin` | **每日签到**：获取签到与连签/幸运奖励（仅限群组内，随「签到积分」开关动态显示） |
| `/help` | 获取当前可用指令帮助信息（私聊使用） |
| `/chat_id` | 获取当前群组 ID：需在群组中使用 |

### 👮 管理员指令
> 大部分用户管控指令支持**回复**目标用户的消息执行。

| 指令 | 描述 |
| :--- | :--- |
| `/info` | 查看被回复用户的详细信息（私聊与群组支持打开小程序卡片，无 WebApp 地址时自动降级为文本展示） |
| `/warn` | 警告用户（独立累计警告次数；当「全局积分」与「警告扣分」子开关均开启时连带扣除积分） |
| `/kick` | 踢出群组并删除关联媒体账号 |
| `/ban` | 仅在群组中封禁用户 |
| `/del` | 仅删除用户的媒体账号 |
| `/change <分>` | 手动修改用户积分 (`+` 加分 / `-` 减分，需开启全局积分) |
| `/settle` | 手动触发活跃度积分结算（需开启全局积分） |
| `/bind <server_id> <notify\|request\|ops\|lifecycle>` | 在论坛群组的具体**话题 (Topic)** 内发送，将指定服务器的入库/下载通知、求片审核、运维告警或账号生命周期审计绑定到当前话题 |
| `/bind global <类别>` | 将全局通知路由绑定到当前话题，支持类别：`account_lifecycle`、`ops_alert`、`community_score`、`community_watch_time`、`community_verification`、`community_leave_audit`、`community_announcement`、`media_issue` |

---

## 🔔 统一通知路由与 Webhook

TellyMeta 已移除旧版 `templates/*.j2` Jinja2 模板，全面升级为基于 Python 3.15 `t-string`（`TelegramMessage`）双端自动转义渲染的**统一分层通知管线**：

* **全局通知路由矩阵**（系统设置弹窗内配置）：统一管控 8 类全局通知——**账号生命周期与管理审计**、**系统全局运维告警**、**每日发言积分结算榜单**、**每周观看时长榜**、**入群验证拒审审计**、**退群自动清理审计**、**维护公告**、**片源报错**（默认私聊全部管理员）。
* **单服独立「通知」页签**（默认关闭，不设全局总开关）：按服务器类型展示对应配置与可选事件勾选——
  * **Emby / Jellyfin**：媒体入库通知、媒体服运维告警，以及可覆盖全局设置的单服账号生命周期审计；
  * **Sonarr / Radarr**：订阅与下载动态（支持按需勾选抓取/重命名/删除等可选事件）、求片审核通知、服务运维告警；
  * **qBittorrent**：下载器与做种限流等运维告警。
* **投递目标与在线测试**：支持**关闭通知 / 主群 / 论坛话题 / 独立群组或频道 / 管理员私聊组** 5 种投递目标，支持高危故障自动抄送管理员私聊；管理员私聊默认发给全部管理员，也可为每条路由指定接收人，并提供在线「🧪 测试发送」校验通路。
* **求片审核私聊**：求片审核也可以发给指定的管理员。任意一位处理后，所有人收到的卡片都会同步为最新状态。
* **兜底与告警审计**：用户私聊不可达或失败时自动写入 **30 天站内收件箱**（小程序「通知中心」可随时查阅）；运维告警支持 **30 分钟同源冷却**与管理端近 30 天分页审计。
* **Webhook 接入**：各服务器的 Webhook 地址及鉴权请求头（`X-Webhook-Token` / `Authorization: Bearer`）均可在「小程序 -> 系统设置 -> 服务器详情」中一键复制。

## 🎯 TRaSH Guides 同步

在小程序「系统设置 → 服务器 → 选择 Sonarr/Radarr → 管理 → TRaSH Guides 同步」中使用：

1. 点击「下载推荐配置」。首次需要从 GitHub 下载约 25 MB，无法直连时在 `.env` 中设置 `proxy`。
2. 选择要同步的内容，没有选择的部分不会被修改：
   * **质量配置与评分**：为现有的质量配置指定一个推荐配置。可以增减格式、修改分数、调整启用的画质与升级条件，也可以只同步评分、保留服务器上的画质设置。
   * **文件大小限制**：对整台服务器生效，可以单独修改每种画质的数值。
   * **文件命名规则**：只影响之后新导入的文件，可以在推荐方案的基础上修改。
3. 点击「保存并查看改动」，核对后写入。

> **写入前请注意**：质量配置改变后，Sonarr/Radarr 可能会为已有影片重新下载评分更高的版本。「恢复到同步前」会还原配置，但不会撤回已经开始的下载。

* **自己的修改**：写入服务器的是“指南 + 在小程序中的修改”。改过的部分始终保留，不会被指南更新覆盖；没有改过的部分跟随指南。同步范围内的内容请在小程序中修改，直接在 Sonarr/Radarr 中改动的，下次写入时会被覆盖（写入前会列出）。
* **指南更新**：选择了同步内容后，每天 09:30 检查一次。所选内容有变化时，通过「系统全局运维告警」通知管理员，确认后才会写入。如果新版指南的数据结构有变化、当前程序无法识别，会继续使用原来的版本，并提醒管理员更新 TellyMeta；恢复后再通知一次。
* **指南增删内容**：新增的格式只有属于所选的推荐配置或已开启的分组时才会列入改动；被指南删除的格式评分归零，但不会从服务器上删除；所选的推荐配置被删除时保持现状，并提醒重新选择。
* **自己添加的格式**：名称与指南不同的格式及其评分不会被修改，除非开启「其他格式归零」；同名格式的内容会被替换，并在改动中标明。

推荐配置来自 [TRaSH-Guides/Guides](https://github.com/TRaSH-Guides/Guides)（MIT 许可），由程序在运行时下载，不包含在本仓库中。

---

## 🔌 上游 API 版本与模型维护

TellyMeta 对接的媒体服务器 REST API 模型（`models/radarr.py`、`models/sonarr.py`、`models/jellyfin.py`、`models/emby.py`）由 [scripts/generate_openapi_models.py](scripts/generate_openapi_models.py) 基于各服务官方 OpenAPI 文档按需裁剪并自动生成；各服务的 Webhook 回调模型则独立保存在 `models/*_webhook.py` 中手写维护。

### 当前适配的 API 版本

| 服务 | OpenAPI 标题 | 当前适配版本 | OpenAPI 规范 | 上游文档来源 |
| :--- | :--- | :--- | :--- | :--- |
| **Radarr** | `Radarr` | `3.0.0` (API v3) | `3.0.4` | [Radarr openapi.json](https://raw.githubusercontent.com/Radarr/Radarr/develop/src/Radarr.Api.V3/openapi.json) |
| **Sonarr** | `Sonarr` | `3.0.0` (API v3) | `3.0.1` | [Sonarr openapi.json](https://raw.githubusercontent.com/Sonarr/Sonarr/main/src/Sonarr.Api.V3/openapi.json) |
| **Jellyfin** | `Jellyfin API` | `12.4.0` (Stable) | `3.0.4` | [Jellyfin openapi-stable.json](https://api.jellyfin.org/openapi/jellyfin-openapi-stable.json) |
| **Emby** | `Emby Server REST API` | `4.10.2.0` | `3.0.1` | [Emby openapi_v3.json](https://raw.githubusercontent.com/MediaBrowser/Emby.SDK/refs/heads/master/Resources/OpenApi/openapi_v3.json) |

### 模型同步与自动化

* **自动同步 (GitHub Actions)**：仓库配置了 [.github/workflows/sync-openapi-models.yml](.github/workflows/sync-openapi-models.yml)，每周自动检测上游 OpenAPI 变更并创建更新 PR，也支持在 Actions 页面手动触发（可选全部或单个服务）。
* **本地手动更新**（需可用 `uvx` 或 `datamodel-codegen`）：
  ```bash
  # 使用内置官方 OpenAPI 地址一键更新指定服务模型
  uv run python -m scripts.generate_openapi_models radarr
  uv run python -m scripts.generate_openapi_models sonarr
  uv run python -m scripts.generate_openapi_models jellyfin
  uv run python -m scripts.generate_openapi_models emby
  ```

### 代码结构

依赖只能从上往下，下层不能导入上层：

| 目录 | 职责 |
|---|---|
| `main.py`、`bootstrap/` | 程序入口、启动与停止 |
| `bot/`、`routes/` | Telegram 指令与 HTTP 接口，只解析请求并调用服务 |
| `jobs/`、`workers/` | 定时任务与后台队列 |
| `services/` | 业务逻辑 |
| `clients/` | 访问 Emby、Jellyfin、Sonarr 等外部服务 |
| `repositories/` | 数据库查询 |
| `models/` | 数据表、接口模型与通知事件 |
| `core/` | 配置、数据库连接、加密、时间等基础设施 |

- 分层、循环导入与查询位置由 `tests/test_architecture.py` 自动检查；新建顶层目录时，需要在其中登记所属的层。
- 持久化的定时任务以 `模块:函数` 的形式存入数据库。移动或改名这些函数时，必须在原位置保留可导入的旧名称，否则升级后任务会被调度器删除。

### 开发依赖与代码检查

`pyproject.toml` 的 `[dependency-groups] dev` 中配置了 `ruff` 与 `pyright`（`uv sync` 默认安装，生产环境可通过 `--no-dev` 跳过）：

```bash
# 类型检查（已在 pyproject.toml 配置 venvPath，无需手动指定解释器）
uv run pyright

# 代码 Lint 与格式化
uv run ruff check .
uv run ruff format .
uv run ruff format --check .
```

---

## 🤝 贡献

欢迎提交 Pull Request 或 Issue 来改进这个项目！

## 📄 许可证

[MIT License](LICENSE)