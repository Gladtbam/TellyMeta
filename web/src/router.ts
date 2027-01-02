import {
  createRouter,
  createWebHistory,
  type RouteLocationGeneric,
  type RouteLocationRaw,
} from 'vue-router'
import { closeApp, pushBackHandler, readStartParam } from '@/lib/telegram'

declare module 'vue-router' {
  interface RouteMeta {
    title: string
    /** 返回键的上级页面；缺省或返回 null 表示顶层页面，由 Telegram 显示原生关闭按钮。 */
    parent?: (route: RouteLocationGeneric) => RouteLocationRaw | null
  }
}

const digits = (value: unknown) => (/^\d+$/.test(String(value ?? '')) ? String(value) : '')

/** 将深链参数转换为页面路径；普通启动返回 null。 */
function resolveStartParam(): string | null {
  const param = readStartParam()
  if (param === 'join') return '/join'
  const board = /^leaderboard_([a-z_]+)$/.exec(param)?.[1]
  if (board) return `/leaderboards/${board}`
  const [, kind, id] = /^(user_info|sudoku|order|memory)_(\d+)$/.exec(param) ?? []
  if (!kind) return null
  return kind === 'user_info' ? `/user/${id}` : `/${kind}/${id}`
}

const settingsHome = () => '/settings'

/** 小程序内的上一页；直接打开当前页面时为 null。 */
function previousPath(): string | null {
  const back: unknown = window.history.state?.back
  return typeof back === 'string' ? back : null
}

