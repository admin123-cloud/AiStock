import { useCallback, useEffect, useState } from 'react'
import { Badge } from '@/components/catalyst/badge'
import { Button } from '@/components/catalyst/button'
import { Card, PageHeader, SectionTitle, StatCard } from '@/components/ui'
import request from '@/utils/request'
import {
  getG3NotifyConfig,
  getG3Settings,
  saveG3NotifyConfig,
  testG3WechatNotify,
  type G3NotifyConfig,
  type G3SettingsResponse,
} from '@/api/g3'

interface HealthCheckData {
  status?: string
  service?: string
  version?: string
  runtime_health?: Record<string, unknown>
}

interface TradeCalendarStatus {
  status?: string
  total_days?: number
  min_date?: string | null
  max_date?: string | null
  latest_open_trade_date?: string | null
  error?: string
}

interface PublicationStatus {
  trade_date?: string
  state?: string
  published_at?: string | null
  [key: string]: unknown
}

export default function SystemConfig() {
  const [health, setHealth] = useState<HealthCheckData | null>(null)
  const [calendar, setCalendar] = useState<TradeCalendarStatus | null>(null)
  const [pubStatus, setPubStatus] = useState<PublicationStatus | null>(null)
  const [settingsData, setSettingsData] = useState<G3SettingsResponse | null>(null)
  const [notifyCfg, setNotifyCfg] = useState<G3NotifyConfig | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [msg, setMsg] = useState('')
  const [showRawJson, setShowRawJson] = useState(false)

  // 交易与微信通知配置状态（从已精简的策略设置页迁入）
  const [desktopPerm, setDesktopPerm] = useState<NotificationPermission | 'unsupported'>(() =>
    typeof window !== 'undefined' && 'Notification' in window ? Notification.permission : 'unsupported'
  )
  const [wxEnabled, setWxEnabled] = useState(true)
  const [wxChannel, setWxChannel] = useState('ilink_bridge')
  const [wxPushplusToken, setWxPushplusToken] = useState('')
  const [wxWecomWebhook, setWxWecomWebhook] = useState('')
  const [wxServerchanKey, setWxServerchanKey] = useState('')
  const [wxQqEmail, setWxQqEmail] = useState('')
  const [wxOnlyTrading, setWxOnlyTrading] = useState(true)
  const [savingNotify, setSavingNotify] = useState(false)
  const [testingWechat, setTestingWechat] = useState(false)

  const syncNotifyForm = useCallback((cfg?: G3NotifyConfig | null) => {
    if (!cfg) return
    setNotifyCfg(cfg)
    setWxEnabled(Boolean(cfg.enabled))
    setWxChannel(cfg.channel || 'ilink_bridge')
    setWxQqEmail(cfg.qq_email_to || '')
    setWxOnlyTrading(cfg.only_trading_hours !== false)
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const [h, c, p, s, n] = await Promise.all([
        request.get<unknown, HealthCheckData>('/health/check'),
        request.get<unknown, TradeCalendarStatus>('/system/trade-calendar/status'),
        request.get<unknown, PublicationStatus>('/market/publication-status'),
        getG3Settings().catch(() => null),
        getG3NotifyConfig().catch(() => null),
      ])
      setHealth(h)
      setCalendar(c)
      setPubStatus(p)
      setSettingsData(s)
      syncNotifyForm(n)
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '加载失败')
    } finally {
      setLoading(false)
    }
  }, [syncNotifyForm])

  useEffect(() => { void load() }, [load])

  const handleRequestDesktopPermission = async () => {
    if (typeof window === 'undefined' || !('Notification' in window)) {
      setError('当前浏览器不支持系统桌面通知，请使用 Chrome / Edge 打开')
      return
    }
    const perm = await Notification.requestPermission()
    setDesktopPerm(perm)
    if (perm === 'granted') {
      setMsg('已开启 Windows 桌面通知！')
    } else if (perm === 'denied') {
      setError('浏览器已拦截通知权限，请点击地址栏左侧锁图标 → 允许「通知」')
    }
  }

  const handleSaveNotify = async () => {
    setSavingNotify(true)
    setError('')
    setMsg('')
    try {
      const res = await saveG3NotifyConfig({
        enabled: wxEnabled,
        channel: wxChannel,
        pushplus_token: wxPushplusToken || undefined,
        wecom_webhook: wxWecomWebhook || undefined,
        serverchan_sendkey: wxServerchanKey || undefined,
        qq_email_to: wxQqEmail,
        only_trading_hours: wxOnlyTrading,
      })
      syncNotifyForm(res.config)
      setWxPushplusToken('')
      setWxWecomWebhook('')
      setWxServerchanKey('')
      setMsg('微信通知配置已保存！')
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '保存配置失败')
    } finally {
      setSavingNotify(false)
    }
  }

  const handleTestWechat = async () => {
    setTestingWechat(true)
    setError('')
    setMsg('')
    try {
      const res = await testG3WechatNotify()
      setMsg(`微信测试通知发送成功（${res.channel}）：${res.detail}`)
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(err.response?.data?.detail || err.message || '微信测试发送失败')
    } finally {
      setTestingWechat(false)
    }
  }

  const l2 = (settingsData?.l2_risk_config || {}) as Record<string, unknown>

  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-5 p-4 sm:p-6">
      <PageHeader
        title="系统运行状态"
        subtitle="只读安全观察面 · 盘中/盘后数据采集由 aistock-pipeline-runner 容器统一编排"
        actions={
          <Button onClick={() => void load()} disabled={loading}>
            {loading ? '刷新中…' : '刷新'}
          </Button>
        }
      />

      {error && (
        <div className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-2.5 text-sm text-red-200">
          {error}
        </div>
      )}
      {msg && (
        <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-4 py-2.5 text-sm text-emerald-200">
          {msg}
        </div>
      )}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard
          label="Web API 状态"
          value={health?.status === 'ok' ? '健康运行' : '异常'}
          hint={`${health?.service || 'AiStock Backend'} v${health?.version || '—'}`}
        />
        <StatCard
          label="最新交易日"
          value={calendar?.latest_open_trade_date || '—'}
          hint={`日历覆盖 ${calendar?.min_date || '—'} ~ ${calendar?.max_date || '—'}`}
        />
        <StatCard
          label="盘后发布状态"
          value={String(pubStatus?.state || pubStatus?.status || '—')}
          hint={`交易日 ${pubStatus?.trade_date || '—'}`}
        />
        <StatCard
          label="安全架构模式"
          value="只读观察面"
          hint="仅放行受控 Scoped-Write 通道"
        />
      </div>

      <Card>
        <SectionTitle title="容器与宿主机架构分工" />
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2 text-xs text-zinc-300">
          <div className="rounded-lg bg-zinc-900/80 p-3.5 space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-white">Docker Desktop 生产栈</span>
              <Badge color="emerald">5 容器运行中</Badge>
            </div>
            <div>• <code>aistock-frontend</code> (:3000) — React 静态界面与 /api 反向代理</div>
            <div>• <code>aistock-backend</code> (:8077) — FastAPI 只读观察面 + 受控写入</div>
            <div>• <code>aistock-pipeline-runner</code> — 盘中快照、盘后 ETL、做T快慢车道</div>
            <div>• <code>aistock-postclose-watcher</code> — 盘后死线监控与邮件告警</div>
            <div>• <code>aistock-clickhouse</code> (:8123) — 核心行情分析型数仓</div>
          </div>
          <div className="rounded-lg bg-zinc-900/80 p-3.5 space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-white">宿主机 Windows 桌面桥接</span>
              <Badge color="blue">host_bridges/</Badge>
            </div>
            <div>• <code>AiStock_TDXAutoDownload</code> — 通达信收盘后自动下载至 D:\TDX</div>
            <div>• <code>AiStock_THSDesktopBridge</code> — 同花顺远航双账号常驻指令桥接</div>
            <div>• <code>AiStock_THSReadAccount / Multi</code> — 定时采集双账号资金持仓</div>
            <div className="pt-1 text-zinc-400">
              注：为保证正式行情表与账户安全，Web 页面不再暴露高风险手动写库或旧 QMT 按钮。
            </div>
          </div>
        </div>
      </Card>

      {/* 交易通知与 L2 硬风控设置（由原设置页收口至此） */}
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <SectionTitle title="交易与风控通知中心（桌面弹窗 + 微信/邮箱推送）" />
          <Button plain onClick={() => setShowRawJson((v) => !v)}>
            {showRawJson ? '收起 L2 风控 JSON' : '查看 L2 硬风控参数'}
          </Button>
        </div>

        <div className="mt-3 grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3.5 text-xs">
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium text-white">Windows 浏览器桌面通知</span>
              <Badge color={desktopPerm === 'granted' ? 'emerald' : desktopPerm === 'denied' ? 'red' : 'amber'}>
                {desktopPerm === 'granted' ? '已授权' : desktopPerm === 'denied' ? '已拦截' : '待授权'}
              </Badge>
            </div>
            <p className="mt-1.5 leading-relaxed text-zinc-400">
              开启后，即使浏览器切到后台看同花顺，只要触发风控或买点提醒，Windows 右下角会立即弹出系统提醒。
            </p>
            {desktopPerm !== 'granted' && (
              <div className="mt-3">
                <Button onClick={() => void handleRequestDesktopPermission()}>一键开启 Windows 桌面通知</Button>
              </div>
            )}
            <div className="mt-3 grid grid-cols-2 gap-2 border-t border-zinc-800/80 pt-3">
              <div>
                <div className="text-zinc-400">下单安全模式</div>
                <div className="mt-0.5 font-mono font-semibold text-emerald-300">{String(l2.mode || 'prefill_only')}</div>
              </div>
              <div>
                <div className="text-zinc-400">单笔金额硬上限</div>
                <div className="mt-0.5 font-mono font-semibold text-white">
                  ¥{Number(l2.max_single_order_yuan ?? 25000).toLocaleString('zh-CN')}
                </div>
              </div>
            </div>
          </div>

          <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3.5 text-xs">
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium text-white">服务端微信推送通道</span>
              <label className="inline-flex cursor-pointer items-center gap-1.5 text-zinc-200">
                <input
                  type="checkbox"
                  checked={wxEnabled}
                  onChange={(e) => setWxEnabled(e.target.checked)}
                  className="h-4 w-4 rounded border-zinc-600 bg-zinc-900"
                />
                启用微信推送
              </label>
            </div>

            <div className="mt-2.5 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <div>
                <label className="block text-zinc-400">推送通道</label>
                <select
                  value={wxChannel}
                  onChange={(e) => setWxChannel(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-white"
                >
                  <option value="ilink_bridge">AiStock 专属微信（iLink 免费通道）</option>
                  <option value="qq_email">QQ 邮箱微信提醒（SMTP）</option>
                  <option value="wecom_webhook">企业微信群机器人 Webhook</option>
                  <option value="serverchan">Server酱 Turbo</option>
                  <option value="pushplus">PushPlus 推送加</option>
                </select>
              </div>

              {wxChannel === 'ilink_bridge' && (
                <div className="rounded-lg border border-zinc-800 bg-zinc-900/70 px-2.5 py-2 text-zinc-300">
                  <div>
                    桥接状态：
                    <span className={notifyCfg?.ilink_bridge_online ? 'font-semibold text-emerald-400' : 'font-semibold text-amber-400'}>
                      {notifyCfg?.ilink_bridge_online ? '在线（已连微信）' : '离线'}
                    </span>
                  </div>
                  <div className="mt-0.5 text-[11px] text-zinc-400">
                    账号 {notifyCfg?.ilink_account_id || 'f9fe6b0d0535@im.bot'}
                  </div>
                </div>
              )}

              {wxChannel === 'pushplus' && (
                <div>
                  <label className="block text-zinc-400">PushPlus Token</label>
                  <input
                    type="password"
                    value={wxPushplusToken}
                    onChange={(e) => setWxPushplusToken(e.target.value)}
                    placeholder={notifyCfg?.has_pushplus_token ? '留空保持原 Token' : '输入 Token'}
                    className="mt-1 w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </div>
              )}

              {wxChannel === 'wecom_webhook' && (
                <div>
                  <label className="block text-zinc-400">企业微信 Webhook</label>
                  <input
                    type="text"
                    value={wxWecomWebhook}
                    onChange={(e) => setWxWecomWebhook(e.target.value)}
                    placeholder={notifyCfg?.has_wecom_webhook ? '留空保持原 Webhook' : 'https://qyapi.weixin.qq.com/...'}
                    className="mt-1 w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </div>
              )}

              {wxChannel === 'serverchan' && (
                <div>
                  <label className="block text-zinc-400">Server酱 SendKey</label>
                  <input
                    type="password"
                    value={wxServerchanKey}
                    onChange={(e) => setWxServerchanKey(e.target.value)}
                    placeholder={notifyCfg?.has_serverchan_sendkey ? '留空保持原 SendKey' : 'SCT...'}
                    className="mt-1 w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </div>
              )}

              {wxChannel === 'qq_email' && (
                <div>
                  <label className="block text-zinc-400">接收 QQ 邮箱</label>
                  <input
                    type="email"
                    value={wxQqEmail}
                    onChange={(e) => setWxQqEmail(e.target.value)}
                    placeholder="290402028@qq.com"
                    className="mt-1 w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </div>
              )}
            </div>

            <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
              <label className="inline-flex cursor-pointer items-center gap-1.5 text-zinc-400">
                <input
                  type="checkbox"
                  checked={wxOnlyTrading}
                  onChange={(e) => setWxOnlyTrading(e.target.checked)}
                  className="h-3.5 w-3.5 rounded border-zinc-600 bg-zinc-900"
                />
                仅交易时段（09:15~15:05）自动推
              </label>
              <div className="flex items-center gap-2">
                <Button outline onClick={() => void handleSaveNotify()} disabled={savingNotify}>
                  {savingNotify ? '保存中…' : '保存配置'}
                </Button>
                <Button onClick={() => void handleTestWechat()} disabled={testingWechat}>
                  {testingWechat ? '发送中…' : '发一条测试微信'}
                </Button>
              </div>
            </div>
          </div>
        </div>

        {showRawJson && (
          <pre className="mt-3 max-h-80 overflow-auto whitespace-pre-wrap rounded-lg bg-zinc-950/70 p-3 font-mono text-xs text-zinc-300">
            {JSON.stringify(settingsData?.l2_risk_config || {}, null, 2)}
          </pre>
        )}
      </Card>

      <Card>
        <SectionTitle title="盘后发布控制面原始状态" />
        <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap rounded-lg bg-zinc-950/70 p-3 font-mono text-xs text-zinc-300">
          {JSON.stringify(pubStatus || {}, null, 2)}
        </pre>
      </Card>
    </div>
  )
}
