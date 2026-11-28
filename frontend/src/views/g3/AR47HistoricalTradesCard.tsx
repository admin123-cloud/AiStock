import { useCallback, useEffect, useState } from 'react'
import { Badge } from '@/components/catalyst/badge'
import { Button } from '@/components/catalyst/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/catalyst/table'
import { Card, SectionTitle } from '@/components/ui'
import { getG3BacktestTrades, type G3BacktestTradesResponse } from '@/api/g3'

const fmtSigned = (v?: number | null, digits = 2, suffix = '%'): string => {
  if (v == null || !Number.isFinite(Number(v))) return '—'
  const n = Number(v)
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}${suffix}`
}

const fmtYuan = (v?: number | null, signed = true): string => {
  if (v == null || !Number.isFinite(Number(v))) return '—'
  const n = Number(v)
  const prefix = signed && n > 0 ? '+' : n < 0 ? '-' : ''
  return `${prefix}¥${Math.abs(n).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
}

const REGIME_LABELS: Record<string, string> = {
  extreme_offensive: '极端高潮',
  offensive: '主升进攻',
  balanced: '横盘平衡',
  defensive: '防守退潮',
  extreme_panic: '极端冰点',
}

const LEG_OPTIONS = [
  { id: 'all', label: '全部策略腿' },
  { id: 'offensive_stock', label: '进攻个股腿' },
  { id: 'panic_30m_stock', label: '冰点30m真龙腿' },
  { id: 'cross_asset_etf', label: '跨资产ETF腿' },
]

