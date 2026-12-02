import { useCallback, useEffect, useMemo, useState } from 'react'
import { Badge } from '@/components/catalyst/badge'
import { Button } from '@/components/catalyst/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/catalyst/table'
import { Card, PageHeader, SectionTitle } from '@/components/ui'
import {
  getG3StrategyHealth,
  refreshG3StrategyHealth,
  type G3StrategyHealthReport,
  type HealthLight,
} from '@/api/g3'

const fmtSigned = (v?: number | null, digits = 2, suffix = '%'): string => {
  if (v == null || !Number.isFinite(Number(v))) return '—'
  const n = Number(v)
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}${suffix}`
}

/** A股配色规范：红涨绿跌 */
const pnlColor = (v?: number | null): string => {
  if (v == null || !Number.isFinite(Number(v))) return 'text-zinc-400'
  const n = Number(v)
  if (n > 0) return 'text-rose-400'
  if (n < 0) return 'text-emerald-400'
  return 'text-zinc-300'
}

const lightBadgeColor = (light: HealthLight | string): 'emerald' | 'amber' | 'rose' | 'zinc' => {
  if (light === 'green') return 'emerald'
  if (light === 'yellow') return 'amber'
  if (light === 'red') return 'rose'
  return 'zinc'
}

const lightLabel = (light: HealthLight | string): string => {
  if (light === 'green') return '绿灯 · 健康'
  if (light === 'yellow') return '黄灯 · 预警'
  if (light === 'red') return '红灯 · 熔断'
  return '待积累'
}

interface LineDef {
  key: string
  label: string
  color: string
  width?: number
  dashed?: boolean
}

function MultiLineSvgChart({
  data,
  xKey,
  lines,
  height = 240,
  zeroLine = false,
  ySuffix = '',
  yDigits = 2,
}: {
  data: Array<Record<string, unknown>>
  xKey: string
  lines: LineDef[]
  height?: number
  zeroLine?: boolean
  ySuffix?: string
  yDigits?: number
}) {
  if (!data || data.length < 2) {
    return <div className="py-10 text-center text-xs text-zinc-500">暂无足够序列数据</div>
  }

  const W = 980
  const H = height
  const padL = 58
  const padR = 20
  const padT = 18
  const padB = 30
  const plotW = W - padL - padR
  const plotH = H - padT - padB

  let minV = zeroLine ? 0 : Infinity
  let maxV = zeroLine ? 0 : -Infinity
  for (const row of data) {
    for (const ln of lines) {
      const v = Number(row[ln.key])
      if (Number.isFinite(v)) {
        if (v < minV) minV = v
        if (v > maxV) maxV = v
      }
    }
  }
  if (!Number.isFinite(minV) || !Number.isFinite(maxV) || Math.abs(maxV - minV) < 1e-6) {
    minV = -1
    maxV = 1
  }
  const margin = (maxV - minV) * 0.1
  minV -= margin
  maxV += margin

  const xOf = (idx: number) => padL + (idx / Math.max(1, data.length - 1)) * plotW
  const yOf = (val: number) => padT + ((maxV - val) / Math.max(1e-9, maxV - minV)) * plotH

  const gridVals = Array.from({ length: 5 }, (_, i) => minV + ((maxV - minV) * i) / 4)
  const xTickIdxs = [0, Math.floor(data.length / 3), Math.floor((data.length * 2) / 3), data.length - 1]

  return (
    <div className="w-full overflow-x-auto">
      <div className="mb-2 flex flex-wrap items-center gap-3 text-xs">
        {lines.map((s) => (
          <span key={s.key} className="inline-flex items-center gap-1.5 text-zinc-200">
            <span
              className="inline-block h-0.5 w-4 rounded"
              style={{
                backgroundColor: s.color,
                borderTop: s.dashed ? `2px dashed ${s.color}` : undefined,
              }}
            />
            {s.label}
          </span>
        ))}
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full min-w-[680px]">
        {gridVals.map((gv, i) => {
          const y = yOf(gv)
          return (
            <g key={i}>
              <line x1={padL} y1={y} x2={W - padR} y2={y} stroke="#27272a" strokeWidth={1} />
              <text x={padL - 8} y={y + 4} textAnchor="end" fill="#a1a1aa" fontSize={10}>
                {gv.toFixed(yDigits)}
                {ySuffix}
              </text>
            </g>
          )
        })}
        {zeroLine && minV <= 0 && maxV >= 0 && (
          <line x1={padL} y1={yOf(0)} x2={W - padR} y2={yOf(0)} stroke="#71717a" strokeWidth={1.2} strokeDasharray="4 4" />
        )}
        {lines.map((ln) => {
          const pts: string[] = []
          data.forEach((row, idx) => {
            const v = row[ln.key]
            if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
              pts.push(`${xOf(idx).toFixed(1)},${yOf(Number(v)).toFixed(1)}`)
            }
          })
          if (pts.length < 2) return null
          return (
            <polyline
              key={ln.key}
              fill="none"
              stroke={ln.color}
              strokeWidth={ln.width ?? 2}
              strokeDasharray={ln.dashed ? '5 4' : undefined}
              points={pts.join(' ')}
            />
          )
        })}
        {xTickIdxs.map((idx, i) => {
          const raw = String(data[idx]?.[xKey] ?? '')
          return (
            <text key={i} x={xOf(idx)} y={H - 8} textAnchor="middle" fill="#a1a1aa" fontSize={10}>
              {raw.slice(0, 10)}
            </text>
          )
        })}
      </svg>
    </div>
  )
}

export default function G3StrategyHealth() {
  const [data, setData] = useState<G3StrategyHealthReport | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [riskMode, setRiskMode] = useState<'raw' | 'shielded'>('raw')
  const [chartView, setChartView] = useState<string>('top4')
  const [tableFilter, setTableFilter] = useState<string>('all')
  const [sortBy, setSortBy] = useState<string>('ret_60d_pct')
  const [pinnedKeys, setPinnedKeys] = useState<string[]>([])
  const [inspectId, setInspectId] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await getG3StrategyHealth(false)
      setData(res)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : '加载策略生命体征报告失败')
    } finally {
      setLoading(false)
    }
  }, [])

  const onRefresh = useCallback(async () => {
    setRefreshing(true)
    setError(null)
    try {
      const res = await refreshG3StrategyHealth()
      setData(res)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : '重算策略生命体征失败')
    } finally {
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const togglePinCurve = useCallback((ck?: string) => {
    if (!ck) return
    setPinnedKeys((prev) => (prev.includes(ck) ? prev.filter((k) => k !== ck) : [...prev, ck]))
  }, [])

  const getMetric = useCallback(
    (r: NonNullable<G3StrategyHealthReport['shadow_bench']>['rows'][number]) => {
      const sh = riskMode === 'shielded' && r.role === 'bench'
      return {
        ret20: sh ? r.shielded_ret_20d_pct : r.ret_20d_pct,
        ret60: sh ? r.shielded_ret_60d_pct : r.ret_60d_pct,
        ret120: sh ? r.shielded_ret_120d_pct : r.ret_120d_pct,
        ret1y: sh ? (r.shielded_ret_1y_pct ?? r.ret_1y_pct) : r.ret_1y_pct,
        maxDd1y: sh ? (r.shielded_max_dd_1y_pct ?? r.max_dd_1y_pct) : r.max_dd_1y_pct,
        calmar1y: sh ? r.shielded_calmar_1y : r.calmar_1y,
        excB0_60: sh ? r.shielded_excess_vs_b0_60d_pct : r.excess_vs_b0_60d_pct,
      }
    },
    [riskMode],
  )

  const chartLines = useMemo<LineDef[]>(() => {
    const rows = data?.shadow_bench?.rows || []
    if (rows.length === 0) return []
    const baseKeys = new Set(['ar47', 'b0'])
    const benchRows = rows
      .filter((r) => r.role === 'bench')
      .sort((a, b) => (getMetric(b).ret60 ?? -999) - (getMetric(a).ret60 ?? -999))
    const selectedKeys = new Set<string>(baseKeys)

    if (chartView === 'top4') {
      benchRows.slice(0, 4).forEach((r) => {
        if (r.curve_key) selectedKeys.add(r.curve_key)
      })
      selectedKeys.add('eq')
    } else if (chartView === 'all') {
      rows.forEach((r) => {
        if (r.curve_key) selectedKeys.add(r.curve_key)
      })
    } else {
      benchRows
        .filter((r) => r.category === chartView)
        .forEach((r) => {
          if (r.curve_key) selectedKeys.add(r.curve_key)
        })
      selectedKeys.add('eq')
    }

    pinnedKeys.forEach((k) => selectedKeys.add(k))

    const toLine = (r: (typeof rows)[number]): LineDef => {
      const ck = r.curve_key || r.id
      const isActive = r.role === 'active'
      const isB0 = r.role === 'baseline'
      const isDashed = r.role === 'defense_alt' || r.role === 'market'
      return {
        key: ck,
        label: r.name,
        color: r.color || '#38bdf8',
        width: isActive ? 3.0 : isB0 ? 2.5 : isDashed ? 1.5 : 1.9,
        dashed: isDashed,
      }
    }

    return rows.filter((r) => selectedKeys.has(r.curve_key || r.id)).map(toLine)
  }, [data, chartView, pinnedKeys, getMetric])

  const filteredRows = useMemo(() => {
    const rows = data?.shadow_bench?.rows || []
    const baseRows = rows.filter((r) => r.role !== 'bench')
    let benchRows = rows.filter((r) => r.role === 'bench')

    if (tableFilter === 'ready') {
      benchRows = benchRows.filter((r) => r.ready_to_promote)
    } else if (tableFilter !== 'all') {
      benchRows = benchRows.filter((r) => r.category === tableFilter)
    }

    const numVal = (v?: number | null, fallback = -9999) => (v != null && Number.isFinite(v) ? v : fallback)
    benchRows = [...benchRows].sort((a, b) => {
      const ma = getMetric(a)
      const mb = getMetric(b)
      if (sortBy === 'ret_20d_pct') return numVal(mb.ret20) - numVal(ma.ret20)
      if (sortBy === 'ret_1y_pct') return numVal(mb.ret1y) - numVal(ma.ret1y)
      if (sortBy === 'calmar_1y') return numVal(mb.calmar1y) - numVal(ma.calmar1y)
      if (sortBy === 'excess_vs_b0_60d_pct') return numVal(mb.excB0_60) - numVal(ma.excB0_60)
      if (sortBy === 'max_dd_1y_pct') return numVal(ma.maxDd1y, 9999) - numVal(mb.maxDd1y, 9999)
      if (sortBy === 'corr_with_ar48') return numVal(a.corr_with_ar48, 9999) - numVal(b.corr_with_ar48, 9999)
      return numVal(mb.ret60) - numVal(ma.ret60)
    })

    return tableFilter === 'all' ? [...baseRows, ...benchRows] : benchRows
  }, [data, tableFilter, sortBy, getMetric])

  const inspectedRow = useMemo(() => {
    if (!inspectId || !data?.shadow_bench?.rows) return null
    return data.shadow_bench.rows.find((r) => r.id === inspectId) || null
  }, [data, inspectId])

  const inspectedDiag = useMemo(() => {
    if (!inspectId || !data?.shadow_bench?.diagnostics) return null
    return data.shadow_bench.diagnostics[inspectId] || null
  }, [data, inspectId])

  const verdictTone = data?.verdict.tone || 'zinc'
  const verdictBg =
    verdictTone === 'green'
      ? 'border-emerald-500/40 bg-emerald-950/30'
      : verdictTone === 'yellow'
        ? 'border-amber-500/40 bg-amber-950/30'
        : verdictTone === 'red'
          ? 'border-rose-500/50 bg-rose-950/40'
          : 'border-zinc-700 bg-zinc-900/60'

  return (
    <div className="space-y-6 pb-10">
      <PageHeader
        title="市场风格导航仪 · 策略孵化手术台"
        subtitle="以 12 路公平撮合战法为雷达：识别当前战场体制、指引未来 5~15 日短期方向，并通过风控外壳与 80/20 混搭检验筛选下一代挣钱腿"
        actions={
          <div className="flex flex-wrap items-center gap-3">
            <div className="inline-flex rounded-lg border border-zinc-700 bg-zinc-900 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setRiskMode('raw')}
                className={`rounded-md px-2.5 py-1 font-medium transition ${
                  riskMode === 'raw' ? 'bg-zinc-700 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
                }`}
              >
                裸跑口径
              </button>
              <button
                type="button"
                onClick={() => setRiskMode('shielded')}
                className={`rounded-md px-2.5 py-1 font-medium transition ${
                  riskMode === 'shielded'
                    ? 'bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-500/40'
                    : 'text-zinc-400 hover:text-zinc-200'
                }`}
              >
                风控外壳 (-8%止损 + B0泊车)
              </button>
            </div>
            {data && (
              <span className="text-xs text-zinc-400">
                截至 <strong className="text-zinc-200">{data.latest_trade_date}</strong> · {data.elapsed_sec}s
              </span>
            )}
            <Button onClick={onRefresh} disabled={refreshing || loading} color="amber">
              {refreshing ? '重算中...' : '实时刷新'}
            </Button>
          </div>
        }
      />

      {error && (
        <div className="rounded-xl border border-rose-500/40 bg-rose-950/40 p-4 text-sm text-rose-200">{error}</div>
      )}

      {loading && !data ? (
        <Card className="p-10 text-center text-sm text-zinc-400">
          正在从 ClickHouse 计算全市场 12 路公平撮合战法、体制热力矩阵与 AR4.8 生命体征...
        </Card>
      ) : data ? (
        <>
          {/* 模块 1: 首屏【今日战场天气与短期方向导航卡】 */}
          <section className="grid grid-cols-1 gap-4 xl:grid-cols-12">
            <div className={`rounded-2xl border p-5 xl:col-span-6 ${verdictBg}`}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge color={lightBadgeColor(verdictTone)}>{data.verdict.status}</Badge>
                  {data.action_brief && (
                    <Badge color="sky">
                      {data.action_brief.current_regime_label}
                      {data.action_brief.latest_breadth_pct != null ? ` · 宽度 ${data.action_brief.latest_breadth_pct}%` : ''}
                    </Badge>
                  )}
                </div>
                <span className="text-xs text-zinc-300">
                  契合度 <strong className="text-sky-300">{data.market_style.ar47_style_fit_score}/100</strong> · 红{' '}
                  <strong className="text-rose-400">{data.verdict.red_count}</strong> / 黄{' '}
                  <strong className="text-amber-300">{data.verdict.yellow_count}</strong>
                </span>
              </div>
              <h2 className="mt-2.5 text-base font-semibold text-zinc-100">{data.verdict.label}</h2>
              {data.action_brief && (
                <>
                  <p className="mt-2 text-xs leading-relaxed text-zinc-300">{data.action_brief.market_script}</p>
                  <div className="mt-3 rounded-xl border border-zinc-700/70 bg-zinc-950/50 p-3">
                    <div className="text-[11px] font-semibold uppercase tracking-wide text-amber-300">
                      AR4.8 现役执行指令（防逆风手痒 / 防踏空乱切）
                    </div>
                    <p className="mt-1 text-xs leading-relaxed text-zinc-100">{data.action_brief.ar48_guidance}</p>
                  </div>
                </>
              )}
            </div>

            <div className="grid grid-cols-1 gap-3 md:grid-cols-3 xl:col-span-6">
              {/* 短期方向领跑 Top 2 */}
              <Card className="p-4">
                <div className="text-[11px] font-semibold text-amber-300">短期方向雷达 · 领跑战法</div>
                <div className="mt-2 space-y-2.5">
                  {(data.action_brief?.short_term_leaders || []).map((ld) => (
                    <button
                      key={ld.id}
                      type="button"
                      onClick={() => setInspectId(ld.id)}
                      className="w-full rounded-lg border border-zinc-800 bg-zinc-900/70 p-2 text-left transition hover:border-amber-500/40"
                    >
                      <div className="flex items-center justify-between gap-1">
                        <span className="truncate text-xs font-medium text-zinc-100">{ld.name}</span>
                        <span className={`shrink-0 font-mono text-xs font-semibold ${pnlColor(ld.ret_20d_pct)}`}>
                          20d {fmtSigned(ld.ret_20d_pct, 1)}
                        </span>
                      </div>
                      <div className="mt-0.5 text-[10px] text-zinc-400">
                        5d <span className={pnlColor(ld.ret_5d_pct)}>{fmtSigned(ld.ret_5d_pct, 1)}</span> · 60d{' '}
                        <span className={pnlColor(ld.ret_60d_pct)}>{fmtSigned(ld.ret_60d_pct, 1)}</span>
                      </div>
                      <div className="mt-1 text-[10px] leading-snug text-zinc-500">{ld.crowding_note}</div>
                    </button>
                  ))}
                </div>
              </Card>

              {/* 主升进攻前瞻温度计 */}
              <Card className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-[11px] font-semibold text-sky-300">主升进攻前瞻温度</span>
                  {data.action_brief?.breakout_precursor && (
                    <Badge
                      color={
                        data.action_brief.breakout_precursor.status === 'warming'
                          ? 'rose'
                          : data.action_brief.breakout_precursor.status === 'cold'
                            ? 'zinc'
                            : 'amber'
                      }
                    >
                      {data.action_brief.breakout_precursor.status === 'warming'
                        ? '回暖'
                        : data.action_brief.breakout_precursor.status === 'cold'
                          ? '偏冷'
                          : '拉锯'}
                    </Badge>
                  )}
                </div>
                {data.action_brief?.breakout_precursor ? (
                  <>
                    <div className="mt-2 flex items-baseline gap-2">
                      <span className="text-2xl font-bold text-zinc-100">
                        {data.action_brief.breakout_precursor.recent_5d_avg.toFixed(0)}
                      </span>
                      <span className="text-xs text-zinc-400">
                        家/日（20日均 {data.action_brief.breakout_precursor.avg_20d.toFixed(0)}）
                      </span>
                    </div>
                    <p className="mt-2 text-[11px] leading-relaxed text-zinc-400">
                      {data.action_brief.breakout_precursor.note}
                    </p>
                  </>
                ) : null}
              </Card>

              {/* 短线情绪去伪对照 */}
              <Card className="p-4">
                <div className="text-[11px] font-semibold text-amber-300">短线情绪去伪对照</div>
                {data.action_brief?.relay_reality_check ? (
                  <>
                    <div className="mt-2 grid grid-cols-2 gap-2 text-xs">
                      <div className="rounded bg-zinc-900 p-2">
                        <div className="text-[10px] text-zinc-500">理论情绪60d</div>
                        <div className={`font-mono font-bold ${pnlColor(data.action_brief.relay_reality_check.theoretical_60d_pct)}`}>
                          {fmtSigned(data.action_brief.relay_reality_check.theoretical_60d_pct, 1)}
                        </div>
                      </div>
                      <div className="rounded bg-zinc-900 p-2">
                        <div className="text-[10px] text-zinc-500">可成交首板60d</div>
                        <div className={`font-mono font-bold ${pnlColor(data.action_brief.relay_reality_check.executable_60d_pct)}`}>
                          {fmtSigned(data.action_brief.relay_reality_check.executable_60d_pct, 1)}
                        </div>
                      </div>
                    </div>
                    <p className="mt-2 text-[11px] leading-relaxed text-zinc-400">
                      {data.action_brief.relay_reality_check.note}
                    </p>
                  </>
                ) : null}
              </Card>
            </div>
          </section>

          {/* 模块 2: 12 路战法 × 4 大市场体制胜率热力矩阵 */}
          {data.regime_matrix && (
            <section className="space-y-3">
              <div className="flex flex-wrap items-end justify-between gap-2">
                <div>
                  <SectionTitle title="A. 12 路战法 × 4 大市场体制热力矩阵（识别专精天气）" />
                  <p className="mt-1 text-xs text-zinc-400">
                    将近 {data.regime_matrix.window_days} 个交易日按大盘真实状态切片：点击任意战法行即可打开「80/20 混搭 AR4.8 与今日信号解剖抽屉」
                    {riskMode === 'shielded' ? '（当前展示：风控外壳 -8%止损 + B0 泊车）' : '（当前展示：裸跑口径）'}
                  </p>
                </div>
              </div>
              <Card className="overflow-hidden">
                <Table>
                  <TableHead>
                    <TableRow>
                      <TableHeader>战法 / 维度</TableHeader>
                      {data.regime_matrix.regimes.map((rg) => (
                        <TableHeader key={rg.key} className="text-center">
                          <div>{rg.label}</div>
                          <div className="text-[10px] font-normal text-zinc-500">{rg.days} 天</div>
                        </TableHeader>
                      ))}
                      <TableHeader className="text-center">最佳天气</TableHeader>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {data.regime_matrix.rows.map((row) => {
                      const canInspect = row.role === 'bench'
                      return (
                        <TableRow
                          key={row.id}
                          onClick={canInspect ? () => setInspectId(row.id) : undefined}
                          className={canInspect ? 'cursor-pointer transition hover:bg-zinc-800/40' : ''}
                        >
                          <TableCell>
                            <div className="flex items-center gap-2">
                              <span className="h-2 w-2 rounded-full" style={{ backgroundColor: row.color }} />
                              <span className="text-xs font-medium text-zinc-100">{row.name}</span>
                            </div>
                            <div className="text-[10px] text-zinc-500">{row.category_label}</div>
                          </TableCell>
                          {data.regime_matrix!.regimes.map((rg) => {
                            const cell = row.cells[rg.key]
                            const val =
                              riskMode === 'shielded' && row.role === 'bench'
                                ? cell?.shielded_cum_ret_pct
                                : cell?.cum_ret_pct
                            const win =
                              riskMode === 'shielded' && row.role === 'bench'
                                ? cell?.shielded_win_rate_pct
                                : cell?.win_rate_pct
                            const dd =
                              riskMode === 'shielded' && row.role === 'bench'
                                ? cell?.shielded_max_dd_pct
                                : cell?.max_dd_pct
                            const toneCls =
                              val == null
                                ? 'bg-zinc-900/40 text-zinc-500'
                                : val >= 8
                                  ? 'bg-rose-500/20 text-rose-300 ring-1 ring-rose-500/30'
                                  : val > 0
                                    ? 'bg-rose-950/50 text-rose-400'
                                    : val <= -10
                                      ? 'bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-500/30'
                                      : 'bg-emerald-950/40 text-emerald-400'
                            return (
                              <TableCell key={rg.key} className="text-center">
                                <div className={`mx-auto inline-block min-w-[92px] rounded-lg px-2 py-1 font-mono text-xs ${toneCls}`}>
                                  <div className="font-semibold">{fmtSigned(val, 1)}</div>
                                  <div className="text-[10px] opacity-80">
                                    胜 {win != null ? `${win.toFixed(0)}%` : '—'} · DD {dd != null ? `${dd.toFixed(0)}%` : '—'}
                                  </div>
                                </div>
                              </TableCell>
                            )
                          })}
                          <TableCell className="text-center">
                            <Badge color="zinc">{row.best_regime_label}</Badge>
                          </TableCell>
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              </Card>
            </section>
          )}

          {/* 模块 B: 12 路公平撮合斗兽场 */}
          <section className="space-y-4">
            <div className="flex flex-wrap items-end justify-between gap-3">
              <div>
                <SectionTitle title="B. 模拟替补席实时考场（12 路 A 股主流战法 · 公平撮合斗兽场）" />
                <p className="mt-1 text-xs text-zinc-400">
                  全部采用「T+1 开盘可成交价（剔除一字涨停）+ 真实换手双边摩擦 + 无信号留现金」统一尺子，以 B0 为标尺同台厮杀
                </p>
              </div>
              {data.shadow_bench.summary && (
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="rounded-lg border border-zinc-700 bg-zinc-900/80 px-2.5 py-1 text-zinc-300">
                    同台战法 <strong className="text-zinc-100">{data.shadow_bench.summary.total_bench_count}</strong> 路
                  </span>
                  <span className="rounded-lg border border-emerald-500/30 bg-emerald-950/30 px-2.5 py-1 text-emerald-300">
                    达标可接棒 <strong>{data.shadow_bench.summary.ready_count}</strong> 路
                  </span>
                  {data.shadow_bench.summary.top_60d_name && (
                    <span className="rounded-lg border border-amber-500/30 bg-amber-950/30 px-2.5 py-1 text-amber-200">
                      60日领跑：<strong>{data.shadow_bench.summary.top_60d_name}</strong> ({fmtSigned(data.shadow_bench.summary.top_60d_ret_pct)})
                    </span>
                  )}
                  {data.shadow_bench.summary.low_corr_winner_name && (
                    <span className="rounded-lg border border-sky-500/30 bg-sky-950/30 px-2.5 py-1 text-sky-200">
                      最佳低相关正交腿：<strong>{data.shadow_bench.summary.low_corr_winner_name}</strong> (相关 {data.shadow_bench.summary.low_corr_winner_corr?.toFixed(2)})
                    </span>
                  )}
                </div>
              )}
            </div>

            <Card className="p-4">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  {[
                    { key: 'top4', label: 'Top4 领跑 + 基准' },
                    { key: 'fundamental', label: '基本面与价值' },
                    { key: 'momentum', label: '趋势与动量' },
                    { key: 'reversal', label: '反转与微盘' },
                    { key: 'short_term', label: '短线情绪博弈' },
                    { key: 'all', label: '全量 16 路同台' },
                  ].map((tab) => (
                    <button
                      key={tab.key}
                      type="button"
                      onClick={() => setChartView(tab.key)}
                      className={`rounded-lg px-2.5 py-1 text-xs font-medium transition ${
                        chartView === tab.key
                          ? 'bg-amber-500/20 text-amber-300 ring-1 ring-amber-500/40'
                          : 'bg-zinc-800/70 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200'
                      }`}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-2">
                  <span className="rounded bg-zinc-800 px-2 py-0.5 text-[11px] text-zinc-300">
                    {riskMode === 'shielded' ? '曲线口径：-8%止损 + B0 泊车' : '曲线口径：裸跑（无止损/现金0%）'}
                  </span>
                  {pinnedKeys.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setPinnedKeys([])}
                      className="rounded bg-zinc-800 px-2 py-1 text-[11px] text-zinc-300 hover:bg-zinc-700"
                    >
                      清空叠加 ({pinnedKeys.length})
                    </button>
                  )}
                </div>
              </div>
              <MultiLineSvgChart
                data={
                  ((riskMode === 'shielded' && data.shadow_bench.curve_120d_shielded?.length
                    ? data.shadow_bench.curve_120d_shielded
                    : data.shadow_bench.curve_120d) as unknown) as Array<Record<string, unknown>>
                }
                xKey="date"
                height={280}
                yDigits={2}
                lines={chartLines}
              />
            </Card>

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5">
                {[
                  { key: 'all', label: '全部战法' },
                  { key: 'ready', label: '★ 达标可接棒' },
                  { key: 'fundamental', label: '基本面与价值' },
                  { key: 'momentum', label: '趋势与动量' },
                  { key: 'reversal', label: '反转与微盘' },
                  { key: 'short_term', label: '短线情绪博弈' },
                ].map((f) => (
                  <button
                    key={f.key}
                    type="button"
                    onClick={() => setTableFilter(f.key)}
                    className={`rounded-lg px-2.5 py-1 text-xs transition ${
                      tableFilter === f.key
                        ? 'bg-sky-500/20 text-sky-300 ring-1 ring-sky-500/40'
                        : 'bg-zinc-900 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200'
                    }`}
                  >
                    {f.label}
                  </button>
                ))}
              </div>
              <div className="flex items-center gap-2 text-xs text-zinc-400">
                <span>排行排序：</span>
                <select
                  value={sortBy}
                  onChange={(e) => setSortBy(e.target.value)}
                  className="rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1 text-xs text-zinc-200 outline-none"
                >
                  <option value="ret_60d_pct">近 60 日收益 ↓</option>
                  <option value="ret_20d_pct">近 20 日收益 ↓</option>
                  <option value="ret_1y_pct">近 1 年累计 ↓</option>
                  <option value="calmar_1y">近 1 年卡玛 ↓</option>
                  <option value="excess_vs_b0_60d_pct">60 日超额 vs B0 ↓</option>
                  <option value="max_dd_1y_pct">近 1 年回撤 ↑</option>
                  <option value="corr_with_ar48">与 AR4.8 相关性 ↑</option>
                </select>
              </div>
            </div>

            <Card className="overflow-hidden">
              <Table>
                <TableHead>
                  <TableRow>
                    <TableHeader>策略 / 影子角色</TableHeader>
                    <TableHeader>风格维度</TableHeader>
                    <TableHeader className="text-right">近20日</TableHeader>
                    <TableHeader className="text-right">近60日</TableHeader>
                    <TableHeader className="text-right">近120日</TableHeader>
                    <TableHeader className="text-right">近1年 / 卡玛</TableHeader>
                    <TableHeader className="text-right">近1年回撤</TableHeader>
                    <TableHeader className="text-right">60日超额 vs B0</TableHeader>
                    <TableHeader className="text-right">AR4.8相关性</TableHeader>
                    <TableHeader className="text-right">日换手 / 在仓</TableHeader>
                    <TableHeader>状态 / 操作</TableHeader>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {filteredRows.map((r) => {
                    const ck = r.curve_key || r.id
                    const isPinned = pinnedKeys.includes(ck)
                    const lowCorr = r.role === 'bench' && r.corr_with_ar48 != null && r.corr_with_ar48 < 0.35
                    const m = getMetric(r)
                    return (
                      <TableRow key={r.id}>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            {r.color && (
                              <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-full" style={{ backgroundColor: r.color }} />
                            )}
                            <span className="font-medium text-zinc-100">{r.name}</span>
                          </div>
                          <div className="mt-0.5 text-[11px] text-zinc-400">{r.desc}</div>
                          {r.exec_model && <div className="text-[10px] text-zinc-500">{r.exec_model}</div>}
                          {r.current_holdings.length > 0 && (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {r.current_holdings.map((h) => (
                                <span key={h.ts_code} className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-sky-300">
                                  {h.name} {h.weight_pct}%
                                </span>
                              ))}
                            </div>
                          )}
                        </TableCell>
                        <TableCell className="text-xs text-zinc-300">
                          <span className="rounded bg-zinc-800/80 px-2 py-0.5 text-[11px]">{r.category_label || r.role}</span>
                          {r.best_regime_label && r.role === 'bench' && (
                            <div className="mt-1 text-[10px] text-zinc-500">最适：{r.best_regime_label}</div>
                          )}
                        </TableCell>
                        <TableCell className={`text-right font-mono text-xs ${pnlColor(m.ret20)}`}>{fmtSigned(m.ret20)}</TableCell>
                        <TableCell className={`text-right font-mono text-xs ${pnlColor(m.ret60)}`}>{fmtSigned(m.ret60)}</TableCell>
                        <TableCell className={`text-right font-mono text-xs ${pnlColor(m.ret120)}`}>{fmtSigned(m.ret120)}</TableCell>
                        <TableCell className="text-right font-mono text-xs">
                          <div className={`font-semibold ${pnlColor(m.ret1y)}`}>{fmtSigned(m.ret1y)}</div>
                          {m.calmar1y != null && <div className="text-[10px] text-zinc-500">Calmar {m.calmar1y.toFixed(2)}</div>}
                        </TableCell>
                        <TableCell className="text-right font-mono text-xs text-emerald-400">{m.maxDd1y.toFixed(1)}%</TableCell>
                        <TableCell className={`text-right font-mono text-xs font-semibold ${pnlColor(m.excB0_60)}`}>
                          {fmtSigned(m.excB0_60)}
                        </TableCell>
                        <TableCell className="text-right font-mono text-xs">
                          {r.corr_with_ar48 != null ? (
                            <span className={lowCorr ? 'font-semibold text-sky-300' : 'text-zinc-300'}>
                              {r.corr_with_ar48.toFixed(2)}
                              {lowCorr ? ' 正交' : ''}
                            </span>
                          ) : (
                            '—'
                          )}
                        </TableCell>
                        <TableCell className="text-right font-mono text-[11px] text-zinc-400">
                          {r.avg_turnover_daily_pct != null ? (
                            <div>
                              <div>{r.avg_turnover_daily_pct.toFixed(1)}%</div>
                              <div className="text-[10px] text-zinc-500">
                                仓 {r.active_days_pct?.toFixed(0) ?? '—'}% · 今 {r.signal_count_latest ?? '—'}只
                              </div>
                            </div>
                          ) : (
                            '—'
                          )}
                        </TableCell>
                        <TableCell>
                          <div className="flex flex-col items-start gap-1">
                            {r.role === 'active' ? (
                              <Badge color="amber">现役主力</Badge>
                            ) : r.role === 'baseline' ? (
                              <Badge color="sky">永恒防御基准</Badge>
                            ) : r.role === 'defense_alt' ? (
                              <Badge color="sky">高收益防御对照</Badge>
                            ) : r.role === 'bench' ? (
                              r.ready_to_promote ? (
                                <Badge color="rose">★ 达标可接棒</Badge>
                              ) : (
                                <Badge color="zinc">替补观察中</Badge>
                              )
                            ) : (
                              <Badge color="zinc">大盘参照</Badge>
                            )}
                            {r.role === 'bench' && (
                              <div className="flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() => togglePinCurve(ck)}
                                  className={`rounded px-1.5 py-0.5 text-[10px] transition ${
                                    isPinned
                                      ? 'bg-amber-500/20 text-amber-300 ring-1 ring-amber-500/40'
                                      : 'bg-zinc-800 text-zinc-400 hover:bg-zinc-700 hover:text-zinc-200'
                                  }`}
                                >
                                  {isPinned ? '✓ 已叠加' : '+ 叠加'}
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setInspectId(r.id)}
                                  className="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] text-sky-300 ring-1 ring-sky-500/30 transition hover:bg-sky-500/25"
                                >
                                  解剖
                                </button>
                              </div>
                            )}
                          </div>
                        </TableCell>
                      </TableRow>
                    )
                  })}
                </TableBody>
              </Table>
            </Card>
          </section>

          {/* AR4.8 防守 ETF 买入时机影子观察室（纯前瞻纸面赛马 · 零实盘干扰） */}
          {data.defense_etf_timing_shadow && (
            <section className="space-y-4">
              <div className="flex flex-wrap items-end justify-between gap-3">
                <div>
                  <SectionTitle title="B2. AR4.8 防守 ETF 买入时机影子观察室（纯前瞻纸面赛马 · 零实盘干扰）" />
                  <p className="mt-1 text-xs text-zinc-400">{data.defense_etf_timing_shadow.note}</p>
                </div>
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <Badge color="sky">前瞻起点 {data.defense_etf_timing_shadow.launch_date}</Badge>
                  <Badge color="amber">现役 AR4.8 严格冻结 · 仅只读观察</Badge>
                </div>
              </div>

              <Card className="p-4">
                <div className="mb-2 text-sm font-medium text-zinc-200">
                  近 120 个交易日 · AR4.8 防守 ETF 买入时机 4 路影子净值对比（100% 防守腿 · 单边 0.06%）
                </div>
                <MultiLineSvgChart
                  data={
                    data.defense_etf_timing_shadow.curve_120d as unknown as Array<Record<string, unknown>>
                  }
                  xKey="date"
                  height={240}
                  yDigits={2}
                  lines={data.defense_etf_timing_shadow.rows.map((r) => ({
                    key: r.curve_key,
                    label: r.name,
                    color: r.color,
                    width: r.role === 'baseline' ? 2.4 : 2.1,
                    dashed: r.role === 'baseline',
                  }))}
                />
              </Card>

              <Card className="overflow-hidden">
                <Table>
                  <TableHead>
                    <TableRow>
                      <TableHeader>影子方案 / 规则</TableHeader>
                      <TableHeader className="text-right">20日 / 60日</TableHeader>
                      <TableHeader className="text-right">近1年 / 卡玛</TableHeader>
                      <TableHeader className="text-right">最大回撤</TableHeader>
                      <TableHeader className="text-right">60日超额 vs 基线</TableHeader>
                      <TableHeader className="text-right">前瞻累计（自起点）</TableHeader>
                      <TableHeader>今日影子持仓 / 暂泊现金 / 待回踩队列</TableHeader>
                      <TableHeader className="text-right">暂缓 / 回踩 / 减半 / 单数</TableHeader>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {data.defense_etf_timing_shadow.rows.map((r) => (
                      <TableRow key={r.id}>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-full" style={{ backgroundColor: r.color }} />
                            <span className="font-medium text-zinc-100">{r.name}</span>
                            <Badge color={r.role === 'baseline' ? 'amber' : 'sky'}>
                              {r.role === 'baseline' ? '现役防守基线' : '前瞻影子'}
                            </Badge>
                          </div>
                          <div className="mt-0.5 text-[11px] text-zinc-400">{r.desc}</div>
                          <div className="text-[10px] text-zinc-500">{r.exec_model}</div>
                        </TableCell>
                        <TableCell className="text-right font-mono text-xs">
                          <div className={pnlColor(r.ret_20d_pct)}>{fmtSigned(r.ret_20d_pct)}</div>
                          <div className={`text-[11px] ${pnlColor(r.ret_60d_pct)}`}>{fmtSigned(r.ret_60d_pct)}</div>
                        </TableCell>
                        <TableCell className="text-right font-mono text-xs">
                          <div className={`font-semibold ${pnlColor(r.ret_1y_pct)}`}>{fmtSigned(r.ret_1y_pct)}</div>
                          {r.calmar_1y != null && <div className="text-[10px] text-zinc-500">Calmar {r.calmar_1y.toFixed(2)}</div>}
                        </TableCell>
                        <TableCell className="text-right font-mono text-xs text-emerald-400">
                          {r.max_dd_1y_pct.toFixed(1)}%
                        </TableCell>
                        <TableCell className={`text-right font-mono text-xs font-semibold ${pnlColor(r.excess_vs_ar48_b0_60d_pct)}`}>
                          {fmtSigned(r.excess_vs_ar48_b0_60d_pct)}
                        </TableCell>
                        <TableCell className={`text-right font-mono text-xs font-semibold ${pnlColor(r.since_launch_ret_pct)}`}>
                          {r.since_launch_ret_pct != null ? fmtSigned(r.since_launch_ret_pct) : '待积累'}
                        </TableCell>
                        <TableCell>
                          <div className="flex flex-wrap gap-1">
                            {r.current_holdings.map((h) => (
                              <span key={h.ts_code} className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-sky-300">
                                {h.name} {h.weight_pct}%
                              </span>
                            ))}
                            {r.cash_park_pct > 0 && (
                              <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300 ring-1 ring-amber-500/30">
                                暂泊现金 {r.cash_park_pct}%
                              </span>
                            )}
                          </div>
                          {r.pending_deferred.length > 0 && (
                            <div className="mt-1 space-y-0.5">
                              {r.pending_deferred.map((pdItem) => (
                                <div key={pdItem.ts_code} className="text-[10px] text-amber-200/90">
                                  等回踩：{pdItem.name} ({pdItem.deferred_weight_pct}%) · z={pdItem.latest_bias_z} · 现价 {pdItem.latest_close} / MA5 {pdItem.ma5} / MA20 {pdItem.ma20}
                                </div>
                              ))}
                            </div>
                          )}
                        </TableCell>
                        <TableCell className="text-right font-mono text-[11px] text-zinc-300">
                          <div>
                            {r.defer_count} / {r.reentry_count} / {r.trim_count}
                          </div>
                          <div className="text-[10px] text-zinc-500">{r.order_count} 笔</div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Card>
            </section>
          )}

          {/* Section C: 策略生命体征心电图（4大硬核监控指标） */}
          <section className="space-y-4">
            <div>
              <SectionTitle title="C. AR4.8 策略生命体征心电图（4 大先行早筛与熔断指标）" />
              <p className="mt-1 text-xs text-zinc-400">
                绝不等账户亏掉 20% 才后知后觉：盯死因子预测力 RankIC、相对 B0 防守逃生舱超额、近期闭环 PF 与实盘滑点
              </p>
            </div>
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
              {/* 指标 1：滚动 40 日 RankIC */}
              <Card className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-zinc-400">1. 选股因子预测力（滚动40日 RankIC）</span>
                  <Badge color={lightBadgeColor(data.vital_signs.rank_ic.light)}>
                    {lightLabel(data.vital_signs.rank_ic.light)}
                  </Badge>
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-2xl font-bold text-zinc-100">
                    {fmtSigned(data.vital_signs.rank_ic.latest_ic_40d, 4, '')}
                  </span>
                  <span className="text-xs text-zinc-400">
                    20日: {fmtSigned(data.vital_signs.rank_ic.latest_ic_20d, 4, '')}
                  </span>
                </div>
                <div className="mt-1.5 text-xs text-zinc-400">
                  近40日正IC占比：<strong className="text-zinc-200">{data.vital_signs.rank_ic.pos_days_ratio_40d_pct}%</strong>
                </div>
                <div className="mt-1 text-[11px] text-zinc-500">{data.vital_signs.rank_ic.thresholds}</div>
              </Card>

              {/* 指标 2：相对 B0 防守底座超额 */}
              <Card className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-zinc-400">2. 相对 B0 防守底座滚动超额</span>
                  <Badge color={lightBadgeColor(data.vital_signs.excess_vs_b0.light)}>
                    {lightLabel(data.vital_signs.excess_vs_b0.light)}
                  </Badge>
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className={`text-2xl font-bold ${pnlColor(data.vital_signs.excess_vs_b0.excess_60d_pct)}`}>
                    {fmtSigned(data.vital_signs.excess_vs_b0.excess_60d_pct, 2, '%')}
                  </span>
                  <span className="text-xs text-zinc-400">
                    120日: {fmtSigned(data.vital_signs.excess_vs_b0.excess_120d_pct, 2, '%')}
                  </span>
                </div>
                <div className="mt-1.5 text-xs text-zinc-400">
                  B0 当前逃生舱：
                  <span className="text-zinc-200">
                    {data.vital_signs.excess_vs_b0.b0_current_holdings.map((h) => `${h.name}(${h.weight_pct}%)`).join(' + ') || '国债'}
                  </span>
                </div>
                <div className="mt-1 text-[11px] text-zinc-500">{data.vital_signs.excess_vs_b0.thresholds}</div>
              </Card>

              {/* 指标 3：近 15 笔闭环滚动 PF */}
              <Card className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-zinc-400">
                    3. 近 {data.vital_signs.rolling_pf.window} 笔股票闭环滚动 PF
                  </span>
                  <Badge color={lightBadgeColor(data.vital_signs.rolling_pf.light)}>
                    {lightLabel(data.vital_signs.rolling_pf.light)}
                  </Badge>
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-2xl font-bold text-zinc-100">
                    {data.vital_signs.rolling_pf.latest_pf != null ? data.vital_signs.rolling_pf.latest_pf.toFixed(2) : '—'}
                  </span>
                  <span className="text-xs text-zinc-400">
                    胜率 {data.vital_signs.rolling_pf.latest_win_rate_pct ?? '—'}% · 均盈{' '}
                    {fmtSigned(data.vital_signs.rolling_pf.latest_avg_ret_pct)}
                  </span>
                </div>
                <div className="mt-1.5 text-xs text-zinc-400">
                  冰点30m近{data.vital_signs.rolling_pf.panic_recent_count}笔：胜率{' '}
                  <strong className="text-zinc-200">{data.vital_signs.rolling_pf.panic_recent_win_rate_pct ?? '—'}%</strong> · 均{' '}
                  <strong className="text-zinc-200">{fmtSigned(data.vital_signs.rolling_pf.panic_recent_avg_ret_pct)}</strong>
                </div>
                <div className="mt-1 text-[11px] text-zinc-500">绿灯 PF≥1.30 · 黄灯 1.00~1.30 · 红灯 &lt;1.00</div>
              </Card>

              {/* 指标 4：实盘执行摩擦与滑点 */}
              <Card className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-zinc-400">4. 实盘执行单边滑点审计</span>
                  <Badge color={lightBadgeColor(data.vital_signs.live_slippage.light)}>
                    {lightLabel(data.vital_signs.live_slippage.light)}
                  </Badge>
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-2xl font-bold text-zinc-100">
                    {data.vital_signs.live_slippage.avg_slippage_pct != null
                      ? `${data.vital_signs.live_slippage.avg_slippage_pct.toFixed(3)}%`
                      : '待实盘样本'}
                  </span>
                  <span className="text-xs text-zinc-400">
                    匹配 {data.vital_signs.live_slippage.live_matched_orders} 笔
                  </span>
                </div>
                <div className="mt-1.5 text-xs leading-relaxed text-zinc-400">{data.vital_signs.live_slippage.note}</div>
              </Card>
            </div>

            {/* 心电图双折线区 */}
            <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
              <Card className="p-4">
                <div className="mb-2 text-sm font-medium text-zinc-200">
                  心电图 ① · AR4.8 选股因子滚动 RankIC（跌穿 0 轴即早期衰减红警）
                </div>
                <MultiLineSvgChart
                  data={data.vital_signs.rank_ic.series_120d as unknown as Array<Record<string, unknown>>}
                  xKey="date"
                  zeroLine
                  yDigits={3}
                  lines={[
                    { key: 'ic_40d_ma', label: '滚动 40日 RankIC (主监控)', color: '#f59e0b', width: 2.6 },
                    { key: 'ic_20d_ma', label: '滚动 20日 RankIC (灵敏)', color: '#38bdf8', width: 1.6, dashed: true },
                  ]}
                />
              </Card>
              <Card className="p-4">
                <div className="mb-2 text-sm font-medium text-zinc-200">
                  心电图 ② · AR4.8 相对 B0 防守逃生舱滚动超额收益（%）
                </div>
                <MultiLineSvgChart
                  data={data.vital_signs.excess_vs_b0.series_120d as unknown as Array<Record<string, unknown>>}
                  xKey="date"
                  zeroLine
                  ySuffix="%"
                  yDigits={1}
                  lines={[
                    { key: 'exc_60_pct', label: '滚动 60日超额 vs B0 (%)', color: '#10b981', width: 2.5 },
                    { key: 'exc_120_pct', label: '滚动 120日超额 vs B0 (%)', color: '#a855f7', width: 1.8, dashed: true },
                  ]}
                />
              </Card>
            </div>

            {/* 逐笔 CUSUM 与滚动 PF */}
            {data.vital_signs.rolling_pf.series.length >= 2 && (
              <Card className="p-4">
                <div className="mb-2 text-sm font-medium text-zinc-200">
                  心电图 ③ · 近 45 笔股票闭环交易 CUSUM 累积超额（%）与滚动 15 笔获利因子 PF
                </div>
                <MultiLineSvgChart
                  data={data.vital_signs.rolling_pf.series as unknown as Array<Record<string, unknown>>}
                  xKey="exit_date"
                  zeroLine
                  yDigits={1}
                  lines={[
                    { key: 'cusum_ret_pct', label: '逐笔 CUSUM 累积收益(%)', color: '#f59e0b', width: 2.4 },
                    { key: 'rolling_pf', label: '近15笔滚动 PF (倍)', color: '#38bdf8', width: 1.8, dashed: true },
                  ]}
                />
              </Card>
            )}
          </section>

          {/* Section D: 市场风格显微镜 */}
          <section className="space-y-4">
            <div>
              <SectionTitle title="D. 市场风格显微镜（5 维客观多空收益率）" />
              <p className="mt-1 text-xs text-zinc-400">
                严格 T-1 全市场截面分组 → T 日等权收益，不靠猜测，直接量化当下资金在奖励哪一种赚钱方式
              </p>
            </div>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-5">
              {data.market_style.cards.map((c) => {
                const pos = c.ret_60d_pct >= 0
                return (
                  <Card key={c.key} className="p-4">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-semibold text-zinc-200">{c.label}</span>
                      <span className="h-2.5 w-2.5 rounded-full" style={{ backgroundColor: c.color }} />
                    </div>
                    <div className="mt-2 flex items-baseline justify-between">
                      <span className={`text-xl font-bold ${pos ? 'text-rose-400' : 'text-emerald-400'}`}>
                        {fmtSigned(c.ret_60d_pct)}
                      </span>
                      <span className="text-[11px] text-zinc-400">60日多空</span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-xs text-zinc-400">
                      <span>20日: <strong className={pnlColor(c.ret_20d_pct)}>{fmtSigned(c.ret_20d_pct)}</strong></span>
                      <span>120日: <strong className={pnlColor(c.ret_120d_pct)}>{fmtSigned(c.ret_120d_pct)}</strong></span>
                    </div>
                    <div className="mt-2 rounded bg-zinc-800/80 px-2 py-1 text-[11px] text-zinc-300">
                      当前占优：<strong className="text-amber-300">{c.winner_60d}</strong>
                    </div>
                    <p className="mt-1.5 text-[11px] leading-snug text-zinc-500">{c.desc}</p>
                  </Card>
                )
              })}
            </div>

            <Card className="p-4">
              <div className="mb-2 text-sm font-medium text-zinc-200">
                近 120 个交易日 · 5 大市场风格多空累计演化曲线（%）
              </div>
              <MultiLineSvgChart
                data={data.market_style.curve_120d as unknown as Array<Record<string, unknown>>}
                xKey="date"
                zeroLine
                ySuffix="%"
                yDigits={1}
                lines={data.market_style.cards.map((c) => ({
                  key: c.key,
                  label: c.label,
                  color: c.color,
                  width: c.key === 'equity_vs_b0' || c.key === 'mom_vs_rev' ? 2.5 : 1.7,
                }))}
              />
            </Card>
          </section>

          {/* Section E: B0 vs AR4.7 防守 ETF 13 年同台实算档案 */}
          <section className="space-y-3">
            <div>
              <SectionTitle title="E. 13 年（2014~2026）跨资产防守 ETF 底座同台实算档案" />
              <p className="mt-1 text-xs text-zinc-400">
                基于 14 年东财后复权(fqt=2) 17 只事前无偏 ETF 同口径零泄露测算：证实跨资产防守底座跨越两轮大牛熊零衰变
              </p>
            </div>
            <Card className="overflow-hidden">
              <Table>
                <TableHead>
                  <TableRow>
                    <TableHeader>防守底座方案（0%个股）</TableHeader>
                    <TableHeader className="text-right">2014~2021 (8年)</TableHeader>
                    <TableHeader className="text-right">2022~2026 (5年)</TableHeader>
                    <TableHeader className="text-right">13年累计 / 年化</TableHeader>
                    <TableHeader className="text-right">13年回撤 / 卡玛</TableHeader>
                    <TableHeader>结构结论</TableHeader>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {data.defense_etf_13y_benchmark.map((d) => (
                    <TableRow key={d.id}>
                      <TableCell>
                        <div className="font-medium text-zinc-100">{d.name}</div>
                        <div className="text-[11px] text-zinc-500">{d.rules}</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className={pnlColor(d.p14_21_cum_pct)}>{fmtSigned(d.p14_21_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p14_21_ann_pct, 1)} · DD {d.p14_21_dd_pct}%</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className={pnlColor(d.p22_26_cum_pct)}>{fmtSigned(d.p22_26_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p22_26_ann_pct, 1)} · DD {d.p22_26_dd_pct}%</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className={`font-semibold ${pnlColor(d.p14_26_cum_pct)}`}>{fmtSigned(d.p14_26_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p14_26_ann_pct, 1)}</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className="text-emerald-400">{d.p14_26_dd_pct}%</div>
                        <div className="text-[11px] text-zinc-400">卡玛 {d.p14_26_calmar.toFixed(2)}</div>
                      </TableCell>
                      <TableCell className="max-w-xs text-xs text-zinc-300">{d.note}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Card>
          </section>
          {/* 单战法右侧滑出「深度解剖抽屉」 */}
          {inspectedRow && (
            <div className="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-xs" onClick={() => setInspectId(null)}>
              <div
                className="h-full w-full max-w-2xl overflow-y-auto border-l border-zinc-800 bg-zinc-950 p-6 shadow-2xl"
                onClick={(e) => e.stopPropagation()}
              >
                <div className="flex items-start justify-between gap-4 border-b border-zinc-800 pb-4">
                  <div>
                    <div className="flex items-center gap-2">
                      {inspectedRow.color && (
                        <span className="h-3 w-3 rounded-full" style={{ backgroundColor: inspectedRow.color }} />
                      )}
                      <h3 className="text-lg font-bold text-zinc-100">{inspectedRow.name}</h3>
                    </div>
                    <p className="mt-1 text-xs text-zinc-400">{inspectedRow.desc}</p>
                    <div className="mt-2 flex flex-wrap gap-1.5 text-[11px]">
                      <Badge color="zinc">{inspectedRow.category_label}</Badge>
                      {inspectedRow.best_regime_label && <Badge color="sky">最佳天气：{inspectedRow.best_regime_label}</Badge>}
                      {inspectedRow.exec_model && <Badge color="zinc">{inspectedRow.exec_model}</Badge>}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => setInspectId(null)}
                    className="rounded-lg border border-zinc-700 px-2.5 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
                  >
                    关闭
                  </button>
                </div>

                {/* 1. 裸跑 vs 风控外壳双栏对比 */}
                <div className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/60 p-3.5">
                    <div className="text-xs font-semibold text-zinc-300">裸跑口径（无止损 · 现金0%）</div>
                    <div className="mt-2 grid grid-cols-3 gap-2 font-mono text-xs">
                      <div>
                        <div className="text-[10px] text-zinc-500">60日</div>
                        <div className={`font-semibold ${pnlColor(inspectedRow.ret_60d_pct)}`}>{fmtSigned(inspectedRow.ret_60d_pct, 1)}</div>
                      </div>
                      <div>
                        <div className="text-[10px] text-zinc-500">1年</div>
                        <div className={`font-semibold ${pnlColor(inspectedRow.ret_1y_pct)}`}>{fmtSigned(inspectedRow.ret_1y_pct, 1)}</div>
                      </div>
                      <div>
                        <div className="text-[10px] text-zinc-500">回撤 / Cal</div>
                        <div className="text-emerald-400">
                          {inspectedRow.max_dd_1y_pct.toFixed(1)}% / <span className="text-zinc-200">{inspectedRow.calmar_1y?.toFixed(2) ?? '—'}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                  <div className="rounded-xl border border-sky-500/30 bg-sky-950/20 p-3.5">
                    <div className="text-xs font-semibold text-sky-300">风控外壳（-8%硬止损 + B0泊车）</div>
                    <div className="mt-2 grid grid-cols-3 gap-2 font-mono text-xs">
                      <div>
                        <div className="text-[10px] text-zinc-400">60日</div>
                        <div className={`font-semibold ${pnlColor(inspectedRow.shielded_ret_60d_pct)}`}>{fmtSigned(inspectedRow.shielded_ret_60d_pct, 1)}</div>
                      </div>
                      <div>
                        <div className="text-[10px] text-zinc-400">1年</div>
                        <div className={`font-semibold ${pnlColor(inspectedRow.shielded_ret_1y_pct)}`}>{fmtSigned(inspectedRow.shielded_ret_1y_pct, 1)}</div>
                      </div>
                      <div>
                        <div className="text-[10px] text-zinc-400">回撤 / Cal</div>
                        <div className="text-emerald-400">
                          {inspectedRow.shielded_max_dd_1y_pct?.toFixed(1) ?? '—'}% /{' '}
                          <span className="text-amber-200">{inspectedRow.shielded_calmar_1y?.toFixed(2) ?? '—'}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                {/* 2. 80/20 混搭 AR4.8 边际贡献 */}
                {inspectedDiag && (
                  <>
                    <div className="mt-5 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="text-xs font-semibold text-amber-300">
                        80% AR4.8 + 20% 本战法 · 混搭边际贡献测算（1年同窗）
                      </div>
                      <div className="mt-2.5 grid grid-cols-1 gap-3 sm:grid-cols-2">
                        {[
                          { label: '混搭裸跑版', st: inspectedDiag.blend_with_ar48_raw },
                          { label: '混搭风控外壳版', st: inspectedDiag.blend_with_ar48_shielded },
                        ].map((blk) => {
                          const s = blk.st && 'blend_ret_1y_pct' in blk.st ? blk.st : null
                          if (!s) return null
                          return (
                            <div key={blk.label} className="rounded-lg border border-zinc-800 bg-zinc-950/70 p-3 text-xs">
                              <div className="font-medium text-zinc-200">{blk.label}</div>
                              <div className="mt-1.5 space-y-1 font-mono text-[11px] text-zinc-400">
                                <div>
                                  年收益：{s.base_ret_1y_pct}% → <strong className="text-zinc-100">{s.blend_ret_1y_pct}%</strong>{' '}
                                  <span className={pnlColor(s.delta_ret_pct)}>
                                    ({fmtSigned(s.delta_ret_pct)})
                                  </span>
                                </div>
                                <div>
                                  最大回撤：{s.base_max_dd_1y_pct}% → <strong className="text-zinc-100">{s.blend_max_dd_1y_pct}%</strong>{' '}
                                  <span className={s.delta_dd_pct <= 0 ? 'text-sky-400' : 'text-amber-400'}>
                                    ({fmtSigned(s.delta_dd_pct)})
                                  </span>
                                </div>
                                <div>
                                  Calmar：{s.base_calmar_1y} → <strong className="text-zinc-100">{s.blend_calmar_1y}</strong>{' '}
                                  <span className={pnlColor(s.delta_calmar)}>
                                    ({fmtSigned(s.delta_calmar, 2, '')})
                                  </span>
                                </div>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    </div>

                    {/* 3. 近 60 日信号家数拥挤度 */}
                    <div className="mt-5 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="flex items-center justify-between">
                        <span className="text-xs font-semibold text-sky-300">近 60 日全市场信号家数（拥挤度雷达）</span>
                        <span className="text-[11px] text-zinc-400">
                          今日 {inspectedDiag.crowding.latest_count} 只 · 20日均 {inspectedDiag.crowding.avg_20d} 只
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-zinc-300">{inspectedDiag.crowding.note}</p>
                      {inspectedDiag.crowding.series_60d.length > 0 && (
                        <div className="mt-3 flex h-16 items-end gap-0.5 rounded bg-zinc-950/70 p-2">
                          {(() => {
                            const maxC = Math.max(1, ...inspectedDiag.crowding.series_60d.map((p) => p.count))
                            return inspectedDiag.crowding.series_60d.map((pt) => {
                              const hPct = Math.max(4, Math.round((pt.count / maxC) * 100))
                              return (
                                <div
                                  key={pt.date}
                                  title={`${pt.date}: ${pt.count} 只`}
                                  className="flex-1 rounded-t bg-sky-400/70 hover:bg-amber-400"
                                  style={{ height: `${hPct}%` }}
                                />
                              )
                            })
                          })()}
                        </div>
                      )}
                    </div>

                    {/* 4. 近 12 个月逐月收益 */}
                    <div className="mt-5 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="text-xs font-semibold text-zinc-200">
                        近 12 个月逐月收益分布（{riskMode === 'shielded' ? '风控外壳' : '裸跑'}）
                      </div>
                      <div className="mt-2.5 grid grid-cols-3 gap-2 sm:grid-cols-4">
                        {inspectedDiag.monthly_returns.map((mr) => {
                          const v = riskMode === 'shielded' ? mr.shielded_ret_pct : mr.ret_pct
                          return (
                            <div
                              key={mr.month}
                              className={`rounded-lg px-2.5 py-1.5 font-mono text-xs ${
                                v >= 0 ? 'bg-rose-950/50 text-rose-300' : 'bg-emerald-950/40 text-emerald-300'
                              }`}
                            >
                              <div className="text-[10px] text-zinc-400">{mr.month}</div>
                              <div className="font-semibold">{fmtSigned(v, 1)}</div>
                            </div>
                          )
                        })}
                      </div>
                    </div>

                    {/* 5. 今日最新信号股（带 AI 排雷灯） */}
                    <div className="mt-5 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-semibold text-zinc-200">今日最新入选信号（附 AI 排雷灯）</span>
                        <span className="text-[10px] text-zinc-500">仅作策略研究观察 · 实盘下单唯一入口为 /g3/desk</span>
                      </div>
                      {inspectedDiag.latest_signals_screened.length === 0 ? (
                        <div className="mt-2 text-xs text-zinc-500">今日无符合条件标的（信号触发为 0，处于空仓等待期）。</div>
                      ) : (
                        <div className="mt-2.5 space-y-1.5">
                          {inspectedDiag.latest_signals_screened.map((sg) => {
                            const badgeColor =
                              sg.ai_risk_light === 'red' || sg.ai_hard_blocked
                                ? 'rose'
                                : sg.ai_risk_light === 'yellow'
                                  ? 'amber'
                                  : sg.ai_risk_light === 'green'
                                    ? 'emerald'
                                    : 'zinc'
                            return (
                              <div
                                key={sg.ts_code}
                                className="flex items-center justify-between gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 text-xs"
                              >
                                <div className="flex items-center gap-2">
                                  <span className="font-mono text-zinc-300">{sg.code}</span>
                                  <span className="font-medium text-zinc-100">{sg.name}</span>
                                </div>
                                <div className="flex items-center gap-2">
                                  <span className="max-w-[220px] truncate text-[10px] text-zinc-400">{sg.ai_reason}</span>
                                  <Badge color={badgeColor}>
                                    {sg.ai_hard_blocked
                                      ? '禁买'
                                      : sg.ai_risk_light === 'green'
                                        ? '绿灯'
                                        : sg.ai_risk_light === 'yellow'
                                          ? '黄灯'
                                          : sg.ai_risk_light === 'red'
                                            ? '红灯'
                                            : '未排雷'}
                                  </Badge>
                                </div>
                              </div>
                            )
                          })}
                        </div>
                      )}
                    </div>
                  </>
                )}
              </div>
            </div>
          )}
        </>
      ) : null}
    </div>
  )
}
