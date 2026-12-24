# Docker 部署

推荐使用 Docker 部署，镜像中已经包含小程序和全部依赖。开始前请准备：

* 一个能用 HTTPS 访问的域名，Telegram 只能打开 HTTPS 页面，见 [Nginx 反向代理](/guide/nginx)。
* 从 [my.telegram.org](https://my.telegram.org) 获取的 `api_id` 与 `api_hash`，以及从 `@BotFather` 获取的 Bot Token。

## 1. 创建 docker-compose.yaml

```yaml
services:
  tellymeta:
    image: ghcr.io/gladtbam/tellymeta:latest
    container_name: tellymeta
    restart: unless-stopped
    stop_grace_period: 30s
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

## 2. 创建 .env

在同一目录中创建 `.env`，按 [配置文件](/guide/configuration) 填写 Telegram 信息和小程序地址。

## 3. 启动

```bash
docker compose up -d
```

`docker compose ps` 显示 `healthy` 表示运行正常。数据库、Telegram 连接或定时任务停止工作时会变为 `unhealthy`，原因见日志：

```bash
docker compose logs -f
```

Docker 只标记状态，不会因此自动重启容器。Telegram 断线后 Bot 会自动重连，无需重启。

启动后请继续设置 [小程序入口](/guide/miniapp)，再在小程序中 [添加服务器](/usage/servers)。更新前请先阅读 [更新与回退](/ops/update)。

## 镜像标签

| 标签 | 内容 |
| :--- | :--- |
| `latest` | 同时支持 SQLite 与 PostgreSQL |
| `sqlite` | 仅支持 SQLite，体积更小 |
| `postgres` | 仅支持 PostgreSQL |
| `<日期>-<提交>` | 某一次发布的固定版本，例如 `20261222-b752756`；精简版带 `-sqlite` 或 `-postgres` 后缀 |

每种镜像保留最近 10 次发布，全部标签见 [镜像列表](https://github.com/Gladtbam/TellyMeta/pkgs/container/tellymeta)。

## 端口

端口默认只对本机开放。`5080` 是未加密的 HTTP 端口，请由 Nginx 提供 HTTPS 访问，不要直接暴露到公网。

* Emby、Sonarr 等在其他容器或机器上时，Webhook 请填写 Nginx 的 HTTPS 地址；与 TellyMeta 在同一 Docker 网络内也可以填写 `http://tellymeta:5080`。
* 必须让其他机器直接访问时，才把端口改为 `"5080:5080"`，并用防火墙限制来源。

> [!WARNING]
> Docker 发布的端口通常不受 `ufw` 规则限制，请在云服务器安全组或 `DOCKER-USER` 链中设置。

## 运行用户

`PUID` 与 `PGID` 应与媒体文件的所有者一致（可用 `id emby` 查看），否则无法合并 MKV、写入 NFO 与字幕。

* 启动时会自动把数据与日志目录中本程序文件的归属改为该用户，已有部署直接加上这两项再重建容器即可。`backup_copy_dir` 指定的目录需要自行授权。
* 需要额外的组权限时，使用 compose 的 `group_add`。
* 不设置 `PUID` 时仍以 root 运行，不建议。
