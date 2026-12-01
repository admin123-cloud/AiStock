import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Badge } from '@/components/catalyst/badge'
import { Button } from '@/components/catalyst/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/catalyst/table'
import { Card } from '@/components/ui'
import AR3ExecutionOrderCard from '@/views/g3/AR3ExecutionOrderCard'
import {
  getG3AR3Radar,
  getG3AiBusJob,
  syncG3AR3Data,
  syncG3AR4MacroData,
  triggerG3AiScreening,
  updateG3AR3Config,
  type G3AR3Config,
  type G3AR3DualCoreRadarResponse,
  type G3AR3RebalancePlanResponse,
  type G3AR3StockCandidate,
} from '@/api/g3'

interface AR3DualCorePanelProps {
  onPrefillOrder?: (payload: {
    code: string
    name: string
    side: 'BUY' | 'SELL'
    order_type: 'base_rebalance' | 't_trade'
    price: string
    shares: string
    note: string
  }) => void
  onAddWatchlist?: (code: string, name: string) => void
  mode?: 'desk_compact' | 'signals_full' | 'all'
  externalRadar?: G3AR3DualCoreRadarResponse | null
  externalRadarLoading?: boolean
  externalPlan?: G3AR3RebalancePlanResponse | null
  onRadarUpdated?: (radar: G3AR3DualCoreRadarResponse) => void
  onPlanUpdated?: (plan: G3AR3RebalancePlanResponse) => void
}

const fmtSigned = (v?: number | null, digits = 2): string => {
  if (v == null || !Number.isFinite(Number(v))) return '—'
  const n = Number(v)
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}

