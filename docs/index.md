---
layout: home

hero:
  name: TellyMeta
  text: Telegram 媒体库管理机器人
  tagline: 用一个 Bot 和小程序管理 Emby、Jellyfin、Sonarr、Radarr 与 qBittorrent
  image:
    src: /logo.svg
    alt: TellyMeta
  actions:
    - theme: brand
      text: 开始部署
      link: /guide/docker
    - theme: alt
      text: 功能介绍
      link: /guide/features
    - theme: alt
      text: GitHub
      link: https://github.com/Gladtbam/TellyMeta

features:
  - title: 求片与入库
    details: 用户在小程序中求片，管理员在 Telegram 中审核，入库后自动通知。
    link: /guide/features#求片与片源
  - title: 账号托管
    details: 注册、续期、到期停用和删除自动完成，重置密码与登录设备由用户自助处理。
    link: /guide/features#账号与续期
  - title: 积分、时长与流量
    details: 三套运营方式各自独立，可以任意组合，关闭的功能会自动隐藏。
    link: /guide/features#运营方式
  - title: 通知与告警
    details: 每类通知可以发到主群、话题、频道或指定管理员，告警消息可以直接处理。
    link: /usage/notifications
  - title: TRaSH Guides 同步
    details: 把推荐配置与自己的修改合并后写入 Sonarr 和 Radarr，写入前列出全部改动。
    link: /usage/trash-guides
  - title: 备份与安全
    details: 每日自动备份，密钥加密保存，怀疑服务器被入侵时可以一键停用全部账号。
    link: /ops/backup
---
