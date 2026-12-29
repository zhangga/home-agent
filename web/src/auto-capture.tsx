import { useCallback, useEffect, useRef, useState } from 'react'
import {
  BellRing,
  Check,
  EarOff,
  Radio,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react'
import {
  householdApi,
  type AutoCaptureRecord,
  type AutoCaptureSnapshot,
  type ScheduleItem,
} from './household-api'

const KIND_LABELS: Record<AutoCaptureRecord['kind'], string> = {
  soft_memory: '家庭记忆',
  item_location: '物品位置',
  list_item: '共享清单',
  schedule: '日程 · 静音',
}

const STATUS_LABELS: Record<AutoCaptureRecord['status'], { label: string; cls: string }> = {
  applied: { label: '已收录', cls: 'ok' },
  pending: { label: '待确认', cls: 'warn' },
  unconfirmed: { label: '收录未确认', cls: 'warn' },
  reverted: { label: '已撤销', cls: 'quiet' },
  dismissed: { label: '已忽略', cls: 'quiet' },
}

function fmtTime(iso: string | null): string {
  if (!iso) return '尚未整理'
  return iso.replace('T', ' ').slice(0, 16)
}

export function AutoCapturePanel({
  schedules,
  onHouseholdChanged,
}: {
  schedules: ScheduleItem[]
  onHouseholdChanged: () => Promise<void>
}) {
  const [snap, setSnap] = useState<AutoCaptureSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const request = useRef<symbol | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    const current = Symbol()
    request.current = current
    try {
      const next = await householdApi.getAutoCapture()
      if (current !== request.current) return
      setSnap(next)
      setLoadError('')
    } catch (err) {
      if (current === request.current) setLoadError(err instanceof Error ? err.message : '暂时无法读取自动收录状态。')
    } finally {
      if (current === request.current) {
        request.current = null
        setLoading(false)
      }
    }
  }, [])

  useEffect(() => {
    void load()
    const id = window.setInterval(() => {
      if (!document.hidden && !request.current) void load()
    }, 5000)
    return () => window.clearInterval(id)
  }, [load])

  async function act(fn: () => Promise<string | void>) {
    // A poll started before a withdrawal must not restore the old memory.
    request.current = null
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const msg = await fn()
      if (msg) setNotice(msg)
      await Promise.all([load(), onHouseholdChanged()])
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败，请稍后重试。')
    } finally {
      setBusy(false)
    }
  }

  async function clear(scope: 'today' | 'all') {
    const res = await householdApi.clearAutoCapture(scope, scope === 'today')
    if (res.ov_failed) {
      setError(`还有 ${res.ov_failed} 条家庭记忆未能从 OpenViking 撤回。请稍后重试。`)
    }
    const prefix = scope === 'today' && !res.enabled ? '已关闭自动收录。' : ''
    return `${prefix}已撤回 ${res.reverted} 条记录，忽略 ${res.dismissed} 条待确认记录。`
  }

  const scheduleById = new Map(schedules.map((s) => [String(s.id), s]))
  const pendingRecords = (snap?.records ?? []).filter((r) => r.status === 'pending')
  const historyRecords = (snap?.records ?? []).filter((r) => r.status !== 'pending')
  const unconfirmedCount = snap?.unconfirmedCount ?? historyRecords.filter((r) => r.status === 'unconfirmed').length
  const config = loadError ? undefined : snap?.config
  const live = config?.runtimeSource === 'live'
  const canFlush = live && config.supported

  return (
    <div className="flex flex-col gap-4">
      <section className="card panel" aria-label="免唤醒自动收录控制">
        <div className="ac-head">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2.5">
              {snap?.enabled ? <Radio size={20} /> : <EarOff size={20} />}
              <h2>免唤醒自动收录（实验）</h2>
              <span className={'badge ' + (snap?.enabled ? '' : 'quiet')}>
                <i />{snap?.enabled ? '已开启' : '已关闭'}
              </span>
              {snap?.guestMode && <span className="badge warn"><i />访客模式停收中</span>}
              {snap?.paused && <span className="badge quiet"><i />监听已暂停</span>}
            </div>
            <p className="ac-subcopy">后台整理跟随麦克的运行时和模型，不影响客厅唤醒。</p>
            {config && (
              <p className="ac-subcopy wrap-anywhere" aria-live="polite">
                {live || config.runtimeSource === 'config' ? (
                  <>{live ? '麦克当前使用' : '仅显示配置值'} <strong>{config.runtime || '运行时未知'} · {config.model || '模型未知'}</strong>。</>
                ) : null}
                {canFlush
                  ? `开启后累计至少 ${config.min_utterances} 句，客厅安静 ${Math.round(config.idle_flush_s)} 秒或累计满 ${Math.round(config.max_interval_s / 60)} 分钟时整理。`
                  : live && config.model
                    ? '自动收录暂不支持这个运行时或模型，暂不整理。'
                    : '无法确认麦克的实时模型，暂不整理。'}
              </p>
            )}
          </div>
          <div className="ac-actions">
            <button
              type="button"
              role="switch"
              className="ac-switch"
              aria-label="开启免唤醒自动收录"
              aria-checked={!!snap?.enabled}
              disabled={busy || !snap}
              onClick={() =>
                snap &&
                void act(async () => {
                  const next = await householdApi.setAutoCapture(!snap.enabled)
                  setSnap(next)
                  return next.enabled
                    ? '已开启免唤醒自动收录。未认出声纹时按「家人」一并整理。'
                    : '已关闭免唤醒自动收录并清空待整理缓冲。'
                })
              }
            >
              <span />
            </button>
          </div>
        </div>

        <div className="ac-guardrails">
          <ShieldCheck size={16} />
          <span>
            长期偏好只保存在家庭 OpenViking。清单和新物品会标注「自动收录」，更改手动记录的物品位置前会先请你确认。自动日程默认静音，不会自动传话或修改课表。
          </span>
        </div>

        {snap && (
          <div className="ac-stats-bar">
            <span>待整理缓冲 <b>{snap.buffered}</b> 句</span>
            <span>今日已收录 <b>{snap.todayAppliedCount}</b> 条</span>
            <span>待确认 <b>{snap.pendingCount}</b> 条</span>
            {unconfirmedCount > 0 && <span>收录未确认 <b>{unconfirmedCount}</b> 条</span>}
            <span>上次整理：{fmtTime(snap.lastFlushAt)}</span>
            {snap.lastFlushSummary && <span>最近结果：{snap.lastFlushSummary}</span>}
          </div>
        )}

        <div className="ac-toolbar">
          <button
            className="btn secondary small"
            disabled={busy || !snap || !canFlush || snap.flushing || snap.buffered === 0}
            onClick={() =>
              void act(async () => {
                const res = await householdApi.flushAutoCapture()
                return res.message
              })
            }
          >
            <Sparkles size={15} />{snap?.flushing ? '整理中…' : '立即整理'}
          </button>
          <button
            className="btn secondary small"
            disabled={busy}
            onClick={() => void load()}
          >
            <RefreshCw size={15} />刷新
          </button>
          <button
            className="btn secondary small ac-stop-btn"
            disabled={busy || !snap || (!snap.enabled && !snap.todayAppliedCount && !snap.pendingCount && !unconfirmedCount)}
            onClick={() => void act(() => clear('today'))}
          >
            <Trash2 size={15} />关闭并撤回今日
          </button>
        </div>

        {notice && <p className="hint mt-3" role="status">{notice}</p>}
        {(error || loadError || snap?.lastError) && (
          <p className="warnline mt-3" role="alert">{error || loadError || snap?.lastError}</p>
        )}
      </section>

      {pendingRecords.length > 0 && (
        <section className="card panel ac-pending-card" aria-label="待确认的物品位置变更">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <h2>待确认覆盖（{pendingRecords.length}）</h2>
            <small className="light">以下物品已由家人主动记录过位置，自动收录不会静默覆盖</small>
          </div>
          {pendingRecords.map((rec) => {
            const prevLoc = String(rec.previous?.location ?? '')
            const nextLoc = String(rec.payload?.location ?? '')
            return (
              <div className="hh-row" key={rec.id}>
                <div className="hh-row-main">
                  <strong>{rec.title}</strong>
                  <span className="ml-2 hh-tag warn">待确认</span>
                  <div className="mt-1 text-sm">
                    原位置：<strong>{prevLoc || '—'}</strong> → 建议位置：<strong style={{ color: 'var(--green)' }}>{nextLoc || '—'}</strong>
                  </div>
                  <div className="hh-meta">
                    {rec.reason && <span>依据：{rec.reason}</span>}
                    <span>说话人：{rec.speaker || '家人'}</span>
                    <span>{fmtTime(rec.created_at)}</span>
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    className="btn primary small"
                    disabled={busy}
                    onClick={() =>
                      void act(async () => {
                        await householdApi.approveAutoCapture(rec.id)
                        return `已采纳「${rec.title}」的新位置。`
                      })
                    }
                  >
                    <Check size={14} />采纳
                  </button>
                  <button
                    className="btn secondary small"
                    disabled={busy}
                    onClick={() =>
                      void act(async () => {
                        await householdApi.dismissAutoCapture(rec.id)
                        return `已忽略「${rec.title}」的覆盖建议。`
                      })
                    }
                  >
                    <X size={14} />忽略
                  </button>
                </div>
              </div>
            )
          })}
        </section>
      )}

      <section className="card panel" aria-label="最近自动收录记录">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2>最近自动收录记录{historyRecords.length ? `（${historyRecords.length}）` : ''}</h2>
          {(!!snap?.activeAppliedCount || unconfirmedCount > 0) && (
            <button
              className="link"
              disabled={busy}
              onClick={() => void act(() => clear('all'))}
            >
              撤回全部历史自动收录
            </button>
          )}
        </div>

        {loading && !snap ? (
          <p>正在读取自动收录记录…</p>
        ) : loadError ? (
          <p>暂时无法读取自动收录记录，请刷新重试。</p>
        ) : !historyRecords.length ? (
          <div className="hh-empty">
            <p>还没有自动收录记录。开启上方开关后，客厅闲聊中识别出的高确定性家庭事实与长期偏好会显示在这里，每条都可一键撤销。</p>
          </div>
        ) : (
          <div>
            {historyRecords.map((rec) => {
              const st = STATUS_LABELS[rec.status] ?? { label: rec.status, cls: 'quiet' }
              const unconfirmed = rec.kind === 'soft_memory' && rec.status === 'unconfirmed'
              const showDetails = rec.kind !== 'soft_memory' || rec.status === 'applied'
              const sched = rec.kind === 'schedule' ? scheduleById.get(rec.target_id) : undefined
              const canEnableReminder = rec.status === 'applied' && rec.kind === 'schedule' && sched && sched.channel === 'none'
              return (
                <div className="hh-row" key={rec.id}>
                  <div className="hh-row-main">
                    <div className="flex flex-wrap items-center gap-2">
                      {showDetails && <strong>{rec.title}</strong>}
                      <span className="hh-tag">{KIND_LABELS[rec.kind] ?? rec.kind}</span>
                      <span className={'hh-tag ' + st.cls}>{st.label}</span>
                    </div>
                    {unconfirmed && <div className="mt-1 text-sm">这条记忆可能仍在家庭 OpenViking 中，请重试撤回。</div>}
                    {showDetails && rec.summary && <div className="mt-1 text-sm">{rec.summary}</div>}
                    <div className="hh-meta">
                      {showDetails && rec.reason && <span>依据：{rec.reason}</span>}
                      {showDetails && rec.speaker && <span>说话人：{rec.speaker}</span>}
                      <span>{fmtTime(rec.created_at)}</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {canEnableReminder && sched && (
                      <button
                        className="btn secondary small"
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            await householdApi.updateScheduleChannel(sched.id, 'auto')
                            return `已为「${sched.title}」开启微信/客厅提醒。`
                          })
                        }
                      >
                        <BellRing size={14} />开启提醒
                      </button>
                    )}
                    {(rec.status === 'applied' || unconfirmed) && (
                      <button
                        className="btn secondary small"
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            const result = await householdApi.revertAutoCapture(rec.id)
                            if (rec.kind === 'soft_memory' && (result.status !== 'reverted' || !result.ov_deleted)) {
                              throw new Error('家庭 OpenViking 撤回未确认，请稍后重试。')
                            }
                            return rec.kind === 'soft_memory' ? '已从家庭 OpenViking 撤回这条记忆。' : `已撤销「${rec.title}」。`
                          })
                        }
                      >
                        <RotateCcw size={14} />{unconfirmed ? '重试撤回' : '撤销'}
                      </button>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </section>
    </div>
  )
}
