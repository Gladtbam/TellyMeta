# 配置文件

`.env` 保存启动时需要的设置，修改后需要重启程序。其他设置都在小程序的「系统设置」中修改。

## 必填

| 名称 | 说明 |
| :--- | :--- |
| `telegram_api_id`、`telegram_api_hash` | 从 [my.telegram.org](https://my.telegram.org) 获取 |
| `telegram_bot_token` | 从 `@BotFather` 获取 |
| `telegram_bot_name` | Bot 的用户名，必须带 `@`，例如 `@YourTellyBot` |
| `telegram_chat_id` | 主群的 ID，形如 `-100xxxxxxxxxx`。把 Bot 加入群组后，在群里发送 `/chat_id` 获取 |
| `telegram_webapp_url` | 小程序的 HTTPS 地址，例如 `https://telly.example.com`，结尾不要加斜杠 |

`telegram_webapp_url` 必须能用受信任的 HTTPS 证书访问，否则无法打开小程序，设置方法见 [Nginx 反向代理](/guide/nginx)。

## 可选

| 名称 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `encryption_key` | 空 | **建议设置**。用来加密数据库中的 API Key 与 Webhook Token，见 [密钥加密](/ops/encryption) |
| `backup_copy_dir` | 空 | 每次备份额外复制到的目录，应位于另一块磁盘，见 [备份与恢复](/ops/backup) |
| `database_url` | 空 | 留空时使用数据目录中的 SQLite，使用 PostgreSQL 时填写连接地址，见 [数据库](/ops/storage#数据库) |
| `data_dir`、`log_dir` | 空 | 数据与日志目录，留空时使用 [系统标准路径](/ops/storage#默认路径) |
| `proxy` | 空 | 访问 Telegram 等外部服务使用的代理，支持 `socks5://` 与 `http://` |
| `listen_host` | `0.0.0.0` | 监听地址。用 Python 直接部署且 Nginx 在同一台机器时，建议改为 `127.0.0.1`；Docker 部署不要修改 |
| `port` | `5080` | 监听端口 |
| `timezone` | `Asia/Shanghai` | 定时任务、日期边界、日志与通知使用的时区 |
| `log_level` | `INFO` | 日志级别，可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`。默认只记录关键操作、警告和错误；排查问题时改为 `DEBUG`，可看到定时任务、网页访问和各步骤的细节 |

## 示例

```ini
# --- Telegram（必填）---
telegram_api_id=123456
telegram_api_hash=your_api_hash
telegram_bot_token=your_bot_token
telegram_bot_name=@YourBotName
telegram_chat_id=-100xxxxxxxxxx
telegram_webapp_url=https://telly.example.com

# --- 建议设置 ---
# 生成方法: openssl rand -base64 32 | tr '+/' '-_'
encryption_key=
# backup_copy_dir=/backup

# --- 按需设置 ---
timezone=Asia/Shanghai
log_level=INFO
port=5080
# listen_host=127.0.0.1
# proxy=socks5://user:password@host:port
# data_dir=/var/lib/tellymeta
# log_dir=/var/log/tellymeta
# database_url=postgresql+asyncpg://user:password@localhost:5432/tellymeta
```
