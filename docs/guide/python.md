# Python 直接部署

适合开发者，或习惯把程序直接装在系统中的用户。需要：

* Python 3.15
* [uv](https://github.com/astral-sh/uv)（推荐）或 pip
* Node.js 22.12 或更高版本，用于构建小程序

## 1. 下载代码

```bash
git clone https://github.com/Gladtbam/TellyMeta.git
cd TellyMeta
```

## 2. 安装依赖

数据库驱动是可选依赖，需要用 `--extra` 指定，直接运行 `uv sync` 会因缺少驱动无法启动。

::: code-group

```bash [uv]
# 仅使用 SQLite
uv sync --no-dev --extra sqlite

# 仅使用 PostgreSQL（附带 aiosqlite，用于生成备份文件）
uv sync --no-dev --extra postgres

# 同时安装两种驱动，在两种数据库之间迁移时需要
uv sync --no-dev --all-extras
```

```bash [pip]
# 按需选择 [sqlite]、[postgres] 或 [sqlite,postgres]
pip install ".[sqlite]"
```

:::

`--no-dev` 表示不安装 `ruff`、`pyright` 等开发工具，参与开发时去掉即可。

## 3. 配置

复制示例文件，再按 [配置文件](/guide/configuration) 填写：

```bash
cp .env.example .env
```

程序默认监听所有网卡。Nginx 在同一台机器时，请设置 `listen_host=127.0.0.1`，否则用防火墙禁止外部访问 `5080` 与 `5140/udp`。

## 4. 构建小程序

首次部署和每次更新代码后都要执行。未构建时小程序会显示“尚未构建”的提示，Bot 的其他功能不受影响。

```bash
cd web
npm ci
npm run build
cd ..
```

## 5. 运行

::: code-group

```bash [uv]
uv run main.py
```

```bash [pip]
# 确保在虚拟环境中
python main.py
```

:::

启动后请继续设置 [小程序入口](/guide/miniapp)。需要长期运行时，建议使用下面的 systemd 服务。

## systemd 服务

以下以安装在 `/opt/TellyMeta`、使用 `emby` 用户运行为例。

### 准备运行环境

uv 默认把 Python 装在当前用户的主目录中，服务用户可能无权读取，因此改装到公共目录。如果已有 `.venv`，请先删除再执行。

```bash
cd /opt/TellyMeta
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev --extra sqlite
sudo chown root:emby .env && sudo chmod 640 .env
```

### 设置数据目录

全新部署时在 `.env` 中填写以下几项，目录由 systemd 自动创建。

```ini
data_dir = '/var/lib/tellymeta'
log_dir = '/var/log/tellymeta'
# Nginx 在同一台机器时，只允许本机访问
listen_host = '127.0.0.1'
```

> [!WARNING]
> 已有部署不要直接修改 `data_dir`，否则程序会使用新目录中的空数据库。请保持原来的设置，或先停止服务，把原目录中的全部文件移动到新目录后再修改。

### 创建服务

将 `User` 与 `Group` 改为 Emby / Jellyfin 的服务用户，程序才能读写媒体文件。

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

### 查看状态与日志

```bash
systemctl status tellymeta
journalctl -u tellymeta -f
curl -fsS http://127.0.0.1:5080/healthz
```

### 执行维护命令

需要以服务用户的身份运行，例如立即备份：

```bash
cd /opt/TellyMeta && sudo -u emby .venv/bin/python -m scripts.backup_db
```

更新版本见 [更新与回退](/ops/update#systemd)。
