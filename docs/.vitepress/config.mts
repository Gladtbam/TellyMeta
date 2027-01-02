import { defineConfig } from 'vitepress'

const REPO = 'https://github.com/Gladtbam/TellyMeta'

const ALERT_TITLES: Record<string, string> = {
  note: '说明',
  tip: '提示',
  important: '重要',
  warning: '注意',
  caution: '警告',
}

export default defineConfig({
  lang: 'zh-CN',
  title: 'TellyMeta',
  description: 'Telegram 媒体库管理与社区运营机器人的部署与使用文档',
  base: '/TellyMeta/',
  cleanUrls: true,
  lastUpdated: true,

  head: [
    // 较旧的 Safari 不支持 SVG 图标，改用 PNG
    ['link', { rel: 'icon', type: 'image/png', sizes: '180x180', href: '/TellyMeta/logo.png' }],
    ['link', { rel: 'icon', type: 'image/svg+xml', href: '/TellyMeta/logo.svg' }],
    ['link', { rel: 'apple-touch-icon', href: '/TellyMeta/logo.png' }],
  ],

  markdown: {
    codeCopyButtonTitle: '复制代码',
    config(md) {
      // VitePress 1.x 的 GitHub 风格提示框不读取 container 中的标题设置
      const render = md.renderer.rules.github_alert_open!
      md.renderer.rules.github_alert_open = (tokens, index, ...rest) => {
        const { meta } = tokens[index]
        meta.title = ALERT_TITLES[meta.type] ?? meta.title
        return render(tokens, index, ...rest)
      }
    },
  },

  themeConfig: {
    logo: { src: '/logo.svg', alt: '' },
    nav: [
      { text: '部署', link: '/guide/docker', activeMatch: '^/guide/' },
      { text: '使用', link: '/usage/servers', activeMatch: '^/usage/' },
      { text: '运维', link: '/ops/update', activeMatch: '^/ops/' },
      { text: '开发', link: '/dev/', activeMatch: '^/dev/' },
    ],
    sidebar: [
      {
        text: '部署',
        items: [
          { text: '功能介绍', link: '/guide/features' },
          { text: 'Docker 部署', link: '/guide/docker' },
          { text: 'Python 直接部署', link: '/guide/python' },
          { text: '配置文件', link: '/guide/configuration' },
          { text: 'Nginx 反向代理', link: '/guide/nginx' },
          { text: '小程序入口', link: '/guide/miniapp' },
        ],
      },
      {
        text: '使用',
        items: [
          { text: '服务器设置', link: '/usage/servers' },
          { text: '小程序页面', link: '/usage/miniapp' },
          { text: '指令手册', link: '/usage/commands' },
          { text: '小游戏', link: '/usage/games' },
          { text: '入群验证', link: '/usage/verification' },
          { text: '通知与告警', link: '/usage/notifications' },
          { text: '流量采集', link: '/usage/traffic' },
          { text: 'TRaSH Guides 同步', link: '/usage/trash-guides' },
          { text: '中文动漫配置', link: '/usage/anime-zh' },
          { text: '组名与风评', link: '/usage/anime-zh-groups' },
          { text: '中文影视配置', link: '/usage/tv-movie-zh' },
        ],
      },
      {
        text: '运维',
        items: [
          { text: '更新与回退', link: '/ops/update' },
          { text: '定时任务', link: '/ops/schedules' },
          { text: '备份与恢复', link: '/ops/backup' },
          { text: '密钥加密', link: '/ops/encryption' },
          { text: '数据目录与数据库', link: '/ops/storage' },
          { text: '从 v1 升级到 v2', link: '/ops/upgrade-v2' },
        ],
      },
      {
        text: '开发',
        items: [
          { text: '开发与测试', link: '/dev/' },
          { text: '代码结构', link: '/dev/architecture' },
          { text: '上游 API 模型', link: '/dev/upstream-models' },
          { text: '商标与许可', link: '/dev/notices' },
        ],
      },
    ],
    socialLinks: [{ icon: 'github', link: REPO }],
    editLink: { pattern: `${REPO}/edit/master/docs/:path`, text: '在 GitHub 上编辑此页' },
    footer: {
      message: '基于 MIT 许可证发布',
      copyright:
        '独立的第三方项目，与 Emby、Jellyfin 等软件的官方无关 · <a href="/TellyMeta/dev/notices">商标与许可</a>',
    },

    outline: { level: [2, 3], label: '本页目录' },
    docFooter: { prev: '上一页', next: '下一页' },
    lastUpdated: { text: '最后更新' },
    darkModeSwitchLabel: '外观',
    lightModeSwitchTitle: '切换到浅色模式',
    darkModeSwitchTitle: '切换到深色模式',
    sidebarMenuLabel: '目录',
    returnToTopLabel: '返回顶部',
    skipToContentLabel: '跳到正文',
    notFound: {
      title: '页面不存在',
      quote: '链接可能已经失效，请从首页或搜索中查找。',
      linkLabel: '返回首页',
      linkText: '返回首页',
    },

    search: {
      provider: 'local',
      options: {
        miniSearch: {
          options: {
            // 默认按空格分词，搜不到句子中间的中文；改为把连续的汉字切成相邻两字。
            // 该函数会以源码形式发送到浏览器，不能引用外部变量。
            tokenize: (text) =>
              (text.toLowerCase().match(/[\p{Script=Han}]+|[\p{L}\p{N}_]+/gu) ?? []).flatMap((run) =>
                /^\p{Script=Han}{2,}$/u.test(run)
                  ? Array.from({ length: run.length - 1 }, (_, i) => run.slice(i, i + 2))
                  : [run],
              ),
          },
          searchOptions: { combineWith: 'AND' },
        },
        translations: {
          button: { buttonText: '搜索', buttonAriaLabel: '搜索文档' },
          modal: {
            displayDetails: '显示详情',
            resetButtonTitle: '清除',
            backButtonTitle: '关闭',
            noResultsText: '没有找到',
            footer: { selectText: '打开', navigateText: '切换', closeText: '关闭' },
          },
        },
      },
    },
  },
})