export const router = createRouter({
  history: createWebHistory('/webapp/'),
  scrollBehavior: (_to, _from, saved) => saved ?? { top: 0 },
  routes: [
    { path: '/', component: () => import('@/pages/HomePage.vue'), meta: { title: '个人中心' } },
    {
      path: '/notifications',
      component: () => import('@/pages/NotificationsPage.vue'),
      meta: { title: '通知中心', parent: () => '/' },
    },
    {
      path: '/account/:serverId(\\d+)',
      component: () => import('@/pages/AccountPage.vue'),
      props: (route) => ({ serverId: Number(route.params.serverId) }),
      meta: { title: '媒体账号', parent: () => '/' },
    },
    {
      path: '/request/:serverId(\\d+)',
      component: () => import('@/pages/RequestPage.vue'),
      props: (route) => ({ serverId: Number(route.params.serverId) }),
      meta: { title: '求片', parent: (route) => `/account/${route.params.serverId}` },
    },
    {
      path: '/account/:serverId(\\d+)/devices',
      component: () => import('@/pages/DevicesPage.vue'),
      props: (route) => ({ serverId: Number(route.params.serverId) }),
      meta: { title: '登录设备', parent: (route) => `/account/${route.params.serverId}` },
    },
    {
      path: '/requests',
      component: () => import('@/pages/MyRequestsPage.vue'),
      meta: { title: '我的求片', parent: () => '/' },
    },
    {
      path: '/issues',
      component: () => import('@/pages/IssuesPage.vue'),
      meta: { title: '片源报错', parent: () => '/' },
    },
    {
      path: '/scores',
      component: () => import('@/pages/ScoreRecordsPage.vue'),
      props: { userId: null },
      meta: { title: '积分明细', parent: () => '/' },
    },
    {
      path: '/overview',
      component: () => import('@/pages/OverviewPage.vue'),
      meta: { title: '运营概览', parent: () => '/' },
    },
    {
      path: '/users',
      component: () => import('@/pages/UsersPage.vue'),
      meta: { title: '查找用户', parent: () => '/' },
    },
    {
      path: '/leaderboards/:board(points|watch_time|checkin|games)?',
      component: () => import('@/pages/LeaderboardPage.vue'),
      props: (route) => ({ board: route.params.board || null }),
      meta: { title: '榜单', parent: () => '/' },
    },
    {
      path: '/red-packets',
      component: () => import('@/pages/RedPacketsPage.vue'),
      meta: { title: '红包', parent: () => '/' },
    },
    {
      path: '/lotteries',
      component: () => import('@/pages/LotteriesPage.vue'),
      meta: { title: '抽奖', parent: () => '/' },
    },
    {
      path: '/lotteries/new',
      component: () => import('@/pages/LotteryNewPage.vue'),
      meta: { title: '发起抽奖', parent: () => '/lotteries' },
    },
    {
      path: '/lotteries/:lotteryId(\\d+)',
      component: () => import('@/pages/LotteryPage.vue'),
      props: (route) => ({ lotteryId: Number(route.params.lotteryId) }),
      meta: { title: '抽奖详情', parent: () => '/lotteries' },
    },
    {
      path: '/blind-boxes',
      component: () => import('@/pages/BlindBoxesPage.vue'),
      meta: { title: '盲盒', parent: () => '/' },
    },
    {
      path: '/sudoku/:roundId(\\d+)?',
      component: () => import('@/pages/SudokuPage.vue'),
      props: (route) => ({ roundId: route.params.roundId ? Number(route.params.roundId) : null }),
      meta: { title: '数独挑战' },
    },
    {
      path: '/order/:roundId(\\d+)',
      component: () => import('@/pages/OrderPage.vue'),
      props: (route) => ({ roundId: Number(route.params.roundId) }),
      meta: { title: '影视排序' },
    },
    {
      path: '/memory/:roundId(\\d+)',
      component: () => import('@/pages/MemoryPage.vue'),
      props: (route) => ({ roundId: Number(route.params.roundId) }),
      meta: { title: '海报翻牌' },
    },
    // 申请入群的人看到的页面，由 Bot 弹出或从私聊按钮进入
    { path: '/join', component: () => import('@/pages/JoinPage.vue'), meta: { title: '入群验证' } },
    {
      path: '/user/:userId(\\d+)',
      component: () => import('@/pages/UserPage.vue'),
      props: (route) => ({ userId: Number(route.params.userId) }),
      // 从 Bot 消息直接打开时没有上一页，返回键应关闭小程序
      meta: { title: '用户卡片', parent: () => previousPath() },
    },
    {
      path: '/user/:userId(\\d+)/scores',
      component: () => import('@/pages/ScoreRecordsPage.vue'),
      props: (route) => ({ userId: Number(route.params.userId) }),
      meta: { title: '积分明细', parent: (route) => `/user/${route.params.userId}` },
    },
    {
      path: '/settings',
      component: () => import('@/pages/settings/SettingsLayout.vue'),
      children: [
        {
          path: '',
          component: () => import('@/pages/settings/SettingsHome.vue'),
          meta: { title: '系统设置', parent: () => '/' },
        },
        {
          path: 'servers/new',
          component: () => import('@/pages/settings/server/ServerPage.vue'),
          props: { serverId: null },
          meta: { title: '添加服务器', parent: settingsHome },
        },
        {
          path: 'servers/:serverId(\\d+)',
          component: () => import('@/pages/settings/server/ServerPage.vue'),
          props: (route) => ({ serverId: Number(route.params.serverId) }),
          meta: { title: '服务器设置', parent: settingsHome },
        },
        {
          path: 'servers/:serverId(\\d+)/trash',
          component: () => import('@/pages/settings/trash/TrashPage.vue'),
          props: (route) => ({ serverId: Number(route.params.serverId) }),
          meta: {
            title: 'TRaSH Guides 同步',
            parent: (route) => `/settings/servers/${route.params.serverId}?tab=manage`,
          },
        },
        {
          path: 'subtitles',
          component: () => import('@/pages/settings/SubtitlesPage.vue'),
          meta: { title: '上传字幕', parent: settingsHome },
        },
        {
          path: 'riddles',
          component: () => import('@/pages/settings/RiddlesPage.vue'),
          meta: { title: '脑筋急转弯题库', parent: () => '/settings/games?tab=games' },
        },
        {
          path: 'join-notice',
          component: () => import('@/pages/settings/JoinNoticePage.vue'),
          meta: { title: '入群须知', parent: () => '/settings/accounts' },
        },
        {
          path: 'human-check',
          component: () => import('@/pages/settings/HumanCheckPage.vue'),
          meta: { title: '真人验证', parent: () => '/settings/accounts' },
        },
        {
          path: 'join-welcome',
          component: () => import('@/pages/settings/JoinWelcomePage.vue'),
          meta: { title: '欢迎与新成员禁言', parent: () => '/settings/accounts' },
        },
        ...(
          [
            ['admins', 'Bot 管理员', () => import('@/pages/settings/AdminsPage.vue')],
            ['security', '安全锁定', () => import('@/pages/settings/SecurityPage.vue')],
            ['accounts', '入群验证与账号期限', () => import('@/pages/settings/AccountPolicyPage.vue')],
            ['group-filter', '指令与消息名单', () => import('@/pages/settings/GroupFilterPage.vue')],
            ['usernames', '禁用的用户名', () => import('@/pages/settings/UsernamesPage.vue')],
            ['announcement', '维护公告', () => import('@/pages/settings/AnnouncementPage.vue')],
            ['issues', '片源报错', () => import('@/pages/settings/IssuesPage.vue')],
            ['points', '积分与签到', () => import('@/pages/settings/PointsPage.vue')],
            ['watch-time', '播放时长统计', () => import('@/pages/settings/WatchTimePage.vue')],
            ['leaderboards', '榜单', () => import('@/pages/settings/LeaderboardsPage.vue')],
            ['traffic', '流量采集与配额', () => import('@/pages/settings/TrafficPage.vue')],
            ['games', '聊天掉落与小游戏', () => import('@/pages/settings/GamesPage.vue')],
            ['giveaways', '红包与抽奖', () => import('@/pages/settings/GiveawaysPage.vue')],
            ['blind-box', '盲盒', () => import('@/pages/settings/BlindBoxPage.vue')],
            ['mkv', 'MKV 字幕清理', () => import('@/pages/settings/MkvPage.vue')],
            ['llm', 'LLM 元数据翻译', () => import('@/pages/settings/LlmPage.vue')],
            ['metadata', '元数据 API', () => import('@/pages/settings/MetadataPage.vue')],
            ['routes', '通知路由', () => import('@/pages/settings/RoutesPage.vue')],
            ['alerts', '运维告警', () => import('@/pages/settings/AlertsPage.vue')],
            ['ops', '定时任务与备份', () => import('@/pages/settings/OpsPage.vue')],
          ] as const
        ).map(([path, title, component]) => ({
          path,
          component,
          meta: { title, parent: settingsHome },
        })),
      ],
    },

    // 旧版静态页地址：群消息、历史通知与 BotFather 配置仍在使用
    {
      path: '/miniapp.html',
      redirect: (to) => {
        const tab = String(to.query.tab)
        return { path: ['requests', 'issues'].includes(tab) ? `/${tab}` : '/', query: {}, hash: '' }
      },
    },
    ...(
      [
        ['account', 'server_id', '/account'],
        ['request', 'server_id', '/request'],
        ['user_info', 'user_id', '/user'],
      ] as const
    ).map(([page, key, base]) => ({
      path: `/${page}.html`,
      redirect: (to: RouteLocationGeneric) => {
        const id = digits(to.query[key]) || (page === 'user_info' ? digits(readStartParam()) : '')
        return { path: id ? `${base}/${id}` : (resolveStartParam() ?? '/'), query: {}, hash: '' }
      },
    })),
    {
      path: '/sudoku.html',
      redirect: (to) => ({ path: `/sudoku/${digits(to.query.round_id)}`, query: {}, hash: '' }),
    },
    { path: '/settings.html', redirect: { path: '/settings', query: {}, hash: '' } },
    { path: '/:rest(.*)*', redirect: { path: '/', query: {}, hash: '' } },
  ],
})