export default function AR3DualCorePanel({
  onAddWatchlist,
  mode = 'all',
  externalRadar,
  externalRadarLoading = false,
  externalPlan,
  onRadarUpdated,
  onPlanUpdated,
}: AR3DualCorePanelProps) {
  const isExternallyManaged = externalRadar !== undefined
  const [radar, setRadar] = useState<G3AR3DualCoreRadarResponse | null>(externalRadar ?? null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [syncingMacro, setSyncingMacro] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [stockTab, setStockTab] = useState<'exec' | 'f2a' | 'f3a'>('exec')
  const [showMacroCard, setShowMacroCard] = useState(mode !== 'desk_compact')
  const [planReloadToken, setPlanReloadToken] = useState(0)
  const [screeningRunning, setScreeningRunning] = useState(false)
  const [screeningTargetCodes, setScreeningTargetCodes] = useState<string[]>([])
  const [screeningStatusMsg, setScreeningStatusMsg] = useState('')
  const [screeningStatusTone, setScreeningStatusTone] = useState<'info' | 'success' | 'warn'>('info')
  const screeningPollRef = useRef<number | null>(null)
  const autoTriggeredKeyRef = useRef<string>('')

  useEffect(() => {
    return () => {
      if (screeningPollRef.current) {
        window.clearInterval(screeningPollRef.current)
        screeningPollRef.current = null
      }
    }
  }, [])

  useEffect(() => {
    if (externalRadar !== undefined) {
      setRadar(externalRadar)
    }
  }, [externalRadar])

  const loadRadar = useCallback(async (forceRefresh = false) => {
    setLoading(true)
    setError('')
    try {
      const res = await getG3AR3Radar(forceRefresh)
      setRadar(res)
      onRadarUpdated?.(res)
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '加载 AR4.8 双核雷达失败')
    } finally {
      setLoading(false)
    }
  }, [onRadarUpdated])

  useEffect(() => {
    if (!isExternallyManaged) {
      void loadRadar(false)
    }
  }, [isExternallyManaged, loadRadar])

  // 交易时段内每 30 秒静默刷新实时行情（后端命中日线缓存后仅耗时 ~80ms 叠加腾讯实时报价）
  useEffect(() => {
    if (isExternallyManaged) return
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      const now = new Date()
      const day = now.getDay()
      if (day === 0 || day === 6) return
      const hhmm = now.getHours() * 100 + now.getMinutes()
      const inSession = (hhmm >= 925 && hhmm <= 1135) || (hhmm >= 1255 && hhmm <= 1505)
      if (!inSession) return
      void getG3AR3Radar(false)
        .then((res) => {
          setRadar(res)
          onRadarUpdated?.(res)
        })
        .catch(() => {})
    }, 30000)
    return () => window.clearInterval(timer)
  }, [isExternallyManaged, onRadarUpdated])

  const handleSwitchConfig = async (patch: Partial<G3AR3Config>, label: string) => {
    setSaving(true)
    setError('')
    setNotice('')
    try {
      const res = await updateG3AR3Config(patch)
      setRadar(res.radar)
      onRadarUpdated?.(res.radar)
      setPlanReloadToken((n) => n + 1)
      setNotice(`已切换主引擎配置：${label}，上方最终买卖单已同步重算。`)
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '切换 AR3 主引擎失败')
    } finally {
      setSaving(false)
    }
  }

  const handleSyncEtf = async () => {
    setSyncing(true)
    setError('')
    setNotice('')
    try {
      const res = await syncG3AR3Data({ sync_etf: true, sync_financials: false })
      setRadar(res.radar)
      onRadarUpdated?.(res.radar)
      setNotice('已完成 15 只核心跨资产 ETF 最新日线同步并刷新双核雷达。')
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '同步跨资产 ETF 数据失败')
    } finally {
      setSyncing(false)
    }
  }

  const handleSyncMacro = async () => {
    setSyncingMacro(true)
    setError('')
    setNotice('')
    try {
      await syncG3AR4MacroData()
      await loadRadar(true)
      setPlanReloadToken((n) => n + 1)
      setNotice('已同步上交所官方国家队 ETF 份额与 ERP 宏观数据，动态股仓与上方买卖单已同步更新。')
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '同步国家队份额与宏观数据失败')
    } finally {
      setSyncingMacro(false)
    }
  }

  const cfg = radar?.config
  const etf = radar?.etf_radar
  const sr = radar?.stock_radar
  const me = sr?.money_effect_20d
  const macro = radar?.macro_dashboard
  const macroDec = macro?.decision

  const unscreenedCodes = useMemo(() => {
    const codes: string[] = []
    const seen = new Set<string>()
    for (const list of [sr?.exec_queue, sr?.f2a_candidates, sr?.f3a_candidates]) {
      for (const item of list || []) {
        const c6 = String(item.code || '').trim()
        if (!c6 || seen.has(c6)) continue
        const light = String(item.ai_risk_light || 'unknown').toLowerCase()
        if (light === 'unknown') {
          seen.add(c6)
          codes.push(c6)
        }
      }
    }
    return codes
  }, [sr?.exec_queue, sr?.f2a_candidates, sr?.f3a_candidates])

  const handleTriggerAiScreening = useCallback(
    async (autoTriggered = false) => {
      if (screeningRunning) return
      if (!unscreenedCodes.length) {
        if (!autoTriggered) {
          setScreeningStatusTone('success')
          setScreeningStatusMsg('✅ 当前基本面业绩候选股已全部完成 AI 排雷。')
        }
        return
      }
      setScreeningRunning(true)
      setScreeningTargetCodes(unscreenedCodes)
      setScreeningStatusTone('info')
      setScreeningStatusMsg(
        autoTriggered
          ? `🔍 检测到 ${unscreenedCodes.length} 只待排雷标的，正在自动触发 AI 深度排雷…`
          : `⚡ 正在对 ${unscreenedCodes.length} 只待排雷标的触发 AI 深度排雷…`,
      )
      try {
        const res = await triggerG3AiScreening({
          codes: unscreenedCodes,
          auto_triggered: autoTriggered,
        })
        if (res.status === 'pending' && res.job_id) {
          setScreeningTargetCodes(res.target_codes?.length ? res.target_codes : unscreenedCodes)
          setScreeningStatusTone('info')
          setScreeningStatusMsg(res.message)
          if (screeningPollRef.current) window.clearInterval(screeningPollRef.current)
          let ticks = 0
          const jid = res.job_id
          screeningPollRef.current = window.setInterval(async () => {
            ticks += 1
            try {
              const jr = await getG3AiBusJob(jid)
              if (jr.status === 'completed') {
                if (screeningPollRef.current) window.clearInterval(screeningPollRef.current)
                screeningPollRef.current = null
                setScreeningRunning(false)
                setScreeningTargetCodes([])
                setScreeningStatusTone('success')
                setScreeningStatusMsg('✅ 本轮 AI 深度排雷已完成，已自动刷新基本面业绩列表。')
                void loadRadar(true)
              } else if (ticks >= 72) {
                if (screeningPollRef.current) window.clearInterval(screeningPollRef.current)
                screeningPollRef.current = null
                setScreeningRunning(false)
                setScreeningStatusTone('warn')
                setScreeningStatusMsg('⏳ 排雷任务仍在 AI 队列后台执行中，完成后请点击右上角「刷新数据」。')
              }
            } catch {
              // 忽略单次轮询网络抖动
            }
          }, 2500)
          return
        }
        setScreeningRunning(false)
        setScreeningTargetCodes([])
        if (res.status === 'already_screened') {
          setScreeningStatusTone('success')
          setScreeningStatusMsg(res.message)
          void loadRadar(true)
        } else {
          setScreeningStatusTone('warn')
          setScreeningStatusMsg(res.message || 'AI 排雷未能立即执行，请稍后重试。')
        }
      } catch (e) {
        const err = e as { response?: { data?: { detail?: string } }; message?: string }
        setScreeningRunning(false)
        setScreeningTargetCodes([])
        setScreeningStatusTone('warn')
        setScreeningStatusMsg(err.response?.data?.detail || err.message || '触发 AI 排雷失败')
      }
    },
    [loadRadar, screeningRunning, unscreenedCodes],
  )

  useEffect(() => {
    if (mode === 'desk_compact' || !sr?.available || unscreenedCodes.length === 0) return
    const key = `${sr.latest_date || ''}|${unscreenedCodes.join(',')}`
    if (autoTriggeredKeyRef.current === key) return
    autoTriggeredKeyRef.current = key
    void handleTriggerAiScreening(true)
  }, [mode, sr?.available, sr?.latest_date, unscreenedCodes, handleTriggerAiScreening])

  const activeRows: G3AR3StockCandidate[] =
    stockTab === 'f2a'
      ? (sr?.f2a_candidates || [])
      : stockTab === 'f3a'
        ? (sr?.f3a_candidates || [])
        : (sr?.exec_queue || [])

  return (
    <Card className="border-amber-500/45 bg-zinc-950/90 ring-1 ring-amber-500/15">
      {/* 顶栏：精简作战面板标题 */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800 pb-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <span className="text-lg font-bold text-white">
            {mode === 'signals_full' ? '📡 跨资产 ETF 与双核选股雷达' : '⚡ AI 动态决策与持仓执行'}
          </span>
          <Badge color={radar?.ar47_status?.fallback_to_ar46 ? 'red' : 'amber'}>
            {radar?.version || 'AR4.8'}
          </Badge>
          {radar?.ar47_status?.panic_whitebox_active && (
            <Badge color="blue">冰点白盒(ROE+负5日量价)</Badge>
          )}
          {radar?.ar47_status?.cleandual_active && (
            <Badge color="emerald">CleanDual α={radar.ar47_status.alpha ?? 0.6}</Badge>
          )}
          {radar?.ar47_status?.fallback_to_ar46 && (
            <Badge color="red" title={radar.ar47_status.reason || 'Fail-Closed 降级回 AR4.6'}>
              ⚠️ Fail-Closed 降级 AR4.6
            </Badge>
          )}
          {radar?.live_quotes_meta?.available && (
            <Badge color="emerald">
              实时行情 {radar.live_quotes_meta.quote_ts || radar.live_quotes_meta.fetched_at}
            </Badge>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <Button outline disabled={loading || externalRadarLoading} onClick={() => void loadRadar(true)}>
            {(loading || externalRadarLoading) ? '刷新中…' : '刷新数据'}
          </Button>
          <Button outline disabled={syncing} onClick={() => void handleSyncEtf()}>
            {syncing ? '同步中…' : '同步ETF日线'}
          </Button>
          <Link to="/g3/backtest" className="text-sm text-amber-300 hover:text-amber-200">
            历史回测 →
          </Link>
        </div>
      </div>

      {error && (
        <div className="mt-2.5 rounded-md border border-red-500/40 bg-red-950/30 px-3 py-2 text-xs text-red-200">
          {error}
        </div>
      )}
      {notice && (
        <div className="mt-2.5 rounded-md border border-emerald-500/40 bg-emerald-950/25 px-3 py-2 text-xs text-emerald-200">
          {notice}
        </div>
      )}

      {!radar && loading && (
        <div className="py-8 text-center text-xs text-zinc-400">
          正在扫描 15 只核心跨资产 ETF 与全市场 PIT 基本面（F2A 趋势主升 + F3A 绩优回踩）双雷达…
        </div>
      )}

      {radar && cfg && (
        <div className="mt-3 space-y-4">
          {/* AR4.8 实时策略引擎状态与盘后模型健康栏 */}
          {radar.ar47_status && (
            <div
              className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs ${
                radar.ar47_status.fallback_to_ar46
                  ? 'border-red-500/45 bg-red-950/25 text-red-200'
                  : 'border-amber-500/30 bg-amber-950/15 text-zinc-200'
              }`}
            >
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-amber-300">
                  {radar.ar47_status.fallback_to_ar46 ? '🚨 策略已安全降级：' : '🧠 AR4.8 引擎实况：'}
                </span>
                <span>{radar.ar47_status.reason || 'AR4.8 双核就绪'}</span>
              </div>
              <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-zinc-300">
                {radar.ar47_status.model_version && (
                  <span>模型 {radar.ar47_status.model_version}</span>
                )}
                {radar.ar47_status.score_trade_date && (
                  <span>· 快照 {radar.ar47_status.score_trade_date}</span>
                )}
                {radar.ar47_status.liq200_count != null && (
                  <span>· 覆盖 {radar.ar47_status.liq200_count} 股</span>
                )}
                {radar.ar47_status.feature_min_cov_pct != null && (
                  <span>· 最低特征 {radar.ar47_status.feature_min_cov_pct}%</span>
                )}
                {radar.ar47_status.shadow_compare?.top4_overlap_count != null && (
                  <span className="text-cyan-300">
                    · 影子对照 Top4 重叠 {radar.ar47_status.shadow_compare.top4_overlap_count}/4
                  </span>
                )}
              </div>
            </div>
          )}

          {/* 0. 唯一权威：AI 决策实盘持仓表 + 待买入列表（仅实战交易台显示） */}
          {mode !== 'signals_full' && (
            <AR3ExecutionOrderCard
              reloadToken={planReloadToken}
              externalPlan={externalPlan}
              onPlanUpdated={onPlanUpdated}
            />
          )}

          {/* 0.5 宏观核心指标（实战台默认折叠为一行摘要，把主屏留给 AI 决策持仓表与待买入表） */}
          {mode !== 'signals_full' && macro && (
            <div className="rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-4 py-3 text-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2.5">
                  <span className="text-sm font-bold text-white">🏛️ 宏观资金面与股债比</span>
                  {macroDec && (
                    <Badge
                      color={
                        macroDec.tone === 'red'
                          ? 'red'
                          : macroDec.tone === 'emerald'
                            ? 'green'
                            : macroDec.tone === 'amber'
                              ? 'amber'
                              : 'blue'
                      }
                    >
                      {macroDec.phase_label}
                    </Badge>
                  )}
                  {macro.available && (
                    <span className="font-mono text-xs text-zinc-300">
                      国家队分位 {macro.nt_ratio_pctile_250d?.toFixed(0)}% · 南向20日 {(macro.sb_net_20d_yi ?? 0) >= 0 ? '+' : ''}
                      {(macro.sb_net_20d_yi ?? 0).toFixed(0)}亿 · ERP {macro.erp_pct?.toFixed(2)}%
                    </span>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setShowMacroCard((v) => !v)}
                    className="rounded-md border border-zinc-700 bg-zinc-900 px-2.5 py-1 text-xs text-zinc-200 hover:border-zinc-500"
                  >
                    {showMacroCard ? '收起宏观 ▴' : '展开详情 ▾'}
                  </button>
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() =>
                      void handleSwitchConfig(
                        { enable_macro_dynamic_cap: !(cfg.enable_macro_dynamic_cap ?? true) },
                        (cfg.enable_macro_dynamic_cap ?? true) ? '关闭动态股仓联动' : '开启动态股仓联动'
                      )
                    }
                    className={`rounded-md border px-2.5 py-1 text-xs font-semibold transition ${
                      (cfg.enable_macro_dynamic_cap ?? true)
                        ? 'border-emerald-400/70 bg-emerald-500/20 text-emerald-200'
                        : 'border-zinc-700 bg-zinc-950/70 text-zinc-400 hover:border-zinc-500'
                    }`}
                  >
                    {(cfg.enable_macro_dynamic_cap ?? true) ? '● 动态股仓：开' : '○ 动态股仓：关'}
                  </button>
                  <button
                    type="button"
                    disabled={syncingMacro}
                    onClick={() => void handleSyncMacro()}
                    className="rounded-md border border-zinc-700 bg-zinc-950/70 px-2.5 py-1 text-xs text-zinc-200 transition hover:border-sky-400 hover:text-sky-200 disabled:opacity-50"
                  >
                    {syncingMacro ? '同步中…' : '同步宏观'}
                  </button>
                </div>
              </div>

              {showMacroCard && (macro.available && macroDec ? (
                <div className="mt-3 grid grid-cols-2 gap-3 lg:grid-cols-5">
                  <div className="rounded-md border border-zinc-800 bg-zinc-950/80 px-3.5 py-2.5">
                    <div className="text-xs text-zinc-300">国家队 250 日分位</div>
                    <div className="mt-1 font-mono text-xl font-bold text-amber-300">
                      {macro.nt_ratio_pctile_250d?.toFixed(1)}%
                    </div>
                    <div className="mt-0.5 font-mono text-xs text-zinc-400">
                      300ETF ¥{macro.hs300_top3_scale_yi?.toFixed(0)}亿
                    </div>
                  </div>

                  <div className="rounded-md border border-zinc-800 bg-zinc-950/80 px-3.5 py-2.5">
                    <div className="text-xs text-zinc-300">宽基 5 日净申购</div>
                    <div
                      className={`mt-1 font-mono text-xl font-bold ${
                        (macro.broad6_net_inflow_5d_yi ?? 0) >= 0 ? 'text-rose-400' : 'text-emerald-400'
                      }`}
                    >
                      {(macro.broad6_net_inflow_5d_yi ?? 0) >= 0 ? '+' : ''}
                      {macro.broad6_net_inflow_5d_yi?.toFixed(1)}亿
                    </div>
                    <div className="mt-0.5 font-mono text-xs text-zinc-400">
                      份额 {fmtSigned(macro.nt_share_chg_5d_pct, 2)}
                    </div>
                  </div>

                  <div className="rounded-md border border-zinc-800 bg-zinc-950/80 px-3.5 py-2.5">
                    <div className="text-xs text-zinc-300">南向 20 日净买</div>
                    <div
                      className={`mt-1 font-mono text-xl font-bold ${
                        macro.sb_hk_status === 'blocked'
                          ? 'text-emerald-400'
                          : macro.sb_hk_status === 'boosted'
                            ? 'text-rose-400'
                            : 'text-sky-300'
                      }`}
                    >
                      {(macro.sb_net_20d_yi ?? 0) >= 0 ? '+' : ''}
                      {(macro.sb_net_20d_yi ?? 0).toFixed(1)}亿
                    </div>
                    <div className="mt-0.5 text-xs text-zinc-400">
                      {macro.sb_hk_status === 'blocked'
                        ? '港科拦截'
                        : macro.sb_hk_status === 'boosted'
                          ? '港科加权'
                          : '港科放行'}
                    </div>
                  </div>

                  <div className="rounded-md border border-zinc-800 bg-zinc-950/80 px-3.5 py-2.5">
                    <div className="text-xs text-zinc-300">沪深300 ERP</div>
                    <div
                      className={`mt-1 font-mono text-xl font-bold ${
                        macroDec.erp_zone === 'overheated' ? 'text-red-400' : 'text-violet-300'
                      }`}
                    >
                      {macro.erp_pct?.toFixed(2)}%
                    </div>
                    <div className="mt-0.5 font-mono text-xs text-zinc-400">
                      PE {macro.hs300_pe_ttm?.toFixed(1)} · 债 {macro.cn_bond_10y?.toFixed(2)}%
                    </div>
                  </div>

                  <div className="rounded-md border border-zinc-800 bg-zinc-950/80 px-3.5 py-2.5">
                    <div className="text-xs text-zinc-300">进攻期股仓上限</div>
                    <div className="mt-1 font-mono text-xl font-bold text-emerald-300">
                      {cfg.effective_stock_budget_cap_pct ?? macroDec.effective_stock_cap_pct}%
                    </div>
                    <div className="mt-0.5 text-xs text-zinc-400">
                      {radar.is_offensive ? '进攻生效中' : '非进攻期锁 0%'}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="mt-2 text-xs text-amber-300">
                  {macro.error || '宏观国家队数据暂未同步，请点击右上角「同步宏观」。'}
                </div>
              ))}
            </div>
          )}

          {mode === 'desk_compact' ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800/80 bg-zinc-900/40 px-3 py-2 text-xs text-zinc-300">
              <div className="flex flex-wrap items-center gap-3">
                <span>
                  🎯 当前生效配置：
                  <b className="text-amber-300">{cfg.active_stock_mode}</b> +{' '}
                  <b className="text-cyan-300">{etf?.etf_core_label || 'AR4.8 Top2逆波'}</b>
                </span>
                {etf?.headline && <span className="text-zinc-400">· {etf.headline}</span>}
              </div>
              <div className="flex items-center gap-3 shrink-0">
                <Link to="/g3/signals" className="font-semibold text-amber-300 hover:text-amber-200">
                  展开 15 只 ETF 全景 & F2A/F3A 选股排雷 →
                </Link>
                <Link to="/g3/review?tab=accounts" className="font-medium text-sky-300 hover:text-sky-200">
                  账户与复盘 →
                </Link>
              </div>
            </div>
          ) : (
            <>
              {/* 1. 主引擎热切换控制台 + 近20日赚钱效应指示仪 */}
              <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-zinc-200">个股主引擎（随行情赚钱效应热切换）：</span>
                {radar.stock_mode_options.map((opt) => {
                  const active = cfg.active_stock_mode === opt.id
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      disabled={saving}
                      onClick={() => void handleSwitchConfig({ active_stock_mode: opt.id }, opt.short_label)}
                      title={opt.desc}
                      className={`rounded-md border px-2.5 py-1 text-xs font-medium transition ${
                        active
                          ? 'border-amber-400/70 bg-amber-500/20 text-amber-200'
                          : 'border-zinc-700 bg-zinc-950/70 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'
                      }`}
                    >
                      {active ? '● ' : ''}
                      {opt.short_label}
                    </button>
                  )
                })}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <span className="text-zinc-400">跨资产ETF底座：</span>
                {radar.etf_mode_options.map((opt) => {
                  const active = cfg.etf_core_mode === opt.id
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      disabled={saving}
                      onClick={() => void handleSwitchConfig({ etf_core_mode: opt.id }, opt.short_label)}
                      title={opt.desc}
                      className={`rounded-md border px-2 py-1 text-[11px] font-medium transition ${
                        active
                          ? 'border-cyan-400/70 bg-cyan-500/20 text-cyan-200'
                          : 'border-zinc-700 bg-zinc-950/70 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'
                      }`}
                    >
                      {opt.id === 'regime_focus' ? `AR4.8 AllVol_${Number(cfg.etf_vol_target_pct ?? 18)}% 逆波` : '#02 全天候跨类分散Top2'}
                    </button>
                  )
                })}
              </div>
            </div>

            {/* AR4.8 1 秒热回滚开关（AllVol_18% 波动控仓 / CleanDual 进攻 / 冰点透明白盒） */}
            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-zinc-800/80 pt-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-amber-300">AR4.8 增量引擎（1秒热回滚）：</span>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    const curVt = Number(cfg.etf_vol_target_pct ?? 18)
                    void handleSwitchConfig(
                      { etf_vol_target_pct: curVt > 0 ? 0 : 18 },
                      curVt > 0 ? '关闭AllVol(回退AR4.7)' : '开启AllVol_18%(AR4.8)'
                    )
                  }}
                  className={`rounded-md border px-2.5 py-1 text-[11px] font-medium transition ${
                    Number(cfg.etf_vol_target_pct ?? 18) > 0
                      ? 'border-cyan-400/70 bg-cyan-500/20 text-cyan-200'
                      : 'border-zinc-700 bg-zinc-950/70 text-zinc-400'
                  }`}
                >
                  {Number(cfg.etf_vol_target_pct ?? 18) > 0
                    ? `● AllVol_${Number(cfg.etf_vol_target_pct ?? 18)}% 波动控仓 ON`
                    : '○ AllVol 波动控仓已关（AR4.7）'}
                </button>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() =>
                    void handleSwitchConfig(
                      { enable_cleandual_offensive: !(cfg.enable_cleandual_offensive ?? true) },
                      (cfg.enable_cleandual_offensive ?? true)
                        ? '关闭CleanDual(回退AR4.6)'
                        : (Number(cfg.etf_vol_target_pct ?? 18) > 0 ? '开启CleanDual(AR4.8)' : '开启CleanDual(AR4.7)')
                    )
                  }
                  className={`rounded-md border px-2.5 py-1 text-[11px] font-medium transition ${
                    (cfg.enable_cleandual_offensive ?? true)
                      ? 'border-emerald-400/70 bg-emerald-500/20 text-emerald-200'
                      : 'border-zinc-700 bg-zinc-950/70 text-zinc-400'
                  }`}
                >
                  {(cfg.enable_cleandual_offensive ?? true) ? '● CleanDual 进攻双引擎 ON' : '○ CleanDual 进攻已关（AR4.6）'}
                </button>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() =>
                    void handleSwitchConfig(
                      { enable_panic_whitebox: !(cfg.enable_panic_whitebox ?? true) },
                      (cfg.enable_panic_whitebox ?? true) ? '关闭冰点透明白盒' : '开启冰点透明白盒'
                    )
                  }
                  className={`rounded-md border px-2.5 py-1 text-[11px] font-medium transition ${
                    (cfg.enable_panic_whitebox ?? true)
                      ? 'border-blue-400/70 bg-blue-500/20 text-blue-200'
                      : 'border-zinc-700 bg-zinc-950/70 text-zinc-400'
                  }`}
                >
                  {(cfg.enable_panic_whitebox ?? true) ? '● 冰点透明白盒 ON' : '○ 冰点透明白盒已关'}
                </button>
              </div>
              <div className="flex items-center gap-1.5 text-[11px] text-zinc-400">
                <span>进攻注入权重 α：</span>
                {[0.4, 0.6, 0.8].map((a) => {
                  const curA = Number(cfg.cleandual_alpha ?? 0.6)
                  const active = Math.abs(curA - a) < 0.01
                  return (
                    <button
                      key={a}
                      type="button"
                      disabled={saving}
                      onClick={() => void handleSwitchConfig({ cleandual_alpha: a }, `CleanDual α=${a.toFixed(2)}`)}
                      className={`rounded border px-2 py-0.5 font-mono ${
                        active
                          ? 'border-amber-400/70 bg-amber-500/20 text-amber-200'
                          : 'border-zinc-700 bg-zinc-950 text-zinc-400 hover:text-zinc-200'
                      }`}
                    >
                      {a.toFixed(2)}
                    </button>
                  )
                })}
              </div>
            </div>

            {/* 近 20 日双线赚钱效应监测 */}
            {me && (
              <div className="mt-2.5 grid grid-cols-1 gap-2 border-t border-zinc-800/80 pt-2.5 lg:grid-cols-12">
                <div className="flex flex-wrap items-center gap-3 lg:col-span-5 font-mono text-[11px]">
                  <span className="text-zinc-400">近20日赚钱效应 ({me.window}):</span>
                  <span className={(me.f2a.avg_5d_ret_pct ?? 0) >= 0 ? 'text-rose-300' : 'text-emerald-300'}>
                    F2A趋势 5日均 <b>{fmtSigned(me.f2a.avg_5d_ret_pct)}</b> (胜{me.f2a.win_rate_pct ?? '—'}% · {me.f2a.samples}笔)
                  </span>
                  <span className={(me.f3a.avg_5d_ret_pct ?? 0) >= 0 ? 'text-rose-300' : 'text-emerald-300'}>
                    F3A回踩 5日均 <b>{fmtSigned(me.f3a.avg_5d_ret_pct)}</b> (胜{me.f3a.win_rate_pct ?? '—'}% · {me.f3a.samples}笔)
                  </span>
                </div>
                <div className="lg:col-span-7 text-zinc-300">
                  🧭 <span className="text-zinc-200">{me.headline}</span>
                </div>
              </div>
            )}
          </div>

          {/* 2. #01 / #02 跨资产 ETF 轮动指令 */}
          <div className="rounded-lg border border-cyan-500/35 bg-cyan-950/15 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-bold text-white">
                  🌐 跨资产全天候 ETF 引擎（{etf?.etf_core_label || cfg.etf_core_mode}）
                </span>
                <Badge color="blue">
                  今日 ETF 资金预算：{etf?.etf_total_budget_pct ?? 100}%
                  {radar.is_offensive ? '（含个股未满槽闲置现金）' : '（非进攻期满额承接）'}
                </Badge>
                {Number(etf?.etf_vol_target_pct ?? 18) > 0 && (
                  <Badge color="emerald">
                    AllVol_{Number(etf?.etf_vol_target_pct ?? 18)}% 控仓
                    {(etf?.vol_parked_pct ?? 0) > 0 ? ` · 超额波动${etf?.vol_parked_pct}%泊入${etf?.vol_parked_mode === 'f3_cash_park' ? 'F3现金' : '国债'}` : ''}
                  </Badge>
                )}
                {etf?.latest_date && (
                  <span className="font-mono text-[11px] text-zinc-400">数据截止 {etf.latest_date}</span>
                )}
                {(() => {
                  const sbVal = etf?.sb_net_20d_yi ?? macro?.sb_net_20d_yi
                  const sbStatus = etf?.sb_hk_status ?? macro?.sb_hk_status
                  if (sbVal == null) return null
                  const sbTxt = `${sbVal >= 0 ? '+' : ''}${sbVal.toFixed(1)}亿`
                  if (sbStatus === 'blocked') {
                    return (
                      <Badge color="red">
                        南向20日 {sbTxt} · 港科(513180/513050)拦截中
                      </Badge>
                    )
                  }
                  if (sbStatus === 'boosted') {
                    return (
                      <Badge color="amber">
                        南向20日 {sbTxt} · 港科+25%加权
                      </Badge>
                    )
                  }
                  return (
                    <Badge color="zinc">
                      南向20日 {sbTxt} · 港科放行
                    </Badge>
                  )
                })()}
              </div>
              <span className="text-[11px] text-zinc-400">
                合格门槛：站上 MA20 且 20日动量 &gt; 0%（恒生科技/中概互联另须南向20日 ≥ 0）
              </span>
            </div>

            {etf?.available ? (
              <>
                <p className="mt-1.5 text-zinc-200">{etf.headline}</p>
                {etf.targets.length === 0 && etf.fallback_mode === 'cash_defense' && (
                  <div className="mt-2.5 flex flex-col justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-950/20 p-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <span className="font-semibold text-amber-200">
                        🛡️ F3 分层避险 · 现金 / 国债逆回购 / 短融货基
                      </span>
                      <Badge color="amber">建议现金留存 {etf.cash_defense_pct ?? etf.etf_total_budget_pct ?? 100}%</Badge>
                    </div>
                    <div className="text-[11px] text-amber-100/80">
                      全池跨资产及十年国债(511260)均处于弱势（20日动量 ≤ 0），已自动拦截硬买破位国债；建议空仓持现金、做国债逆回购或配置场内短融/货币 ETF 等待趋势修复。
                    </div>
                  </div>
                )}

                {etf.universe.length > 0 && (() => {
                  const targetWeightMap = new Map(etf.targets.map((t) => [t.ts_code, t.account_weight_pct]))
                  return (
                    <div className="mt-3 overflow-x-auto rounded-md border border-zinc-800 bg-zinc-950/70">
                      <Table dense>
                        <TableHead>
                          <TableRow>
                            <TableHeader>标的</TableHeader>
                            <TableHeader>大类</TableHeader>
                            <TableHeader>最新价</TableHeader>
                            <TableHeader>当日</TableHeader>
                            <TableHeader>10日</TableHeader>
                            <TableHeader>20日波动</TableHeader>
                            <TableHeader>风险调整动量</TableHeader>
                            <TableHeader>20日动量</TableHeader>
                            <TableHeader>距MA20</TableHeader>
                            <TableHeader>合格状态</TableHeader>
                          </TableRow>
                        </TableHead>
                        <TableBody>
                          {etf.universe.map((u) => {
                            const displayPx = u.live_price != null && u.live_price > 0 ? u.live_price : u.close
                            const displayChg = u.live_change_pct != null ? u.live_change_pct : u.ret_1d_pct
                            const ma20GapPct = u.ma20 > 0 ? ((displayPx - u.ma20) / u.ma20) * 100 : null
                            const pxTitle = u.is_live_quote
                              ? `实时价 ${displayPx.toFixed(3)}（${u.live_quote_ts || '盘中'}） · 昨收 ${u.close.toFixed(3)}`
                              : `日线收盘价（${u.trade_date}）`
                            const targetWeight = targetWeightMap.get(u.ts_code)
                            const isHkTech = Boolean(u.is_hk_tech || u.code === '513180' || u.code === '513050')
                            const sbVal = etf?.sb_net_20d_yi ?? macro?.sb_net_20d_yi
                            const failReasons: string[] = []
                            if (!u.above_ma20) failReasons.push('破MA20')
                            if (u.ret_20d_pct <= 0) failReasons.push('20日≤0')
                            if (u.sb_filtered) failReasons.push('南向拦截')

                            let statusLabel = '合格趋势'
                            let statusColor: 'emerald' | 'amber' | 'red' | 'zinc' = 'emerald'
                            let statusTitle = '满足站上MA20、20日动量>0且未被南向拦截'
                            if (!u.eligible) {
                              statusLabel = failReasons.length > 0 ? failReasons.join(' · ') : '未达标'
                              statusColor = u.sb_filtered ? 'red' : 'zinc'
                              statusTitle = `未达标原因：${statusLabel}`
                            } else if (!radar.is_offensive && u.asset_class === 'cn_broad') {
                              statusLabel = '非进攻不选宽基'
                              statusColor = 'zinc'
                              statusTitle = '趋势合格，但当前处于非进攻防守期，系统排除A股宽基'
                            }

                            return (
                              <TableRow key={u.ts_code}>
                                <TableCell className="whitespace-nowrap font-medium text-zinc-100">
                                  <span className="inline-flex items-center gap-1.5">
                                    <span>
                                      {u.name} <span className="font-mono text-zinc-400">{u.code}</span>
                                    </span>
                                    {targetWeight != null && (
                                      <Badge color="emerald">目标 {targetWeight}%</Badge>
                                    )}
                                  </span>
                                </TableCell>
                                <TableCell className="whitespace-nowrap text-zinc-300">{u.asset_class_label}</TableCell>
                                <TableCell className="whitespace-nowrap font-mono" title={pxTitle}>
                                  {displayPx.toFixed(3)}
                                </TableCell>
                                <TableCell
                                  className={`whitespace-nowrap font-mono ${displayChg >= 0 ? 'text-rose-300' : 'text-emerald-300'}`}
                                  title={pxTitle}
                                >
                                  {fmtSigned(displayChg)}
                                </TableCell>
                                <TableCell className="whitespace-nowrap font-mono">{fmtSigned(u.ret_10d_pct)}</TableCell>
                                <TableCell className="whitespace-nowrap font-mono text-zinc-400">{u.vol_20d_pct}%</TableCell>
                                <TableCell className="whitespace-nowrap font-mono">{u.risk_adj_mom.toFixed(2)}</TableCell>
                                <TableCell className={`whitespace-nowrap font-mono font-semibold ${u.ret_20d_pct > 0 ? 'text-amber-300' : 'text-zinc-400'}`}>
                                  {fmtSigned(u.ret_20d_pct)}
                                </TableCell>
                                <TableCell
                                  className={`whitespace-nowrap font-mono font-semibold ${
                                    ma20GapPct != null && ma20GapPct > 0 ? 'text-emerald-300' : 'text-zinc-400'
                                  }`}
                                  title={u.ma20 > 0 ? `MA20: ${u.ma20.toFixed(3)} · ${pxTitle}` : undefined}
                                >
                                  {fmtSigned(ma20GapPct)}
                                </TableCell>
                                <TableCell className="whitespace-nowrap" title={statusTitle}>
                                  <div className="inline-flex items-center gap-1.5">
                                    <Badge color={statusColor}>{statusLabel}</Badge>
                                    {isHkTech && (
                                      u.sb_filtered ? (
                                        <span
                                          className="rounded bg-red-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-red-200 ring-1 ring-red-500/40"
                                          title={`南向20日净买 ${sbVal != null ? `${sbVal.toFixed(1)}亿` : '<0'}，已硬拦截港科买入`}
                                        >
                                          南向拦截
                                        </span>
                                      ) : u.sb_boosted ? (
                                        <span
                                          className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-200 ring-1 ring-amber-500/40"
                                          title={`南向20日净买 ${sbVal != null ? `+${sbVal.toFixed(1)}亿` : '≥600亿'}，港科得分享 +25% 加权`}
                                        >
                                          南向+25%
                                        </span>
                                      ) : (
                                        <span
                                          className="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium text-sky-200 ring-1 ring-sky-500/30"
                                          title={`南向20日净买 ${sbVal != null ? `${sbVal >= 0 ? '+' : ''}${sbVal.toFixed(1)}亿` : '≥0'}，未触发南向拦截`}
                                        >
                                          南向放行
                                        </span>
                                      )
                                    )}
                                  </div>
                                </TableCell>
                              </TableRow>
                            )
                          })}
                        </TableBody>
                      </Table>
                    </div>
                  )
                })()}
              </>
            ) : (
              <div className="mt-2 text-amber-300">{etf?.error || 'ETF 雷达暂不可用'}</div>
            )}
          </div>

          {/* 3. F2A（业绩趋势主升）& F3A（绩优高增回踩低吸）双选股雷达 */}
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/70 p-4 text-sm">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-base font-bold text-white">🎯 AR4.8 基本面业绩 × CleanDual / 冰点白盒双选股雷达</span>
                <Badge color={radar.is_offensive ? 'emerald' : 'red'}>
                  {radar.is_offensive
                    ? `进攻期开放 · 个股预算 ${cfg.stock_budget_cap_pct}%（${cfg.max_slots}槽，每行业限1只）`
                    : '非进攻期锁定 · 个股预算 0%（仅作备选观察池）'}
                </Badge>
                {sr?.latest_date && (
                  <span className="font-mono text-xs text-zinc-400">
                    公告日对齐截止 {sr.latest_date} · 业绩排雷盾已启用
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={screeningRunning || !sr?.available || unscreenedCodes.length === 0}
                  onClick={() => void handleTriggerAiScreening(false)}
                  title={
                    unscreenedCodes.length > 0
                      ? `为当前 ${unscreenedCodes.length} 只待排雷标的触发 AI 公告/减持/业绩深度排雷`
                      : '当前列表标的均已完成排雷'
                  }
                  className={`rounded-md border px-3 py-1.5 text-sm font-semibold transition ${
                    screeningRunning
                      ? 'border-cyan-400/70 bg-cyan-500/20 text-cyan-200 cursor-wait'
                      : unscreenedCodes.length > 0
                        ? 'border-amber-400 bg-amber-500/25 text-amber-100 hover:bg-amber-500/35'
                        : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300 opacity-85'
                  }`}
                >
                  {screeningRunning
                    ? `⏳ AI排雷中 (${screeningTargetCodes.length || unscreenedCodes.length}只)…`
                    : unscreenedCodes.length > 0
                      ? `⚡ 一键排雷 (${unscreenedCodes.length})`
                      : '✅ 已全部排雷'}
                </button>
                <button
                  type="button"
                  onClick={() => setStockTab('exec')}
                  className={`rounded-md border px-3 py-1.5 text-sm font-medium ${
                    stockTab === 'exec'
                      ? 'border-amber-400/70 bg-amber-500/20 text-amber-200'
                      : 'border-zinc-700 bg-zinc-900 text-zinc-400 hover:text-zinc-200'
                  }`}
                >
                  优先执行队列 ({sr?.exec_queue?.length ?? 0})
                </button>
                <button
                  type="button"
                  onClick={() => setStockTab('f2a')}
                  className={`rounded-md border px-3 py-1.5 text-sm font-medium ${
                    stockTab === 'f2a'
                      ? 'border-emerald-400/70 bg-emerald-500/20 text-emerald-200'
                      : 'border-zinc-700 bg-zinc-900 text-zinc-400 hover:text-zinc-200'
                  }`}
                >
                  F2A 业绩趋势主升 ({sr?.f2a_total_hits ?? 0})
                </button>
                <button
                  type="button"
                  onClick={() => setStockTab('f3a')}
                  className={`rounded-md border px-3 py-1.5 text-sm font-medium ${
                    stockTab === 'f3a'
                      ? 'border-blue-400/70 bg-blue-500/20 text-blue-200'
                      : 'border-zinc-700 bg-zinc-900 text-zinc-400 hover:text-zinc-200'
                  }`}
                >
                  F3A 绩优回踩低吸 ({sr?.f3a_total_hits ?? 0})
                </button>
              </div>
            </div>

            {!radar.is_offensive && (
              <div className="mt-2.5 rounded-md border border-amber-500/35 bg-amber-950/20 px-3.5 py-2 text-sm text-amber-200">
                🔒 当前大盘处于非进攻期（{radar.regime}）：个股仓位预算为 0%，下方名单仅作储备观察；实际下单请统一在「实战交易台」执行。
              </div>
            )}

            {screeningStatusMsg && (
              <div
                className={`mt-2.5 rounded-md border px-3.5 py-2 text-xs ${
                  screeningStatusTone === 'success'
                    ? 'border-emerald-500/40 bg-emerald-950/25 text-emerald-200'
                    : screeningStatusTone === 'warn'
                      ? 'border-amber-500/40 bg-amber-950/25 text-amber-200'
                      : 'border-cyan-500/40 bg-cyan-950/25 text-cyan-200'
                }`}
              >
                {screeningStatusMsg}
              </div>
            )}

            {sr?.available ? (
              activeRows.length === 0 ? (
                <div className="py-5 text-center text-sm text-zinc-400">
                  {stockTab === 'f3a'
                    ? '今日暂无同时满足「高增长高ROE + 中期多头 + 缩量回踩MA10且当日收阳 >+0.5%」的 F3A 严格买点（宁缺毋滥）。'
                    : '今日暂无满足严格业绩 + 趋势共振门槛的候选标的。'}
                </div>
              ) : (
                <div className="mt-3 overflow-x-auto">
                  <Table dense>
                    <TableHead>
                      <TableRow>
                        <TableHeader>槽位 / 来源</TableHeader>
                        <TableHeader>标的 & 行业</TableHeader>
                        <TableHeader>AR4.8 因子归因</TableHeader>
                        <TableHeader>现价 / 当日 / 20日</TableHeader>
                        <TableHeader>公告日 & 业绩</TableHeader>
                        <TableHeader>排雷情况</TableHeader>
                        <TableHeader>均额 / MA10乖离</TableHeader>
                        <TableHeader>硬止损(-10%)</TableHeader>
                        {onAddWatchlist && <TableHeader>操作</TableHeader>}
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {activeRows.map((row) => {
                        const light = String(row.ai_risk_light || 'unknown').toLowerCase()
                        const isBlocked = Boolean(row.ai_hard_blocked) || light === 'red'
                        const isYellow = !isBlocked && light === 'yellow'
                        const isGreen = !isBlocked && light === 'green'
                        const screenLabel = isBlocked
                          ? light === 'yellow'
                            ? '🔴 黄灯禁买'
                            : '🔴 红灯禁买'
                          : isYellow
                            ? '🟡 黄灯慎买'
                            : isGreen
                              ? '🟢 绿灯通过'
                              : '⚪ 待排雷'
                        const screenColor: 'red' | 'amber' | 'emerald' | 'zinc' = isBlocked
                          ? 'red'
                          : isYellow
                            ? 'amber'
                            : isGreen
                              ? 'emerald'
                              : 'zinc'
                        const screenNote = isBlocked
                          ? row.ai_block_reason || row.ai_risk_flags?.[0] || row.ai_thesis || 'AI排雷严格版一票否决'
                          : isYellow
                            ? row.ai_risk_flags?.[0] || row.ai_thesis || '存在提示项，降权排在绿灯之后'
                            : isGreen
                              ? row.ai_thesis || '基本面与公告无明显雷点'
                              : '尚未覆盖深度排雷，买前请核对公告'
                        const screenTooltip = [
                          row.ai_block_reason,
                          ...(row.ai_risk_flags || []),
                          row.ai_thesis,
                        ]
                          .filter(Boolean)
                          .join('\n')
                        return (
                        <TableRow key={`${stockTab}-${row.ts_code}`} className={isBlocked ? 'bg-red-950/15' : undefined}>
                          <TableCell className="whitespace-nowrap">
                            <div className="flex items-center gap-1.5">
                              {row.ai_hard_blocked ? (
                                <Badge color="red" title={row.ai_block_reason || 'AI排雷严格版禁买'}>
                                  AI禁买
                                </Badge>
                              ) : row.industry_duplicate ? (
                                <Badge color="zinc">同业跳过</Badge>
                              ) : row.slot_rank && row.slot_rank <= cfg.max_slots ? (
                                <Badge color={radar.is_offensive ? 'emerald' : 'amber'}>#{row.slot_rank}槽</Badge>
                              ) : (
                                <Badge color="zinc">备选</Badge>
                              )}
                              <Badge
                                color={
                                  row.source_engine === 'BOTH'
                                    ? 'amber'
                                    : row.source_engine === 'F2A'
                                      ? 'emerald'
                                      : 'blue'
                                }
                              >
                                {row.source_label}
                              </Badge>
                            </div>
                          </TableCell>
                          <TableCell className="whitespace-nowrap">
                            <div className="text-sm font-semibold text-white">
                              {row.name} <span className="font-mono text-zinc-400">{row.code}</span>
                            </div>
                            <div className="text-xs text-zinc-400">
                              {row.industry} · 终分 {row.score}
                              {row.ar47_base_score != null ? ` (基线 ${row.ar47_base_score})` : ''}
                            </div>
                          </TableCell>
                          <TableCell className="whitespace-nowrap font-mono text-xs">
                            {row.ar47_cleandual_pct != null ? (
                              <>
                                <div className="text-amber-300">
                                  CleanDual {row.ar47_cleandual_pct.toFixed(1)}%
                                </div>
                                <div className="text-[11px] text-zinc-400">
                                  MSE {row.ar47_base60_pct != null ? `${row.ar47_base60_pct.toFixed(0)}%` : '—'} · Rnk{' '}
                                  {row.ar47_ranker_pct != null ? `${row.ar47_ranker_pct.toFixed(0)}%` : '—'}
                                  {row.ar47_deduct_ratio != null ? ` · 扣非 ${(row.ar47_deduct_ratio * 100).toFixed(0)}%` : ''}
                                </div>
                              </>
                            ) : (
                              <>
                                <div className="text-sky-300">
                                  量价corr {row.corr_pv_5d != null ? row.corr_pv_5d.toFixed(2) : '—'}
                                </div>
                                <div className="text-[11px] text-zinc-400">
                                  {radar.is_panic_ab_active ? '冰点透明白盒(ROE+负量价)' : '基础排序'}
                                </div>
                              </>
                            )}
                          </TableCell>
                          <TableCell
                            className="whitespace-nowrap font-mono text-sm"
                            title={
                              row.is_live_quote
                                ? `实时价 ¥${(row.live_price ?? row.close).toFixed(2)}（${row.live_quote_ts || '盘中'}） · 昨收 ¥${row.close.toFixed(2)}`
                                : `日线收盘价 ¥${row.close.toFixed(2)}`
                            }
                          >
                            {(() => {
                              const livePx = row.live_price != null && row.live_price > 0 ? row.live_price : row.close
                              const liveChg = row.live_change_pct != null ? row.live_change_pct : row.ret_1d_pct
                              return (
                                <>
                                  <div className="text-zinc-100">
                                    ¥{livePx.toFixed(2)}{' '}
                                    <span className={liveChg >= 0 ? 'text-rose-300' : 'text-emerald-300'}>
                                      {fmtSigned(liveChg)}
                                    </span>
                                  </div>
                                  <div className="text-xs text-zinc-400">
                                    20日 {fmtSigned(row.ret_20d_pct)} · RS {fmtSigned(row.rs_20d_pct)}
                                  </div>
                                </>
                              )
                            })()}
                          </TableCell>
                          <TableCell className="whitespace-nowrap font-mono text-sm">
                            <div className="text-emerald-300">
                              净利 {fmtSigned(row.net_profit_yoy_pct, 1)} · 营收 {fmtSigned(row.revenue_yoy_pct, 1)} · ROE {row.roe_pct ?? '—'}%
                            </div>
                            <div className="text-xs text-zinc-400">
                              公告日 {row.notice_date}（报告期 {row.report_date}）
                            </div>
                          </TableCell>
                          <TableCell className="max-w-xs whitespace-normal" title={screenTooltip || screenNote}>
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Badge color={screenColor}>{screenLabel}</Badge>
                              {light === 'unknown' && screeningRunning && screeningTargetCodes.includes(row.code) && (
                                <Badge color="cyan">排雷中…</Badge>
                              )}
                              {row.ai_catalyst_score != null && (
                                <span className="font-mono text-xs text-zinc-300">
                                  催化 {row.ai_catalyst_score}/5
                                </span>
                              )}
                            </div>
                            <div
                              className={`mt-1 line-clamp-2 text-xs leading-snug ${
                                isBlocked
                                  ? 'text-red-300'
                                  : isYellow
                                    ? 'text-amber-200'
                                    : isGreen
                                      ? 'text-zinc-300'
                                      : 'text-zinc-400'
                              }`}
                            >
                              {screenNote}
                            </div>
                          </TableCell>
                          <TableCell className="whitespace-nowrap font-mono text-sm text-zinc-300">
                            <div>{row.amt_20d_yi.toFixed(1)}亿/日</div>
                            <div className="text-xs text-zinc-400">
                              MA10乖离 {fmtSigned(row.ma10_bias_pct)} · 量比 {row.vol_ratio_20d.toFixed(2)}
                            </div>
                          </TableCell>
                          <TableCell className="whitespace-nowrap font-mono text-sm text-amber-300">
                            ¥{row.stop_loss_price.toFixed(2)}
                          </TableCell>
                          {onAddWatchlist && (
                            <TableCell className="whitespace-nowrap">
                              <Button outline onClick={() => onAddWatchlist(row.code, row.name)}>
                                +观察池
                              </Button>
                            </TableCell>
                          )}
                        </TableRow>
                        )
                      })}
                    </TableBody>
                  </Table>
                </div>
              )
            ) : (
              <div className="mt-2 text-amber-300">{sr?.error || '双选股雷达暂不可用'}</div>
            )}
          </div>
            </>
          )}
        </div>
      )}
    </Card>
  )
}
