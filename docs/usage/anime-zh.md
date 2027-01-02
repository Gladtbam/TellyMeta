# 中文动漫配置

一套面向中文用户的 Sonarr/Radarr 动漫配置，由 TellyMeta 维护，**不是 TRaSH Guides 的官方内容**。它沿用 [TRaSH Guides](https://trash-guides.info) 的文件格式，方便用现成的工具导入。文件在仓库的 [`guides/anime-zh`](https://github.com/Gladtbam/TellyMeta/tree/master/guides/anime-zh)。

TRaSH Guides 的动漫配置面向英文用户，对中文用户有三个问题：

* 没有中文字幕的概念，会优先下载只有英文字幕的版本。
* 把 LoliHouse 列为低质量，把 Lilith-Raws、NC-Raws、Moozzi2 等列为生肉，全部屏蔽。
* 没有收录中文字幕组。

> [!IMPORTANT]
> TellyMeta 的「TRaSH Guides 同步」目前只读取官方指南，还不能直接选用这套配置。请按下面的方法导入。

## 选择配置

| 质量配置 | 适合 | 取舍 |
| :--- | :--- | :--- |
| `[动漫] 简体中文 1080p` | 追番和日常观看，看简体 | 必须有中文字幕；没有简体时先用繁体，以后再替换 |
| `[動漫] 繁體中文 1080p` | 追番和日常观看，看繁体 | 同上，简繁相反 |
| `[动漫] 蓝光收藏 1080p` | 收藏画质，自己配字幕 | 不要求字幕，蓝光始终优先于 WEB |

简体和繁体配置依次看：**语言 → 是否蓝光 → 字幕组与压制组**。它们把蓝光和 WEB 放在同一档，由评分决定，避免带字幕的 WebRip 被没有字幕的 BDRip 替换掉。

## 导入

### Recyclarr

先把本仓库下载到 Recyclarr 能读到的位置：

```bash
git clone --depth 1 https://github.com/Gladtbam/TellyMeta.git /config/tellymeta
```

在 `settings.yml` 中添加这份配置，它会与官方指南同时可用：

```yaml
resource_providers:
  - name: anime-zh
    type: trash-guides
    path: /config/tellymeta/guides/anime-zh
```

再在 `recyclarr.yml` 中选用。`trash_id` 是 Recyclarr 规定的字段名，这里填的是本项目自己的 ID，都以 `anime-zh-` 开头。换成繁体或蓝光配置时，把结尾的 `zh-hans` 改成 `zh-hant` 或 `zh-bd`：

```yaml
sonarr:
  anime:
    base_url: http://sonarr:8989
    api_key: 你的密钥
    quality_definition:
      type: anime-zh
    quality_profiles:
      - trash_id: anime-zh-sonarr-profile-zh-hans # [动漫] 简体中文 1080p
    media_naming:
      series: zh
      season: zh
      episodes:
        rename: true
        standard: zh
        daily: zh
        anime: zh

radarr:
  anime:
    base_url: http://radarr:7878
    api_key: 你的密钥
    quality_definition:
      type: anime-zh
    quality_profiles:
      - trash_id: anime-zh-radarr-profile-zh-hans # [动漫] 简体中文 1080p
    media_naming:
      folder: zh
      movie:
        rename: true
        standard: zh
```

> [!WARNING]
> 文件大小和命名对整台服务器生效。Sonarr/Radarr 里还有其他影视时，去掉 `quality_definition` 和 `media_naming`，写法见 [与 TRaSH Guides 合用](#与-trash-guides-合用)。

### 手动导入

1. 在「设置 → 自定义格式」中新建，点击「导入」，粘贴 `docs/json/sonarr/cf`（Radarr 用 `docs/json/radarr/cf`）中每个文件的内容。
2. 在「设置 → 配置」中新建质量配置：
   * 简体、繁体：把蓝光 1080p（含 Remux）、WEB 1080p、HDTV-1080p 和 **WEBRip-480p** 合并成一组，放在最上面，下面依次是 720p 和标清。
   * 蓝光：蓝光 1080p 一组在最上面，WEB 1080p、HDTV-1080p 和 WEBRip-480p 一组在其次。
   * 最低自定义格式分数填 `-1000`，升级截止分数填 `10000`。
   * Radarr 的语言选「任意」。选「原始语言」会拒绝标着中文字幕的日本电影。
3. 按下表填写分数。

> [!NOTE]
> WEBRip-480p 不能漏。北宇治字幕组等不在标题里写分辨率，Sonarr 会把它们当成 480p；真正写明 480p 的 WebRip 由「标清 WebRip」屏蔽。

## 与 TRaSH Guides 合用

可以合用，有两种方法。两边的自定义格式和质量配置没有重名或重复的 ID。

| 方法 | 适合 |
| :--- | :--- |
| [各用各的质量配置](#各用各的质量配置) | 服务器里还有欧美剧等其他影视；动漫只要中文版 |
| [放进同一个质量配置](#放进同一个质量配置) | 动漫优先中文版，没有中文版时先看官方推荐组的版本 |

不论哪种方法，**文件大小和命名都只能选一套**：命名对整台服务器生效，文件大小在 Sonarr v4 和 Radarr 上也是如此。还有其他影视时，建议都用官方的。

### 各用各的质量配置

不同的剧集各选各的，例如欧美剧用官方的 `WEB-1080p`，动漫用这里的 `[动漫] 简体中文 1080p`。分数按质量配置分开计算，互不影响。

使用 Recyclarr 时，`settings.yml` 仍按上面的方法添加，再在 `recyclarr.yml` 中同时列出两个配置：

```yaml
sonarr:
  main:
    base_url: http://sonarr:8989
    api_key: 你的密钥
    quality_definition:
      type: series # 官方的文件大小
    quality_profiles:
      - trash_id: 72dae194fc92bf828f32cde7744e51a1 # 官方 WEB-1080p
      - trash_id: anime-zh-sonarr-profile-zh-hans # [动漫] 简体中文 1080p
```

其他官方配置的 ID 用 `recyclarr list quality-profiles sonarr` 查看，Radarr 把 `sonarr` 换成 `radarr`。

用 TellyMeta 同步官方指南时，不要给这里的质量配置选官方的推荐配置，否则官方的分数会写进去。同步到其他质量配置没有影响。

### 放进同一个质量配置

以这里的简体或繁体配置为底，只加入官方的动漫组分级 `Anime BD Tier` 和 `Anime Web Tier`，再改两个分数：

| 设置 | 原来 | 改成 | 作用 |
| :--- | ---: | ---: | :--- |
| 无中文字幕 | -10000 | -3000 | 不再屏蔽，但始终排在中文版后面 |
| 最低自定义格式分数 | -1000 | -2900 | 没有中文字幕的 WEB 版，只接受官方分级里的组和 LoliHouse |

没有中文版时会先下载官方推荐组的版本，中文版出来后再替换，所以同一集可能下载两次。

**使用 Recyclarr**：`settings.yml` 仍按上面的方法添加。繁体把 `zh-hans` 都改成 `zh-hant`。

```yaml
sonarr:
  main:
    base_url: http://sonarr:8989
    api_key: 你的密钥
    quality_profiles:
      - trash_id: anime-zh-sonarr-profile-zh-hans # [动漫] 简体中文 1080p
        min_format_score: -2900 # 原来是 -1000
    custom_formats:
      - trash_ids:
          - anime-zh-sonarr-cf-no-chinese-sub # 无中文字幕，原来是 -10000 分
        assign_scores_to:
          - trash_id: anime-zh-sonarr-profile-zh-hans
            score: -3000
      - trash_ids: # 使用官方分数，100～1400 分
          - 949c16fe0a8147f50ba82cc2df9411c9 # Anime BD Tier 01
          - ed7f1e315e000aef424a58517fa48727 # Anime BD Tier 02
          - 096e406c92baa713da4a72d88030b815 # Anime BD Tier 03
          - 30feba9da3030c5ed1e0f7d610bcadc4 # Anime BD Tier 04
          - 545a76b14ddc349b8b185a6344e28b04 # Anime BD Tier 05
          - 25d2afecab632b1582eaf03b63055f72 # Anime BD Tier 06
          - 0329044e3d9137b08502a9f84a7e58db # Anime BD Tier 07
          - c81bbfb47fed3d5a3ad027d077f889de # Anime BD Tier 08
          - e0014372773c8f0e1bef8824f00c7dc4 # Anime Web Tier 01
          - 19180499de5ef2b84b6ec59aae444696 # Anime Web Tier 02
          - c27f2ae6a4e82373b0f1da094e2489ad # Anime Web Tier 03
          - 4fd5528a3a8024e6b49f9c67053ea5f3 # Anime Web Tier 04
          - 29c2a13d091144f63307e4a8ce963a39 # Anime Web Tier 05
          - dc262f88d74c651b12e9d90b39f6c753 # Anime Web Tier 06
        assign_scores_to:
          - trash_id: anime-zh-sonarr-profile-zh-hans
```

<details>
<summary>Radarr 的写法（官方 ID 与 Sonarr 不同）</summary>

```yaml
radarr:
  main:
    base_url: http://radarr:7878
    api_key: 你的密钥
    quality_profiles:
      - trash_id: anime-zh-radarr-profile-zh-hans # [动漫] 简体中文 1080p
        min_format_score: -2900 # 原来是 -1000
    custom_formats:
      - trash_ids:
          - anime-zh-radarr-cf-no-chinese-sub # 无中文字幕，原来是 -10000 分
        assign_scores_to:
          - trash_id: anime-zh-radarr-profile-zh-hans
            score: -3000
      - trash_ids: # 使用官方分数，100～1400 分
          - fb3ccc5d5cc8f77c9055d4cb4561dded # Anime BD Tier 01
          - 66926c8fa9312bc74ab71bf69aae4f4a # Anime BD Tier 02
          - fa857662bad28d5ff21a6e611869a0ff # Anime BD Tier 03
          - f262f1299d99b1a2263375e8fa2ddbb3 # Anime BD Tier 04
          - ca864ed93c7b431150cc6748dc34875d # Anime BD Tier 05
          - 9dce189b960fddf47891b7484ee886ca # Anime BD Tier 06
          - 1ef101b3a82646b40e0cab7fc92cd896 # Anime BD Tier 07
          - 6115ccd6640b978234cc47f2c1f2cadc # Anime BD Tier 08
          - 8167cffba4febfb9a6988ef24f274e7e # Anime Web Tier 01
          - 8526c54e36b4962d340fce52ef030e76 # Anime Web Tier 02
          - de41e72708d2c856fa261094c85e965d # Anime Web Tier 03
          - 9edaeee9ea3bcd585da9b7c0ac3fc54f # Anime Web Tier 04
          - 22d953bbe897857b517928f3652b8dd3 # Anime Web Tier 05
          - a786fbc0eae05afe3bb51aee3c83a9d4 # Anime Web Tier 06
        assign_scores_to:
          - trash_id: anime-zh-radarr-profile-zh-hans
```

</details>

**使用 TellyMeta 同步页**：先按上面的方法导入这里的质量配置，然后：

1. 在同步页点开它，选择「不用推荐配置，自己挑格式」，分数标准保持默认。
2. 展开「发布组 · 动画」，只勾选 `Anime BD Tier 01`～`08` 和 `Anime Web Tier 01`～`06`，再写入。不要点「全选」，同组还有 `Anime LQ Groups` 和 `Anime Raws`。
3. 到 Sonarr/Radarr 的质量配置中，按上表修改「无中文字幕」和最低分。

> [!WARNING]
> 官方的 `Anime LQ Groups`、`Anime Raws`、`Dubs Only` 和 `VOSTFR` 都是 -10000 分，不要按原分数加进来。用 7766 条真实标题测试，简体配置原本接受 5216 条，加入后有 515 条被屏蔽：504 条是 LoliHouse，另外 11 条被 `Dubs Only` 屏蔽，其中有标着「Japanese Dub」的日语原声版。

还要注意：

* **不要反过来以官方配置为底。** 官方 `WEB-1080p` 默认带的 `Language: Not Original` 和 `x265 (HD)` 会屏蔽约六成中文版；官方的动漫配置要求至少 100 分，上述标题中只有 15 条达到。
* **欧美剧不要用合并后的配置。** 它们大多没有中文字幕，会被扣 3000 分，仍应选用官方的配置。
* **可能下载到没有字幕的蓝光**，例如 VCB-Studio 单独发布的。不能接受时，保留原来的两个分数，改用上一种方法。

用 Sonarr 和 Radarr 的官方代码测试了上述标题和 942 条英文圈标题：原来能下载的中文版一条没少，并且都排在没有中文字幕的版本前面。

## 分数

分数相加，低于 -1000 就不会下载，所以 -10000 等于屏蔽。

<!-- 以下表格由 scripts/build_anime_zh_guide.py 生成 -->

| 自定义格式 | 简体 | 繁體 | 蓝光 | 说明 |
| :--- | ---: | ---: | ---: | :--- |
| 字幕组 T1 | +300 | +300 | +100 | 分级见组名页，下同 |
| 字幕组 T2 | +200 | +200 | +60 |  |
| 字幕组 T3 | +100 | +100 | +30 |  |
| 字幕组 有争议 | -50 | -50 | -20 | 只轻微降分，不屏蔽 |
| WEB 压制 LoliHouse | +200 | +200 | +60 | 与字幕组合作时两项相加 |
| 官方字幕搬运 | +50 | +50 | 0 | ANi、天月、Nix-Raws 等，更新快 |
| 蓝光片源 | +300 | +300 | 0 | 蓝光配置靠画质排序，不需要加分 |
| 蓝光压制 T1 | +200 | +200 | +1000 |  |
| 蓝光压制 T2 | +150 | +150 | +700 |  |
| 蓝光压制 T3 | +100 | +100 | +400 |  |
| 蓝光压制 小体积 | +50 | +50 | +100 | 7³ACG |
| 蓝光压制 不推荐 | -350 | -350 | -300 | DBD-Raws |
| 简体字幕 | +350 | 0 | +50 | 含简繁双轨 |
| 繁体字幕 | 0 | +350 | +50 | 含简繁双轨 |
| 内封字幕 | +20 | +20 | +20 |  |
| 双语字幕 | 0 | 0 | 0 | 默认只作标记，按喜好加分 |
| 外挂字幕 | -50 | -50 | 0 |  |
| 无中文字幕 | -10000 | -10000 | 0 | 蓝光配置不要求字幕 |
| 机翻字幕 | -10000 | -10000 | -10000 | 只认标题写明的 |
| 中文配音 | -10000 | -10000 | -10000 | 国语、粤语配音的日本动画；不影响国漫和双语音轨 |
| AI 拉伸 | -10000 | -10000 | -10000 | AI2160p、4320p 等 |
| AV1 编码 | -10000 | -10000 | -10000 | 设备支持 AV1 时改成 0 |
| 蓝光原盘 | -10000 | -10000 | -10000 | BDMV、ISO，无法直接导入 |
| 标清 WebRip | -10000 | -10000 | -10000 | 只屏蔽写明 480p、576p 的 WebRip |
| 无修正 | 0 | 0 | 0 | 默认只作标记，按喜好加分 |
| 抢先版 v0 | -51 | -51 | -51 | 赶在正式版之前的发布 |
| 修正版 v1 | +1 | +1 | +1 | 同分时优先更新的修正版，下同 |
| 修正版 v2 | +2 | +2 | +2 |  |
| 修正版 v3 | +3 | +3 | +3 |  |
| 修正版 v4 | +4 | +4 | +4 |  |
| 枪版 | -10000 | -10000 | -10000 | 仅 Radarr |

<!-- 表格结束 -->

例如「喵萌奶茶屋&LoliHouse」的简繁内封 WebRip，在简体配置中是 200 + 200 + 350 + 20 = 770 分。

字幕组和压制组的分级依据见 [组名与风评](/usage/anime-zh-groups)。口味因人而异，直接改分数即可。

## 其他设置

* 外挂字幕：在「设置 → 媒体管理」中开启「导入额外文件」，填 `ass,srt,ssa,sup`。
* Sonarr 中把剧集类型设为「动画」，才会按绝对集数匹配。
* 同一集可能先下载 ANi 等官方字幕版，等字幕组发布后再替换一次。不想重复下载时，在「设置 → 配置」中给 BT 添加延迟配置，或调低「升级截止分数」。
* 「Proper 和 Repack」选「不优先」，修正版由 v0～v4 的分数处理。

## 已知限制

**很多中文标题 Sonarr 认不出是哪部番。** 分数再高，认不出番名也不会自动下载。用 7766 条 2024 年 7 月至 2026 年 12 月的真实标题测试，只有 67% 能解析出罗马音或英文番名：

| 解析出番名的比例 | 组名 |
| :--- | :--- |
| 80% 以上 | 喵萌奶茶屋、SweetSub、LoliHouse、桜都、北宇治、绿茶、猎户、爱恋、漫猫、MingY、天月、GM-Team、黒ネズミたち |
| 50%～80% | 千夏、诸神、豌豆、悠哈璃羽、星空、黑白、百冬练习组、ANi |
| 不到 50% | 拨雪寻春、动漫国、澄空、霜庭云花、雪飘、云光、TSDM、极影、亿次研、三明治摆烂组、樱桃花、幻樱、银色子弹、Nix-Raws、沸班亚马、7³ACG、VCB-Studio、DBD-Raws |

认不出的可以在剧集页面用「交互式搜索」手动选择。整季的蓝光合集大多没有季数，也需要手动下载和导入。

**Radarr 更严格**：标题里没有年份就无法解析。样本中的 72 条剧场版标题只有 12 条能解析，中文圈的剧场版基本要手动下载后导入。

**部分标题完全识别不了**：雪飘工作室常不写画质；银色子弹用 `[第1213集 标题]` 的写法。

**少数文件导入后会掉分**：导入后 Sonarr 会按种子内的文件名重新算分。1870 对标题与文件名中有 83 对分数不同，其中 17 对会从正常变成「无中文字幕」，导入后可能又被其他版本替换。它们几乎都来自大合集，文件名没写字幕语言，多为特典、广告和菜单。

## 修改与更新

组名、别名和分级都在 `guides/anime-zh/groups.toml`。修改后重新生成全部 JSON 和文档中的表格：

```bash
uv run python -m scripts.build_anime_zh_guide
```

规则用 Sonarr（`bc54afb`）和 Radarr（`720d80b`）的官方代码测试过，用的是它们自己的标题解析和评分逻辑。