export function AR47HistoricalTradesCard({
  title = 'AR4.8 / AR4.7 / AR4.6 历史回测逐笔交易明细（物理单账户零杠杆）',
  reloadToken = 0,
}: {
  title?: string
  reloadToken?: number
}) {
  const [strategy, setStrategy] = useState<'ar48' | 'ar47' | 'ar46'>('ar48')
  const [leg, setLeg] = useState<string>('all')
  const [outcome, setOutcome] = useState<string>('all')
  const [year, setYear] = useState<string>('all')
  const [keyword, setKeyword] = useState<string>('')
  const [debouncedKw, setDebouncedKw] = useState<string>('')
  const [page, setPage] = useState<number>(1)
  const [pageSize, setPageSize] = useState<number>(50)
  const [data, setData] = useState<G3BacktestTradesResponse | null>(null)
  const [loading, setLoading] = useState<boolean>(false)
  const [error, setError] = useState<string>('')

  useEffect(() => {
    const t = window.setTimeout(() => {
      setDebouncedKw(keyword.trim())
      setPage(1)
    }, 250)
    return () => window.clearTimeout(t)
  }, [keyword])

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const res = await getG3BacktestTrades({
        strategy,
        leg,
        outcome,
        year: year === 'all' ? '' : year,
        keyword: debouncedKw,
        page,
        page_size: pageSize,
      })
      setData(res)
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '加载历史逐笔交易明细失败')
    } finally {
      setLoading(false)
    }
  }, [strategy, leg, outcome, year, debouncedKw, page, pageSize])

  useEffect(() => {
    void load()
  }, [load, reloadToken])

  const meta48 = data?.strategies_meta?.ar48?.summary
  const meta47 = data?.strategies_meta?.ar47?.summary
  const meta46 = data?.strategies_meta?.ar46?.summary
  const fs = data?.filtered_summary

  const legBadgeColor = (l: string): 'amber' | 'blue' | 'emerald' | 'zinc' => {
    if (l === 'offensive_stock') return 'amber'
    if (l === 'panic_30m_stock') return 'blue'
    if (l === 'cross_asset_etf') return 'emerald'
    return 'zinc'
  }

  return (
    <Card className="border-amber-500/30 bg-zinc-950/75">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <SectionTitle title={title} />
          <div className="mt-0.5 text-xs text-zinc-400">
            {data?.period
              ? `回测区间 ${data.period.start} ~ ${data.period.end}（${data.period.trade_days} 交易日）· 含真实双边摩擦、分红除权与 ETF 部分减仓结转 · 盈亏按 ${fmtYuan(data.base_capital_yuan ?? 100000, false)} 初始本金复利实算（年份按平仓结算日归属）`
              : '支持一键切换 AR4.7 与 AR4.6 逐笔复盘每一笔开平仓价、持有天数、盈亏值与退出原因'}
          </div>
        </div>

        {/* 策略版本一键切换 */}
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => {
              setStrategy('ar48')
              setPage(1)
            }}
            className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
              strategy === 'ar48'
                ? 'border-amber-400/80 bg-amber-500/20 text-amber-200 shadow-sm'
                : 'border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'
            }`}
          >
            ★ AR4.8 现役主策略
            {meta48 ? ` (${meta48.total_trades}笔 · 胜${meta48.win_rate_pct}%)` : ''}
          </button>
          <button
            type="button"
            onClick={() => {
              setStrategy('ar47')
              setPage(1)
            }}
            className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
              strategy === 'ar47'
                ? 'border-blue-400/80 bg-blue-500/20 text-blue-200 shadow-sm'
                : 'border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'
            }`}
          >
            AR4.7 升级前对照
            {meta47 ? ` (${meta47.total_trades}笔 · 胜${meta47.win_rate_pct}%)` : ''}
          </button>
          <button
            type="button"
            onClick={() => {
              setStrategy('ar46')
              setPage(1)
            }}
            className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
              strategy === 'ar46'
                ? 'border-sky-400/80 bg-sky-500/20 text-sky-200 shadow-sm'
                : 'border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'
            }`}
          >
            AR4.6 历史对照
            {meta46 ? ` (${meta46.total_trades}笔 · 胜${meta46.win_rate_pct}%)` : ''}
          </button>
        </div>
      </div>

      {/* 筛选控制条 */}
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800/80 bg-zinc-900/50 px-3 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          {LEG_OPTIONS.map((opt) => (
            <button
              key={opt.id}
              type="button"
              onClick={() => {
                setLeg(opt.id)
                setPage(1)
              }}
              className={`rounded-md border px-2.5 py-1 text-xs transition ${
                leg === opt.id
                  ? 'border-amber-400/70 bg-amber-500/20 text-amber-200'
                  : 'border-zinc-700 bg-zinc-950/70 text-zinc-400 hover:text-zinc-200'
              }`}
            >
              {opt.label}
            </button>
          ))}
          <span className="mx-1 text-zinc-700">|</span>
          {[
            { id: 'all', label: '全部盈亏' },
            { id: 'win', label: '仅盈利' },
            { id: 'loss', label: '仅亏损' },
          ].map((o) => (
            <button
              key={o.id}
              type="button"
              onClick={() => {
                setOutcome(o.id)
                setPage(1)
              }}
              className={`rounded-md border px-2 py-1 text-xs transition ${
                outcome === o.id
                  ? o.id === 'win'
                    ? 'border-rose-400/70 bg-rose-500/20 text-rose-200'
                    : o.id === 'loss'
                      ? 'border-emerald-400/70 bg-emerald-500/20 text-emerald-200'
                      : 'border-zinc-500 bg-zinc-800 text-zinc-100'
                  : 'border-zinc-700 bg-zinc-950/70 text-zinc-400 hover:text-zinc-200'
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            value={year}
            onChange={(e) => {
              setYear(e.target.value)
              setPage(1)
            }}
            className="rounded-md border border-zinc-700 bg-zinc-950 px-2 py-1 text-xs text-zinc-200"
          >
            <option value="all">全部年份</option>
            {(data?.years || []).map((y) => (
              <option key={y} value={y}>
                {y} 年
              </option>
            ))}
          </select>
          <input
            type="text"
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            placeholder="搜代码 / 名称 / 行业 / 退出理由…"
            className="w-48 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 py-1 text-xs text-zinc-200 placeholder-zinc-500 focus:border-amber-400 focus:outline-none"
          />
          <select
            value={pageSize}
            onChange={(e) => {
              setPageSize(Number(e.target.value))
              setPage(1)
            }}
            className="rounded-md border border-zinc-700 bg-zinc-950 px-2 py-1 text-xs text-zinc-200"
          >
            <option value={30}>30条/页</option>
            <option value={50}>50条/页</option>
            <option value={100}>100条/页</option>
          </select>
        </div>
      </div>

      {/* 汇总统计条 */}
      {fs && data?.available && (
        <div className="mt-2.5 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">当前筛选笔数</div>
            <div className="mt-0.5 font-mono text-sm font-bold text-white">
              {fs.total_trades} 笔
              <span className="ml-1.5 text-[11px] font-normal text-zinc-400">
                (盈{fs.win_count}/亏{fs.loss_count})
              </span>
            </div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">单笔胜率</div>
            <div className="mt-0.5 font-mono text-sm font-bold text-amber-300">{fs.win_rate_pct.toFixed(1)}%</div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">盈亏比 / 均盈亏</div>
            <div className="mt-0.5 font-mono text-sm font-bold text-cyan-300">
              {fs.profit_loss_ratio.toFixed(2)}
              <span className="ml-1 text-[11px] font-normal text-zinc-400">
                ({fmtSigned(fs.avg_win_pct, 1)}/{fmtSigned(fs.avg_loss_pct, 1)})
              </span>
            </div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">平均单笔 / 累计盈亏</div>
            <div className={`mt-0.5 font-mono text-sm font-bold ${fs.avg_ret_pct >= 0 ? 'text-rose-400' : 'text-emerald-400'}`}>
              {fmtSigned(fs.avg_ret_pct, 2)}
              {fs.total_pnl_yuan != null && (
                <span className="ml-1.5 text-xs font-semibold">({fmtYuan(fs.total_pnl_yuan)})</span>
              )}
            </div>
            {fs.avg_pnl_yuan != null && (
              <div className="text-[11px] font-mono text-zinc-400">均笔 {fmtYuan(fs.avg_pnl_yuan)}</div>
            )}
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">平均持仓天数</div>
            <div className="mt-0.5 font-mono text-sm font-bold text-zinc-100">{fs.avg_days_held.toFixed(1)} 天</div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
            <div className="text-[11px] text-zinc-400">单笔最大盈 / 亏</div>
            <div className="mt-0.5 font-mono text-xs font-semibold">
              <span className="text-rose-400">{fmtSigned(fs.max_win_pct, 1)}</span>
              <span className="mx-1 text-zinc-600">/</span>
              <span className="text-emerald-400">{fmtSigned(fs.max_loss_pct, 1)}</span>
            </div>
            {(fs.max_win_yuan != null || fs.max_loss_yuan != null) && (
              <div className="font-mono text-[11px]">
                <span className="text-rose-300">{fmtYuan(fs.max_win_yuan)}</span>
                <span className="mx-1 text-zinc-600">/</span>
                <span className="text-emerald-300">{fmtYuan(fs.max_loss_yuan)}</span>
              </div>
            )}
          </div>
        </div>
      )}

      {error && (
        <div className="mt-3 rounded-md border border-red-500/40 bg-red-950/30 px-3 py-2 text-xs text-red-200">{error}</div>
      )}

      {!loading && data && !data.available && (
        <div className="mt-3 rounded-md border border-amber-500/35 bg-amber-950/20 px-3 py-3 text-xs text-amber-200">
          {data.error || '暂无历史逐笔交易明细数据，请在「历史回测」页点击「重跑全量回测」生成。'}
        </div>
      )}

      {/* 逐笔明细表 */}
      {data?.available && (
        <div className="mt-3 overflow-x-auto">
          <Table dense>
            <TableHead>
              <TableRow>
                <TableHeader>买入日期</TableHeader>
                <TableHeader>卖出日期</TableHeader>
                <TableHeader>标的 & 行业</TableHeader>
                <TableHeader>策略腿 / 入场大盘</TableHeader>
                <TableHeader>买价 → 卖价</TableHeader>
                <TableHeader>持有 / 股数 / 投入</TableHeader>
                <TableHeader>盈亏值 / 净收益</TableHeader>
                <TableHeader>退出理由 & 财报对齐</TableHeader>
              </TableRow>
            </TableHead>
            <TableBody>
              {loading ? (
                <TableRow>
                  <TableCell colSpan={8} className="py-8 text-center text-xs text-zinc-400">
                    正在加载 {strategy.toUpperCase()} 逐笔交易明细…
                  </TableCell>
                </TableRow>
              ) : data.trades.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={8} className="py-8 text-center text-xs text-zinc-400">
                    当前筛选条件下无匹配交易记录。
                  </TableCell>
                </TableRow>
              ) : (
                data.trades.map((row, idx) => {
                  const isWin = row.ret_pct > 0
                  const pxDigits = row.leg === 'cross_asset_etf' ? 3 : 2
                  return (
                    <TableRow key={`${row.entry_date}-${row.ts_code}-${row.leg}-${idx}`}>
                      <TableCell className="whitespace-nowrap font-mono text-xs text-zinc-200">
                        <div>{row.entry_date}</div>
                        <div className="text-[11px] text-zinc-500">{row.entry_time || '09:30'}</div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap font-mono text-xs">
                        <div className={row.status === 'holding' ? 'text-amber-300 font-semibold' : 'text-zinc-200'}>
                          {row.exit_date}
                        </div>
                        <div className="text-[11px] text-zinc-500">{row.exit_time || '—'}</div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs">
                        <div className="font-semibold text-white">
                          {row.name} <span className="font-mono text-zinc-400">{row.code}</span>
                        </div>
                        <div className="text-[11px] text-zinc-400">{row.industry}</div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs">
                        <Badge color={legBadgeColor(row.leg)}>{row.leg_label}</Badge>
                        {row.regime_at_entry && (
                          <div className="mt-0.5 text-[11px] text-zinc-400">
                            {REGIME_LABELS[row.regime_at_entry] || row.regime_at_entry}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="whitespace-nowrap font-mono text-xs text-zinc-200">
                        <div>
                          ¥{row.entry_px.toFixed(pxDigits)} → ¥{row.exit_px.toFixed(pxDigits)}
                        </div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap font-mono text-xs text-zinc-300">
                        <div>
                          {row.days_held} 天
                          {row.shares != null && row.shares > 0
                            ? ` · ${row.shares.toLocaleString('zh-CN')}${row.leg === 'cross_asset_etf' ? '份' : '股'}`
                            : ''}
                        </div>
                        {row.weight_pct != null && row.weight_pct > 0 && (
                          <div className="text-[11px] text-zinc-500">
                            仓位 {row.weight_pct.toFixed(1)}%
                            {row.invested_yuan != null && row.invested_yuan > 0
                              ? ` · ${fmtYuan(row.invested_yuan, false)}`
                              : ''}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="whitespace-nowrap font-mono text-xs">
                        <div className={`font-bold ${isWin ? 'text-rose-400' : 'text-emerald-400'}`}>
                          {row.pnl_yuan != null ? fmtYuan(row.pnl_yuan) : fmtSigned(row.ret_pct, 2)}
                        </div>
                        <div className="text-[11px] text-zinc-400">
                          <span className={isWin ? 'text-rose-300' : 'text-emerald-300'}>
                            {fmtSigned(row.ret_pct, 2)}
                          </span>
                          {row.peak_gain_pct != null ? ` · 峰值 ${fmtSigned(row.peak_gain_pct, 1)}` : ''}
                        </div>
                      </TableCell>
                      <TableCell className="min-w-[180px] max-w-xs whitespace-normal text-xs">
                        <div className="text-zinc-200">{row.exit_reason}</div>
                        {row.notice_date && (
                          <div className="mt-0.5 font-mono text-[11px] text-zinc-400">
                            公告 {row.notice_date}
                            {row.pit_np_yoy != null && row.pit_np_yoy !== 0 ? ` · 净利 ${fmtSigned(row.pit_np_yoy, 0)}` : ''}
                          </div>
                        )}
                      </TableCell>
                    </TableRow>
                  )
                })
              )}
            </TableBody>
          </Table>

          {/* 分页底栏 */}
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-zinc-400">
            <div>
              当前展示 <b className="text-zinc-200">{strategy.toUpperCase()}</b> 第{' '}
              <b className="text-zinc-200">{data.page}</b> / {data.total_pages || 1} 页（共{' '}
              <b className="text-zinc-200">{data.total}</b> 笔）
            </div>
            <div className="flex items-center gap-2">
              <Button outline disabled={page <= 1 || loading} onClick={() => setPage((p) => Math.max(1, p - 1))}>
                上一页
              </Button>
              <Button
                outline
                disabled={page >= (data.total_pages || 1) || loading}
                onClick={() => setPage((p) => p + 1)}
              >
                下一页
              </Button>
            </div>
          </div>
        </div>
      )}
    </Card>
  )
}
