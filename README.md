<p align="center">
  <img src="docs/public/logo.svg" width="160" alt="">
</p>

<h1 align="center">TellyMeta</h1>

<p align="center">
  用一个 Telegram Bot 和小程序管理 Emby、Jellyfin、Sonarr、Radarr 与 qBittorrent
</p>

<p align="center">
  <a href="https://gladtbam.github.io/TellyMeta/"><strong>📖 完整文档</strong></a>
</p>

## 功能

* **求片**：用户在小程序中求片，管理员在 Telegram 中审核，入库后自动通知
* **账号托管**：注册、续期、到期停用与删除自动完成，用户可以自助重置密码、管理登录设备
* **三种运营方式**：积分、播放时长与流量配额各自独立，可以任意组合
* **社区互动**：榜单、聊天掉落小游戏、积分红包、抽奖与盲盒
* **媒体处理**：元数据翻译、NFO 生成、MKV 字幕清理与 TRaSH Guides 配置同步
* **通知与告警**：每类通知可以发到主群、话题、频道或指定管理员
* **备份与安全**：每日自动备份、密钥加密保存、一键停用全部账号

全部功能见[功能介绍](https://gladtbam.github.io/TellyMeta/guide/features)。

## 快速开始

1. 创建 `docker-compose.yaml`：

   ```yaml
   services:
     tellymeta:
       image: ghcr.io/gladtbam/tellymeta:latest
       container_name: tellymeta
       restart: unless-stopped
       stop_grace_period: 30s
       ports:
         - "127.0.0.1:5080:5080" # 仅允许本机访问，由 Nginx 对外提供 HTTPS
       volumes:
         - ./data:/var/lib/tellymeta
         - ./logs:/var/log/tellymeta
       environment:
         - TZ=Asia/Shanghai
         - PUID=1000 # 与媒体文件的所有者一致
         - PGID=1000
       env_file:
         - .env
   ```

2. 下载 [.env.example](.env.example) 保存为 `.env`，按[配置文件](https://gladtbam.github.io/TellyMeta/guide/configuration)填写。
3. 执行 `docker compose up -d`。
4. 设置 [HTTPS 反向代理](https://gladtbam.github.io/TellyMeta/guide/nginx)和[小程序入口](https://gladtbam.github.io/TellyMeta/guide/miniapp)。

> [!IMPORTANT]
> 更新前请先停止服务并备份 `data` 目录。新版本可能会升级数据库，退回旧版本时需要连同备份一起恢复，见[更新与回退](https://gladtbam.github.io/TellyMeta/ops/update)。

## 文档

| 部署 | 使用 | 运维与开发 |
| :--- | :--- | :--- |
| [Docker 部署](https://gladtbam.github.io/TellyMeta/guide/docker) | [服务器设置](https://gladtbam.github.io/TellyMeta/usage/servers) | [更新与回退](https://gladtbam.github.io/TellyMeta/ops/update) |
| [Python 直接部署](https://gladtbam.github.io/TellyMeta/guide/python) | [指令手册](https://gladtbam.github.io/TellyMeta/usage/commands) | [备份与恢复](https://gladtbam.github.io/TellyMeta/ops/backup) |
| [配置文件](https://gladtbam.github.io/TellyMeta/guide/configuration) | [通知与告警](https://gladtbam.github.io/TellyMeta/usage/notifications) | [密钥加密](https://gladtbam.github.io/TellyMeta/ops/encryption) |
| [Nginx 反向代理](https://gladtbam.github.io/TellyMeta/guide/nginx) | [流量采集](https://gladtbam.github.io/TellyMeta/usage/traffic) | [开发与测试](https://gladtbam.github.io/TellyMeta/dev/) |

文档源码在 [docs](docs) 目录中。

## 许可证与商标

代码与文档以 [MIT License](LICENSE) 发布。

TellyMeta 是独立的第三方项目，与 Emby、Jellyfin 等软件的官方没有隶属关系，也没有得到它们的认可。小程序中的 Emby 与 Jellyfin 图标仅用于标明服务器类型，归各自权利人所有，不适用 MIT License；其中 Jellyfin 图标以 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) 授权，颜色与底色有改动。来源与详情见[商标与许可](https://gladtbam.github.io/TellyMeta/dev/notices)。
