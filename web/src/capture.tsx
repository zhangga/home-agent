import { useEffect, useState } from 'react'
import { ArrowRight, ChevronDown } from 'lucide-react'
import { onPhone, type AutoCaptureSummary, type CaptureStats, type WakeTurnRecord } from './api'
import './capture.css'

const reasons: Record<string, string> = {
  low_score: '声纹相似度低',
  ambiguous: '声纹分差太小',
  inconsistent: '前后声纹不一致',
  too_short: '人声太短',
  dropped_packets: '音频丢包',
  truncated: '音频被截断',
  bad_audio: '音频不完整',
  inactive: '声纹未启用',
  no_templates: '尚无声纹',
  asr_empty: '转写内容不足',
  asr_error: '识别出错',
  queue_full: '处理队列已满',
}
const reasonName = (key: string) => Object.hasOwn(reasons, key) ? reasons[key] : '其他原因'
const scoreText = (n: number | null) => n === null ? '—' : n.toFixed(4)
const turnStatus = (status: string, speaker?: string) =>
  speaker && status === `已回答（${speaker}）` ? '已回答' : status

// Keep the Mac's date and time, including on paired phones in a different time zone.
function MacTime({ at }: { at: string }) {
  return <time dateTime={at}><span>{at.slice(5, 10).replace('-', '/')}</span> {at.slice(11, 19)}</time>
}

