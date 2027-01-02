# 中文影视配置

给电视剧和电影用的一小套 Sonarr/Radarr 自定义格式，配合 [TRaSH Guides](https://trash-guides.info) 的官方质量配置使用。它由 TellyMeta 维护，**不是 TRaSH Guides 的官方内容**。文件在仓库的 [`guides/tv-movie-zh`](https://github.com/Gladtbam/TellyMeta/tree/master/guides/tv-movie-zh)。动漫请用 [中文动漫配置](/usage/anime-zh)。

官方配置面向英文用户，对中文用户有三个问题：

* Radarr 的 `LQ` 屏蔽了 CHD、WiKi、FRDS、MTeam、beAst 和 HDS，`LQ (Release Title)` 屏蔽了 HHWEB 的大部分 WEB 版。
* 不认识大多数中文组，它们得不到加分，排在欧美组后面。
* 1080p 的 H.265 全部屏蔽，而国内的 WEB 版常用这种编码。

> [!IMPORTANT]
> **不能保证有中文字幕。** 中文组用的是欧美式命名，标题里几乎不写字幕，只能优先选择通常带中文字幕的组。缺字幕时可以用 [Bazarr](https://www.bazarr.media) 补。

## 分数

官方配置里，欧美组的 1080p 版本通常在 1600～1860 分。中文组的分数比它略高，所以同一画质下会先下载中文组的版本。更看重欧美组的画质时，把四个中文组的分数改成 1000 左右。

| 自定义格式 | 分数 | 说明 |
| :--- | ---: | :--- |
| 中文 WEB 组 T1 | +2000 | |
| 中文 WEB 组 T2 | +1900 | |
| 中文蓝光组 T1 | +2000 | |
| 中文蓝光组 T2 | +1900 | |
| 盗转改名组 | -10000 | 搬运别人的资源再改名发布 |
| LQ（不含中文组） | -10000 | 仅 Radarr，代替官方的 `LQ` |
| LQ 标题（不含中文组） | -10000 | 仅 Radarr，代替官方的 `LQ (Release Title)` |

另外要改三个官方格式的分数：

| 官方格式 | 原来 | 改成 | 作用 |
| :--- | ---: | ---: | :--- |
| `x265 (HD)` | -10000 | -200 | 同一档里优先 H.264。官方最低要求 0 分，没有加分的 H.265 仍然不会下载 |
| `LQ`（仅 Radarr） | -10000 | 0 | 由上表的格式代替 |
| `LQ (Release Title)`（仅 Radarr） | -10000 | 0 | 同上 |

## 导入

### Recyclarr

先把本仓库下载到 Recyclarr 能读到的位置，已经为动漫配置下载过的不用重复：

```bash
git clone --depth 1 https://github.com/Gladtbam/TellyMeta.git /config/tellymeta
```

在 `settings.yml` 中添加这份配置，它会与官方指南同时可用：

```yaml
resource_providers:
  - name: tv-movie-zh
    type: trash-guides
    path: /config/tellymeta/guides/tv-movie-zh
```

再在 `recyclarr.yml` 中选用：

```yaml
sonarr:
  tv:
    base_url: http://sonarr:8989
    api_key: 你的密钥
    quality_definition:
      type: series
      qualities: # 国内的 WEB 版体积小，官方下限会拒绝一部分
        - name: WEBDL-1080p
          min: 3
        - name: WEBRip-1080p
          min: 3
    quality_profiles:
      - trash_id: 72dae194fc92bf828f32cde7744e51a1 # 官方 WEB-1080p
    custom_formats:
      - trash_ids:
          - tv-movie-zh-sonarr-cf-web-tier-01 # 中文 WEB 组 T1
          - tv-movie-zh-sonarr-cf-web-tier-02 # 中文 WEB 组 T2
          - tv-movie-zh-sonarr-cf-bd-tier-01 # 中文蓝光组 T1
          - tv-movie-zh-sonarr-cf-bd-tier-02 # 中文蓝光组 T2
          - tv-movie-zh-sonarr-cf-repost # 盗转改名组
        assign_scores_to:
          - trash_id: 72dae194fc92bf828f32cde7744e51a1
      - trash_ids:
          - 47435ece6b99a0b477caf360e79ba0bb # 官方 x265 (HD)
        assign_scores_to:
          - trash_id: 72dae194fc92bf828f32cde7744e51a1
            score: -200

radarr:
  movie:
    base_url: http://radarr:7878
    api_key: 你的密钥
    quality_definition:
      type: movie
      qualities:
        - name: WEBDL-1080p
          min: 3
        - name: WEBRip-1080p
          min: 3
    quality_profiles:
      - trash_id: d1d67249d3890e49bc12e275d989a7e9 # 官方 HD Bluray + WEB
    custom_formats:
      - trash_ids:
          - tv-movie-zh-radarr-cf-web-tier-01 # 中文 WEB 组 T1
          - tv-movie-zh-radarr-cf-web-tier-02 # 中文 WEB 组 T2
          - tv-movie-zh-radarr-cf-bd-tier-01 # 中文蓝光组 T1
          - tv-movie-zh-radarr-cf-bd-tier-02 # 中文蓝光组 T2
          - tv-movie-zh-radarr-cf-repost # 盗转改名组
          - tv-movie-zh-radarr-cf-lq # LQ（不含中文组）
          - tv-movie-zh-radarr-cf-lq-title # LQ 标题（不含中文组）
        assign_scores_to:
          - trash_id: d1d67249d3890e49bc12e275d989a7e9
      - trash_ids:
          - dc98083864ea246d05a42df0d05f81cc # 官方 x265 (HD)
        assign_scores_to:
          - trash_id: d1d67249d3890e49bc12e275d989a7e9
            score: -200
      - trash_ids:
          - 90a6f9a284dff5103f6346090e6280c8 # 官方 LQ
          - e204b80c87be9497a8a6eaff48f72905 # 官方 LQ (Release Title)
        assign_scores_to:
          - trash_id: d1d67249d3890e49bc12e275d989a7e9
            score: 0
```

### TellyMeta 同步页与手动导入

同步页只读取官方指南，所以官方部分在同步页选，中文部分手动导入：

1. 在同步页给质量配置选 `WEB-1080p`（Sonarr）或 `HD Bluray + WEB`（Radarr），按上面第二张表改好官方格式的分数，再写入。
2. 同步了「文件大小限制」的，把 `WEBDL-1080p` 和 `WEBRip-1080p` 的最小值改成 3。
3. 在 Sonarr/Radarr 的「设置 → 自定义格式」中新建，点击「导入」，粘贴 `docs/json/sonarr/cf`（Radarr 用 `docs/json/radarr/cf`）中每个文件的内容。
4. 在质量配置中按上面第一张表填写分数。

之后在同步页写入时不会改动这些格式，除非开启了「不在上面的格式」里的「全部改为 0 分」。

## 收录的组

可靠的公开评价比动漫圈少得多，所以只粗分两档。评价是网友的主观看法，会过时，也不代表 TellyMeta 的立场。

| 级别 | 组名 | 依据 |
| :--- | :--- | :--- |
| WEB T1 | `HHWEB`、`ADWeb` | [PTT] 认为资源最多、品质稳定；[规则分享] 列为优先 |
| WEB T1 | `CHDWEB` | [PTT] 认为实力与前两组相近 |
| WEB T2 | `HDSWEB` | [PTT] 认为不如以上三组，有的是硬字幕片源剪掉广告 |
| WEB T2 | `QHstudIo` | [规则分享] 列为候补；[PTT] 有人怀疑 60fps 版本是补帧 |
| WEB T2 | `UBWEB`、`OurTV`、`CMCTV` | [规则分享] 列为候补 |
| WEB T2 | `PTerWEB`、`MWeb`、`TJUPT`、`FROGWeb`、`LeagueWEB`、`DBTV`、`ZmWeb`、`YingWEB`、`AilMWeb`、`HDCTV` | 只在 [规则分享] 的白名单里，没有找到具体评价 |
| 蓝光 T1 | `PTer` | TRaSH Guides 列为最高档，两边的分数会相加 |
| 蓝光 T1 | `WiKi` | [PTT] 有人长期收藏，也指出画面边缘会裁掉 2 像素；国外站点和 TRaSH Guides 列为低质量 |
| 蓝光 T1 | `FRDS` | [PTT] 的同片对比中体积小、没有裁切；TRaSH Guides 列为低质量 |
| 蓝光 T2 | `beAst` | 同一对比中有轻微裁切和变形；国外站点和 TRaSH Guides 列为低质量 |
| 蓝光 T2 | `CMCT` | 同一对比中 H.264 版体积最小，画质排在最后 |
| 蓝光 T2 | `CHD`、`CHDBits`、`HDS`、`HDChina`、`MTeam` | 国外站点或 TRaSH Guides 列为低质量 |
| 蓝光 T2 | `ADE`、`BeiTai`、`UBits` | 只在 [规则分享] 的名单里，没有找到具体评价 |
| 盗转改名组 | `DreamHD`、`BlackTV`、`SeeHD`、`Mp4Ba`、`MOMOWEB` 等 33 个 | [青蛙站黑名单] |

人人影视、字幕侠等美剧字幕组没有收录：收集到的标题里没有它们 2025 年以后的发布。

[PTT]: https://www.ptt.cc/bbs/P2PSoftWare/M.1728119437.A.302.html
[规则分享]: https://hi.keba.host/archives/MOVIEPILOT-Rules
[青蛙站黑名单]: https://wiki.qingwapt.org/docs/rules/content-rules/blacklist

## 已知限制

* **拼音片名常常对不上。** 有些国产片的标题只写拼音，Radarr 找不到对应的电影，要用「交互式搜索」手动选择。
* **组名不在末尾时认不出**，例如 `x264 - CHD`，或组名后面还跟着其他文字。
* **替换版 `LQ` 不会自动更新。** 它取自 2027 年 1 月 2 日的官方版本，之后官方新增的低质量组需要手动补上。

## 测试结果

用 Sonarr（`47a6448`）和 Radarr（`c4f4aa6`）的官方代码给收集到的真实标题打分，只统计画质符合配置的：

| | 中文组标题 | 官方配置接受 | 加上这套后接受 |
| :--- | ---: | ---: | ---: |
| Sonarr `WEB-1080p` | 234 | 206 | 232 |
| Radarr `HD Bluray + WEB` | 1247 | 687 | 1243 |

仍被拒绝的是 AV1、3D，以及标着其他语言的版本。这里只测试了评分，还没有用 Recyclarr 实际导入过。