// 深链参数在整个会话内保持不变，只在首次进入个人中心时跳转一次
let launched = false
router.beforeEach((to) => {
  if (launched) return true
  launched = true
  const target = to.path === '/' ? resolveStartParam() : null
  if (target) return { path: target, replace: true }
  // Telegram 通过 hash 传入启动数据，SDK 已在页面加载时读取，不应留在页面地址中
  return to.hash ? { path: to.path, query: to.query, replace: true } : true
})

let removeBackHandler: (() => void) | null = null
router.afterEach((to, _from, failure) => {
  if (failure) return
  document.title = to.meta.title ?? 'TellyMeta'
  removeBackHandler?.()
  removeBackHandler = to.meta.parent?.(to) ? pushBackHandler(goBack, { overlay: false }) : null
})

/** 返回上级页面；若上级正是上一条历史记录则后退，以保留滚动位置。 */
export function goBack(): void {
  const route = router.currentRoute.value
  const target = route.meta.parent?.(route)
  if (!target) return closeApp()
  const parent = router.resolve(target)
  if (previousPath() === parent.fullPath) router.back()
  else void router.replace(parent)
}

// 发布新版本后旧的分包文件会失效，重新加载以获取新页面
router.onError((error, to) => {
  const message = error instanceof Error ? error.message : ''
  if (/dynamically imported module|importing a module script|preload CSS/i.test(message)) {
    window.location.assign(router.resolve(to.fullPath).href)
  }
})
