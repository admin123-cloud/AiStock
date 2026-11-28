import { useCallback, useEffect, useState } from 'react'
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
        title="市场风格显微镜 · 策略生命体征心电图"
        subtitle="实时量化监测当下市场赚钱方式、现役 AR4.8 是否发生跨周期 Alpha 衰变，并同步记账正交模拟替补席（零干扰实盘）"
        actions={
          <div className="flex items-center gap-3">
            {data && (
              <span className="text-xs text-zinc-400">
                数据截至 <strong className="text-zinc-200">{data.latest_trade_date}</strong> · 耗时 {data.elapsed_sec}s
              </span>
            )}
            <Button onClick={onRefresh} disabled={refreshing || loading} color="amber">
              {refreshing ? '重算中...' : '实时刷新体检'}
            </Button>
          </div>
        }
      />

      {error && (
        <div className="rounded-xl border border-rose-500/40 bg-rose-950/40 p-4 text-sm text-rose-200">{error}</div>
      )}

      {loading && !data ? (
        <Card className="p-10 text-center text-sm text-zinc-400">
          正在从 ClickHouse 计算全市场风格多空、滚动 40 日 RankIC 与模拟替补席净值（首次计算约 5~10 秒）...
        </Card>
      ) : data ? (
        <>
          {/* 总闸门裁决横幅 */}
          <div className={`rounded-2xl border p-5 ${verdictBg}`}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <Badge color={lightBadgeColor(verdictTone)}>{data.verdict.status}</Badge>
                <h2 className="text-base font-semibold text-zinc-100">{data.verdict.label}</h2>
              </div>
              <div className="flex items-center gap-2 text-xs text-zinc-300">
                <span>红灯: <strong className="text-rose-400">{data.verdict.red_count}</strong></span>
                <span>·</span>
                <span>黄灯: <strong className="text-amber-300">{data.verdict.yellow_count}</strong></span>
                <span>·</span>
                <span>
                  AR4.8 风格契合度: <strong className="text-sky-300">{data.market_style.ar47_style_fit_score} / 100</strong>
                </span>
              </div>
            </div>
            <p className="mt-2 text-sm leading-relaxed text-zinc-200">{data.verdict.action}</p>
            <p className="mt-1.5 text-xs text-zinc-400">{data.market_style.summary}</p>
          </div>

          {/* Section B: 策略生命体征心电图（4大硬核监控指标） */}
          <section className="space-y-4">
            <div>
              <SectionTitle title="B. AR4.8 策略生命体征心电图（4 大先行早筛与熔断指标）" />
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
                  <span className="text-2xl font-bold text-zinc-100">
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

          {/* Section A: 市场风格显微镜 */}
          <section className="space-y-4">
            <div>
              <SectionTitle title="A. 市场风格显微镜（5 维客观多空收益率）" />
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
                      <span className={`text-xl font-bold ${pos ? 'text-emerald-400' : 'text-rose-400'}`}>
                        {fmtSigned(c.ret_60d_pct)}
                      </span>
                      <span className="text-[11px] text-zinc-400">60日多空</span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-xs text-zinc-400">
                      <span>20日: <strong className="text-zinc-200">{fmtSigned(c.ret_20d_pct)}</strong></span>
                      <span>120日: <strong className="text-zinc-200">{fmtSigned(c.ret_120d_pct)}</strong></span>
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

          {/* Section C: 模拟替补席实时考场 */}
          <section className="space-y-4">
            <div>
              <SectionTitle title="C. 模拟替补席实时考场（Live Shadow Bench · 零过拟合真未来追踪）" />
              <p className="mt-1 text-xs text-zinc-400">
                以 13 年零衰变的 B0 跨资产防守池为永恒标尺，实时同步记账现役 AR4.8 与正交风格替补，只有真未来持续跑赢 B0 才具接棒资格
              </p>
            </div>
            <Card className="p-4">
              <MultiLineSvgChart
                data={data.shadow_bench.curve_120d as unknown as Array<Record<string, unknown>>}
                xKey="date"
                height={260}
                yDigits={2}
                lines={[
                  { key: 'ar47', label: '★ AR4.8 现役主力(AllVol_18%)', color: '#f59e0b', width: 3.0 },
                  { key: 'b0', label: '🛡️ B0 跨资产低波防御逃生舱', color: '#10b981', width: 2.5 },
                  { key: 'ar47_nohk', label: 'AR4.7 防守ETF(剔港科优化)', color: '#22d3ee', width: 1.8, dashed: true },
                  { key: 'core', label: '替补1 · 大中盘质量红利低波', color: '#38bdf8', width: 1.8 },
                  { key: 'rev', label: '替补2 · 中小盘缩量锁筹反转', color: '#a855f7', width: 1.8 },
                  { key: 'eq', label: '全市场A股等权', color: '#71717a', width: 1.3, dashed: true },
                ]}
              />
            </Card>

            <Card className="overflow-hidden">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>策略 / 影子角色</TableHead>
                    <TableHead className="text-right">近20日</TableHead>
                    <TableHead className="text-right">近60日</TableHead>
                    <TableHead className="text-right">近120日</TableHead>
                    <TableHead className="text-right">近1年累计</TableHead>
                    <TableHead className="text-right">近1年回撤</TableHead>
                    <TableHead className="text-right">60日超额 vs B0</TableHead>
                    <TableHead>状态 / 接棒资格</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.shadow_bench.rows.map((r) => (
                    <TableRow key={r.id}>
                      <TableCell>
                        <div className="font-medium text-zinc-100">{r.name}</div>
                        <div className="text-[11px] text-zinc-500">{r.desc}</div>
                        {r.current_holdings.length > 0 && (
                          <div className="mt-1 flex flex-wrap gap-1">
                            {r.current_holdings.map((h) => (
                              <span key={h.ts_code} className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-emerald-300">
                                {h.name} {h.weight_pct}%
                              </span>
                            ))}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">{fmtSigned(r.ret_20d_pct)}</TableCell>
                      <TableCell className="text-right font-mono text-xs">{fmtSigned(r.ret_60d_pct)}</TableCell>
                      <TableCell className="text-right font-mono text-xs">{fmtSigned(r.ret_120d_pct)}</TableCell>
                      <TableCell className="text-right font-mono text-xs font-semibold">{fmtSigned(r.ret_1y_pct)}</TableCell>
                      <TableCell className="text-right font-mono text-xs text-rose-300">{r.max_dd_1y_pct.toFixed(1)}%</TableCell>
                      <TableCell
                        className={`text-right font-mono text-xs font-semibold ${
                          (r.excess_vs_b0_60d_pct ?? 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'
                        }`}
                      >
                        {fmtSigned(r.excess_vs_b0_60d_pct)}
                      </TableCell>
                      <TableCell>
                        {r.role === 'active' ? (
                          <Badge color="amber">现役主力</Badge>
                        ) : r.role === 'baseline' ? (
                          <Badge color="emerald">永恒防御基准</Badge>
                        ) : r.role === 'defense_alt' ? (
                          <Badge color="sky">高收益防御对照</Badge>
                        ) : r.role === 'bench' ? (
                          r.ready_to_promote ? (
                            <Badge color="emerald">★ 达标可接棒</Badge>
                          ) : (
                            <Badge color="zinc">替补观察中</Badge>
                          )
                        ) : (
                          <Badge color="zinc">大盘参照</Badge>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Card>
          </section>

          {/* Section D: B0 vs AR4.7 防守 ETF 13 年同台实算档案 */}
          <section className="space-y-3">
            <div>
              <SectionTitle title="D. 13 年（2014~2026）跨资产防守 ETF 底座同台实算档案" />
              <p className="mt-1 text-xs text-zinc-400">
                基于 14 年东财后复权(fqt=2) 17 只事前无偏 ETF 同口径零泄露测算：证实跨资产防守底座跨越两轮大牛熊零衰变
              </p>
            </div>
            <Card className="overflow-hidden">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>防守底座方案（0%个股）</TableHead>
                    <TableHead className="text-right">2014~2021 (8年)</TableHead>
                    <TableHead className="text-right">2022~2026 (5年)</TableHead>
                    <TableHead className="text-right">13年累计 / 年化</TableHead>
                    <TableHead className="text-right">13年回撤 / 卡玛</TableHead>
                    <TableHead>结构结论</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.defense_etf_13y_benchmark.map((d) => (
                    <TableRow key={d.id}>
                      <TableCell>
                        <div className="font-medium text-zinc-100">{d.name}</div>
                        <div className="text-[11px] text-zinc-500">{d.rules}</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className="text-emerald-400">{fmtSigned(d.p14_21_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p14_21_ann_pct, 1)} · DD {d.p14_21_dd_pct}%</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className="text-emerald-400">{fmtSigned(d.p22_26_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p22_26_ann_pct, 1)} · DD {d.p22_26_dd_pct}%</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className="font-semibold text-amber-300">{fmtSigned(d.p14_26_cum_pct, 1)}</div>
                        <div className="text-[11px] text-zinc-400">年化 {fmtSigned(d.p14_26_ann_pct, 1)}</div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        <div className="text-rose-300">{d.p14_26_dd_pct}%</div>
                        <div className="text-[11px] text-zinc-400">卡玛 {d.p14_26_calmar.toFixed(2)}</div>
                      </TableCell>
                      <TableCell className="max-w-xs text-xs text-zinc-300">{d.note}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Card>
          </section>
        </>
      ) : null}
    </div>
  )
}