function CaptureDetails({ stats, wakes }: { stats: CaptureStats; wakes: WakeTurnRecord[] }) {
  const counts = Object.entries(stats.reasons).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1])
  return (
    <div className="capture-detail" id="capture-detail">
      <div className="capture-section">
        <strong>最近唤醒记录{wakes.length ? `（${wakes.length} 条）` : ''}</strong>
        {wakes.length ? (
          <>
            <div className="capture-history capture-wakes">
              <table aria-label="最近唤醒记录">
                <thead><tr><th>时间</th><th>说话人</th><th>唤醒原话</th><th>结果</th></tr></thead>
                <tbody>
                  {wakes.map((item, index) => (
                    <tr key={item.time + index}>
                      <td className="capture-time">{item.time}</td>
                      <td><span className="capture-speaker">{item.speaker || '家人'}</span></td>
                      <td className="capture-utterance">{item.text || '—'}</td>
                      <td className="capture-status">{turnStatus(item.status, item.speaker)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <small>仅记录唤醒及追问原话，平时未唤醒的客厅闲聊不保存；保存在本机内存，服务重启后清空。</small>
          </>
        ) : (
          <p className="mt-2">本次运行还没有唤醒记录。平时未唤醒的客厅闲聊不会保存。</p>
        )}
      </div>

      <div className="capture-section">
        <strong>声纹未认出与异常明细</strong>
        <p className="mt-1">声纹未认出时仍按「家人」照常响应。此处统计声纹未认出原因及音频/识别异常，不含录音与闲聊原文。</p>
        {!stats.rejected ? <p className="mt-2">本次运行还没有未认出或异常记录。</p> : (
          <div className="capture-columns">
            <div>
              <strong>原因分布</strong>
              <dl>
                {counts.map(([reason, count]) => (
                  <div key={reason} className="stat">
                    <dt>{reasonName(reason)}</dt><dd><strong>{count} 段</strong></dd>
                  </div>
                ))}
              </dl>
            </div>
            {!!stats.recent.length && (
              <div>
                <strong>最近 {stats.recent.length} 条记录</strong>
                <div className="capture-history capture-metrics">
                  <table aria-label="最近未认出与异常片段">
                    <thead><tr><th>Mac 时间</th><th>原因</th><th>相似度</th><th>分差</th></tr></thead>
                    <tbody>
                      {stats.recent.map(({ at, reason, score, margin }, index) => (
                        <tr key={at + index}>
                          <td><MacTime at={at} /></td><td>{reasonName(reason)}</td>
                          <td>{scoreText(score)}</td><td>{scoreText(margin)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <small>分差是前两名的声纹相似度之差。没有评分时显示「—」。</small>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

export function CaptureReport({
  stats,
  wakes = [],
  autoCapture = false,
  autoCaptureSummary,
}: {
  stats: CaptureStats
  wakes?: WakeTurnRecord[]
  autoCapture?: boolean
  autoCaptureSummary?: AutoCaptureSummary
}) {
  const [open, setOpen] = useState(false)
  const [toggling, setToggling] = useState(false)
  const [overrideEnabled, setOverrideEnabled] = useState<boolean | null>(null)
  const [toggleError, setToggleError] = useState('')
  useEffect(() => {
    setOverrideEnabled(null)
  }, [autoCapture])
  const { rejected, recent: [last] } = stats
  const processed = stats.processed ?? 0
  const wakeCount = stats.wakes ?? wakes.length
  const identified = stats.identified ?? 0
  const latestWake = wakes[0]
  const effectiveEnabled = overrideEnabled !== null ? overrideEnabled : autoCapture
  const pendingCount = autoCaptureSummary?.pendingCount ?? 0

  async function toggleAutoCapture() {
    if (toggling) return
    const next = !effectiveEnabled
    setToggling(true)
    setToggleError('')
    try {
      const res = await fetch('/api/auto-capture', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: next }),
        cache: 'no-store',
        redirect: 'error',
        signal: AbortSignal.timeout(10000),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.error === 'string' ? data.error : '切换自动收录开关失败，请稍后重试。')
      }
      setOverrideEnabled(Boolean(data?.enabled ?? next))
    } catch (err) {
      setToggleError(err instanceof Error ? err.message : '切换自动收录开关失败，请稍后重试。')
    } finally {
      setToggling(false)
    }
  }

  return (
    <section className="card capture" aria-label="收录统计">
      <div className="capture-summary">
        <div className="min-w-0">
          <div className="flex items-center gap-3 flex-wrap">
            <h2>收录统计</h2>
            <span className={'badge ' + (pendingCount > 0 ? 'warn' : effectiveEnabled ? '' : 'quiet')}>
              <i />免唤醒自动收录：{effectiveEnabled ? '已开启' : '已关闭'}
              {pendingCount > 0 ? ` · ${pendingCount} 条待确认` : ''}
            </span>
            {!onPhone && (
              <>
                <button
                  type="button"
                  role="switch"
                  className="capture-switch"
                  aria-label="免唤醒自动收录"
                  aria-checked={effectiveEnabled}
                  disabled={toggling}
                  onClick={() => void toggleAutoCapture()}
                >
                  <span />
                </button>
                <a className="link capture-manage-link" href="#auto-capture">
                  管理与撤销 <ArrowRight size={14} />
                </a>
              </>
            )}
          </div>
          <small className="capture-subtitle">
            {latestWake?.text ? (
              <>最近唤醒 {latestWake.time} · {latestWake.speaker || '家人'}：「{latestWake.text}」</>
            ) : last ? (
              <>最近未认出/异常 <MacTime at={last.at} /> · {reasonName(last.reason)}</>
            ) : '本次运行内存统计，服务重启后重新计数'}
          </small>
          {toggleError && <p className="warnline mt-2" role="alert">{toggleError}</p>}
        </div>
        <div className="capture-totals">
          <span>本次运行</span>
          <span>已转写 <b>{processed}</b> 段</span>
          <span>唤醒 <b>{wakeCount}</b> 次</span>
          <span>声纹认出 <b>{identified}</b> 段</span>
          <span>未认出/异常 <b>{rejected}</b> 段</span>
        </div>
        <button className="btn secondary small" aria-expanded={open} aria-controls={open ? 'capture-detail' : undefined}
          onClick={() => setOpen(!open)}>
          查看明细 <ChevronDown size={16} className={open ? 'rotate-180' : ''} />
        </button>
      </div>
      {open && <CaptureDetails stats={stats} wakes={wakes} />}
    </section>
  )
}
