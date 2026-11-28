import { lazy } from 'react'

export interface RouteMeta {
  title: string
  group?: string
  groupLabel?: string
  groupOrder?: number
  navOrder?: number
  navLabel?: string
  icon?: string
  hiddenInNav?: boolean
  parentPath?: string
}

export interface AppRoute {
  path: string
  name: string
  meta: RouteMeta
  component: React.LazyExoticComponent<React.ComponentType>
}

const page = (path: string, name: string, meta: RouteMeta, loader: () => Promise<{ default: React.ComponentType }>) => ({
  path,
  name,
  meta,
  component: lazy(loader)
})

export const routes: AppRoute[] = [
  // 兼容旧书签 /accounts -> 自动落入账户与复盘（双账号资金与成交明细 Tab）
  page(
    '/accounts',
    'BrokerAccountsLegacy',
    { title: '账户与复盘', group: 'gen3', groupLabel: 'G3 AI 交易系统', hiddenInNav: true },
    () => import('@/views/g3/G3Review')
  ),
  page(
    '/system/tasks',
    'TaskCenter',
    { title: '任务中心', group: 'system', groupLabel: '系统与数据', groupOrder: 3, navOrder: 2 },
    () => import('@/views/operations/TaskCenter')
  ),
  page(
    '/data/health',
    'DataCenter',
    { title: '数据健康与监控', group: 'system', groupLabel: '系统与数据', groupOrder: 3, navOrder: 1, navLabel: '数据健康与监控' },
    () => import('@/views/operations/DataCenter')
  ),
  // 兼容旧书签 /kline-check -> 已合并进「数据健康与监控」单标的体检 Tab，侧边栏不再重复展示
  page(
    '/kline-check',
    'KlineCheck',
    { title: '单标的 K 线体检', group: 'system', groupLabel: '系统与数据', hiddenInNav: true, parentPath: '/data/health' },
    () => import('@/views/operations/KlineCheck')
  ),
  page(
    '/',
    'Home',
    { title: '首页', group: 'market', groupLabel: '市场', groupOrder: 1, navOrder: 1, navLabel: '首页', icon: '🏠' },
    () => import('@/views/market/Home')
  ),
  page(
    '/stocks',
    'Stocks',
    { title: '股票列表', group: 'market', groupLabel: '市场', groupOrder: 1, navOrder: 2, navLabel: '股票列表', icon: '📈' },
    () => import('@/views/market/Stocks')
  ),
  page(
    '/stock/:code',
    'StockDetail',
    { title: '股票详情', group: 'market', groupLabel: '市场', hiddenInNav: true, parentPath: '/stocks' },
    () => import('@/views/market/StockDetail')
  ),
  page(
    '/index/:code',
    'IndexDetail',
    { title: '指数详情', group: 'market', groupLabel: '市场', hiddenInNav: true, parentPath: '/stocks' },
    () => import('@/views/market/IndexDetail')
  ),
  page(
    '/sectors',
    'Sectors',
    { title: '板块监控', group: 'market', groupLabel: '市场', groupOrder: 1, navOrder: 3, navLabel: '板块监控', icon: '🧩' },
    () => import('@/views/market/Sectors')
  ),
  page(
    '/sector/:code',
    'SectorDetail',
    { title: '板块详情', group: 'market', groupLabel: '市场', hiddenInNav: true, parentPath: '/sectors' },
    () => import('@/views/market/SectorDetail')
  ),
  page(
    '/g3/desk',
    'G3Desk',
    { title: 'G3 实战交易台', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 1, navLabel: '实战交易台' },
    () => import('@/views/g3/G3Desk')
  ),
  page(
    '/g3/ai-live',
    'G3AiLive',
    { title: 'AI盘面直播', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 1.5, navLabel: 'AI盘面直播' },
    () => import('@/views/g3/G3AiLive')
  ),
  page(
    '/g3/signals',
    'G3Signals',
    { title: '选股雷达', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 3, navLabel: '选股雷达' },
    () => import('@/views/g3/G3Signals')
  ),
  page(
    '/g3/review',
    'G3Review',
    { title: '账户与复盘', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 4, navLabel: '账户与复盘' },
    () => import('@/views/g3/G3Review')
  ),
  page(
    '/g3/backtest',
    'G3Backtest',
    { title: 'G3 历史回测与防幻觉验真', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 5, navLabel: '历史回测验真' },
    () => import('@/views/g3/G3Backtest')
  ),
  page(
    '/g3/strategy-health',
    'G3StrategyHealth',
    { title: '市场风格与策略生命体征', group: 'gen3', groupLabel: 'G3 AI 交易系统', groupOrder: 2.7, navOrder: 6, navLabel: '风格与策略体检' },
    () => import('@/views/g3/G3StrategyHealth')
  ),
  // 兼容旧书签路径（不在左侧菜单显示，零断链）
  page(
    '/g3/accounts',
    'G3AccountsLegacy',
    { title: '账户与复盘', group: 'gen3', hiddenInNav: true },
    () => import('@/views/g3/G3Review')
  ),
  page(
    '/g3/t-workbench',
    'G3TWorkbenchLegacy',
    { title: '底仓做T工作台', group: 'gen3', hiddenInNav: true },
    () => import('@/views/g3/G3TTradeWorkbench')
  ),
  page(
    '/g3/mainwave',
    'G3MainwaveLegacy',
    { title: '选股雷达', group: 'gen3', hiddenInNav: true },
    () => import('@/views/g3/G3Signals')
  ),
  page(
    '/g3/lab',
    'G3LabLegacy',
    { title: '系统运行状态', group: 'system', hiddenInNav: true },
    () => import('@/views/operations/SystemConfig')
  ),
  page(
    '/g3/mining',
    'G3MiningLegacy',
    { title: '系统运行状态', group: 'system', hiddenInNav: true },
    () => import('@/views/operations/SystemConfig')
  ),
  page(
    '/g3/settings',
    'G3SettingsLegacy',
    { title: '系统运行状态', group: 'system', hiddenInNav: true },
    () => import('@/views/operations/SystemConfig')
  ),
  page(
    '/gen3/state-alpha',
    'Gen3LegacyRedirect',
    { title: 'G3 实战交易台', group: 'gen3', hiddenInNav: true },
    () => import('@/views/g3/G3Desk')
  ),
  // 兼容旧 /data-stats 书签，自动落入统一数据健康与监控页
  page(
    '/data-stats',
    'DataStatsRedirect',
    { title: '数据健康与监控', group: 'system', groupLabel: '系统与数据', hiddenInNav: true },
    () => import('@/views/operations/DataCenter')
  ),
  page(
    '/system-config',
    'SystemConfig',
    { title: '系统运行状态', group: 'system', groupLabel: '系统与数据', groupOrder: 3, navOrder: 3, navLabel: '系统状态', icon: '⚙️' },
    () => import('@/views/operations/SystemConfig')
  ),
  page(
    '/:pathMatch(.*)*',
    'NotFound',
    { title: '页面未找到', hiddenInNav: true },
    () => import('@/views/shared/NotFound')
  )
]

export function navGroups() {
  const visible = routes
    .filter((route) => route.meta.group && !route.meta.hiddenInNav && !route.path.includes(':'))
    .map((route) => ({
      path: route.path,
      label: route.meta.navLabel || route.meta.title || route.name,
      icon: route.meta.icon || '',
      group: route.meta.group!,
      groupLabel: route.meta.groupLabel || route.meta.group!,
      groupOrder: Number(route.meta.groupOrder ?? 99),
      navOrder: Number(route.meta.navOrder ?? 99)
    }))
    .sort((a, b) => (a.groupOrder !== b.groupOrder ? a.groupOrder - b.groupOrder : a.navOrder - b.navOrder))

  const groupMap = new Map<string, { key: string; label: string; order: number; items: typeof visible }>()
  visible.forEach((item) => {
    if (!groupMap.has(item.group)) {
      groupMap.set(item.group, { key: item.group, label: item.groupLabel, order: item.groupOrder, items: [] })
    }
    groupMap.get(item.group)!.items.push(item)
  })
  return Array.from(groupMap.values()).sort((a, b) => a.order - b.order)
}
