import { useEffect, useRef, useState } from 'react'
import {
  BellRing,
  CloudSun,
  MapPin,
  Moon,
  Radio,
  Send,
  Square,
  Sunrise,
  Volume2,
} from 'lucide-react'
import {
  householdApi,
  type BriefingSettings,
  type BriefingsSnapshot,
  type HouseholdMember,
  type MorningBriefingPlan,
} from './household-api'

function weatherLabel(plan: MorningBriefingPlan): string {
  if (!plan.weather) return '离线或暂未获取天气（播报时自动略过天气段）'
  return plan.weather.compact_summary
}

export function BriefingsPanel({
  briefings,
  members,
  busy,
  run,
}: {
  briefings: BriefingsSnapshot
  members: HouseholdMember[]
  busy: boolean
  run: (action: () => Promise<unknown>) => Promise<void>
}) {
  const [localCfg, setLocalCfg] = useState<BriefingSettings>(briefings.settings)
  useEffect(() => {
    setLocalCfg(briefings.settings)
  }, [briefings.settings])
  const cfg = localCfg

  const [city, setCity] = useState(cfg.city || '北京')
  const [bedtimeTime, setBedtimeTime] = useState(cfg.bedtime_time || '21:00')
  const [dayTab, setDayTab] = useState<'today' | 'tomorrow'>('today')

  useEffect(() => {
    setCity(briefings.settings.city || '北京')
  }, [briefings.settings.city])

  useEffect(() => {
    setBedtimeTime(briefings.settings.bedtime_time || '21:00')
  }, [briefings.settings.bedtime_time])

  function toggleSetting<K extends keyof BriefingSettings>(key: K, value: BriefingSettings[K]) {
    setLocalCfg((prev) => ({ ...prev, [key]: value }))
    void run(() => householdApi.updateBriefingSettings({ [key]: value } as Partial<BriefingSettings>))
  }

  // Audio preview / speaker announce / manual WeChat send states
  const [previewPhase, setPreviewPhase] = useState<'idle' | 'loading' | 'playing'>('idle')
  const [announcing, setAnnouncing] = useState(false)
  const [sendingWeixin, setSendingWeixin] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const abortRef = useRef<AbortController | null>(null)

  function stopPreview() {
    abortRef.current?.abort()
    abortRef.current = null
    setPreviewPhase('idle')
  }

  useEffect(() => () => stopPreview(), [])

  const activeMorning = dayTab === 'today' ? briefings.morning_today : briefings.morning_tomorrow
  const bedtime = briefings.bedtime_tonight
  const linkedParents = members.filter((m) => m.role === 'parent' && m.instance_id)

  async function handleMorningPreview() {
    if (previewPhase !== 'idle') {
      stopPreview()
      return
    }
    stopPreview()
    setError('')
    setNotice('')
    setPreviewPhase('loading')
    const controller = new AbortController()
    const { signal } = controller
    abortRef.current = controller
    const timer = window.setTimeout(() => {
      stopPreview()
      setError('晨报试听超时，请重试。')
    }, 30000)
    signal.addEventListener('abort', () => clearTimeout(timer))
    try {
      const context = new AudioContext()
      signal.addEventListener('abort', () => void context.close())
      await context.resume()
      const res = await fetch('/api/household/briefings/morning/preview-audio', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: activeMorning.date }),
        cache: 'no-store',
        redirect: 'error',
        signal,
      })
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}))
        throw new Error(typeof errData?.error === 'string' ? errData.error : '试听合成失败，请稍后重试。')
      }
      const buffer = await context.decodeAudioData(await res.arrayBuffer())
      if (signal.aborted) return
      clearTimeout(timer)
      const source = context.createBufferSource()
      source.buffer = buffer
      source.connect(context.destination)
      source.onended = () => {
        if (!signal.aborted) stopPreview()
      }
      source.start()
      setPreviewPhase('playing')
    } catch (err) {
      if (!signal.aborted) {
        stopPreview()
        setError(err instanceof Error ? err.message : '试听失败，请检查浏览器音频权限或稍后重试。')
      }
    }
  }

  async function handleMorningAnnounce() {
    if (announcing) return
    setError('')
    setNotice('')
    setAnnouncing(true)
    try {
      const res = await householdApi.announceMorningBriefing(activeMorning.date)
      const outLabel = res.output === 'mac' ? 'Mac 本机音频' : '客厅音箱'
      setNotice(`已发送到${outLabel}测试播报晨报（不占用今日定时播报槽位）。`)
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法发送到音箱播报，请检查服务状态。')
    } finally {
      setAnnouncing(false)
    }
  }

  async function handleSendBedtimeNow() {
    if (sendingWeixin) return
    setError('')
    setNotice('')
    setSendingWeixin(true)
    try {
      const res = await householdApi.sendBedtimeSummaryNow()
      setNotice(`已提交睡前汇总至 ${res.recipients.join('、')} 的微信（不影响今晚定时推送）。`)
    } catch (err) {
      setError(err instanceof Error ? err.message : '发送微信汇总失败，请检查家长实例状态。')
    } finally {
      setSendingWeixin(false)
    }
  }

  return (
    <div className="bf-wrap">
      <section className="card panel">
        <div className="bf-top">
          <div>
            <h2 className="bf-heading">
              <CloudSun size={20} />
              早晚简报与天气设置
            </h2>
            <p className="hint mt-1">
              早上客厅音箱一站式播报天气穿衣、课表与日程（唤醒喊「麦克，早安」也可随时听）；每晚按防打扰原则仅在有增量信息时推送家长微信。
            </p>
          </div>
          <form
            className="bf-city-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (!city.trim()) return
              void run(() => householdApi.updateBriefingSettings({ city: city.trim() }))
            }}
          >
            <MapPin size={15} />
            <input
              aria-label="天气城市"
              value={city}
              onChange={(e) => setCity(e.target.value)}
              placeholder="城市名，如 北京"
              style={{ width: 120 }}
            />
            <button
              type="submit"
              className="btn secondary small"
              disabled={busy || !city.trim() || city.trim() === cfg.city}
            >
              保存城市
            </button>
          </form>
        </div>
        <div className="bf-weather-strip">
          <span className="hh-tag ok">当前城市：{cfg.city}</span>
          <span className="bf-weather-text">{weatherLabel(briefings.morning_today)}</span>
        </div>
        {notice && <p className="bf-notice" role="status">{notice}</p>}
        {error && <p className="warnline mt-2" role="alert">{error}</p>}
      </section>

      <div className="bf-grid">
        {/* Morning briefing card */}
        <section className="card panel bf-card">
          <div className="bf-card-head">
            <div className="bf-title-group">
              <Sunrise size={19} />
              <div>
                <h3>家庭晨报（客厅音箱）</h3>
                <small>与课程表共用定时窗口（{briefings.morning_today.broadcast_time}），不重复播报</small>
              </div>
            </div>
            <label className="bf-switch">
              <input
                type="checkbox"
                aria-label="启用家庭晨报"
                checked={cfg.morning_enabled}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_enabled', e.target.checked)}
              />
              <span>{cfg.morning_enabled ? '已开启' : '已关闭'}</span>
            </label>
          </div>

          <div className="bf-checks">
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.morning_include_weather}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_include_weather', e.target.checked)}
              />
              天气与穿衣/带伞建议
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.morning_include_courses}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_include_courses', e.target.checked)}
              />
              校内课与兴趣班
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.morning_include_schedules}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_include_schedules', e.target.checked)}
              />
              全家当日日程
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.morning_include_lists}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_include_lists', e.target.checked)}
              />
              买菜/共享清单摘要
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.morning_every_day}
                disabled={busy}
                onChange={(e) => toggleSetting('morning_every_day', e.target.checked)}
              />
              周末/无安排日也定时播天气
            </label>
          </div>

          <div className="bf-preview-box">
            <div className="bf-preview-top">
              <div className="bf-day-toggle" role="tablist" aria-label="晨报预览日期">
                <button
                  type="button"
                  role="tab"
                  aria-selected={dayTab === 'today'}
                  className="bf-day-btn"
                  onClick={() => setDayTab('today')}
                >
                  今日（{briefings.morning_today.calendar.weekday_zh}）
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={dayTab === 'tomorrow'}
                  className="bf-day-btn"
                  onClick={() => setDayTab('tomorrow')}
                >
                  明日（{briefings.morning_tomorrow.calendar.weekday_zh}）
                </button>
              </div>
              <span className={`hh-tag ${activeMorning.should_announce ? 'ok' : 'quiet'}`}>
                {activeMorning.should_announce
                  ? `预计 ${activeMorning.broadcast_time} 播报`
                  : activeMorning.blocked_reason || '当日静默'}
              </span>
            </div>
            <p className={'bf-speech' + (activeMorning.spoken_text ? '' : ' muted')}>
              {activeMorning.spoken_text || '该日暂无可播报的晨报内容。'}
            </p>
            {activeMorning.spoken_text && (
              <div className="bf-actions">
                <button
                  type="button"
                  className="btn secondary small"
                  aria-label={previewPhase !== 'idle' ? '停止试听晨报' : '本机试听晨报'}
                  onClick={() => void handleMorningPreview()}
                >
                  {previewPhase !== 'idle' ? <Square size={14} /> : <Volume2 size={14} />}
                  {previewPhase === 'loading' ? '合成中…' : previewPhase === 'playing' ? '停止试听' : '本机试听'}
                </button>
                <button
                  type="button"
                  className="btn secondary small"
                  aria-label="音箱播报晨报"
                  disabled={announcing}
                  onClick={() => void handleMorningAnnounce()}
                >
                  <Radio size={14} />
                  {announcing ? '发送中…' : '音箱播报'}
                </button>
              </div>
            )}
          </div>
          {cfg.morning_last_sent_date && (
            <div className="hh-meta">
              <BellRing size={13} />
              <span>最近自动播报：{cfg.morning_last_sent_date}</span>
            </div>
          )}
        </section>

        {/* Bedtime light summary card */}
        <section className="card panel bf-card">
          <div className="bf-card-head">
            <div className="bf-title-group">
              <Moon size={19} />
              <div>
                <h3>睡前轻汇总（家长微信）</h3>
                <small>仅推微信，不唤醒客厅音箱；静默防打扰</small>
              </div>
            </div>
            <label className="bf-switch">
              <input
                type="checkbox"
                aria-label="启用睡前轻汇总"
                checked={cfg.bedtime_enabled}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_enabled', e.target.checked)}
              />
              <span>{cfg.bedtime_enabled ? '已开启' : '已关闭'}</span>
            </label>
          </div>

          <form
            className="bf-time-row"
            onSubmit={(e) => {
              e.preventDefault()
              void run(() => householdApi.updateBriefingSettings({ bedtime_time: bedtimeTime }))
            }}
          >
            <label>
              每晚推送时间
              <input
                type="time"
                aria-label="睡前推送时间"
                value={bedtimeTime}
                onChange={(e) => setBedtimeTime(e.target.value)}
              />
            </label>
            <button
              type="submit"
              className="btn secondary small"
              disabled={busy || bedtimeTime === cfg.bedtime_time}
            >
              保存时间
            </button>
            <span className="bf-recips">
              接收家长：
              {bedtime.recipients.length
                ? bedtime.recipients.map((r) => r.name).join('、')
                : linkedParents.length
                  ? linkedParents.map((p) => p.name).join('、')
                  : '未关联微信实例'}
            </span>
          </form>

          <div className="bf-checks">
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.bedtime_only_incremental}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_only_incremental', e.target.checked)}
              />
              防打扰（无新增事项与天气突变时静默）
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.bedtime_include_courses}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_include_courses', e.target.checked)}
              />
              明日课表与带物提醒
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.bedtime_include_schedules}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_include_schedules', e.target.checked)}
              />
              明日日程
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.bedtime_include_lists}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_include_lists', e.target.checked)}
              />
              共享清单未买项
            </label>
            <label className="bf-check">
              <input
                type="checkbox"
                checked={cfg.bedtime_include_weather}
                disabled={busy}
                onChange={(e) => toggleSetting('bedtime_include_weather', e.target.checked)}
              />
              明日雨雪/降温预警
            </label>
          </div>

          <div className="bf-preview-box">
            <div className="bf-preview-top">
              <strong>
                今晚汇总预览（明日 {bedtime.date} {bedtime.calendar.weekday_zh}）
              </strong>
              <span className={`hh-tag ${bedtime.should_send ? 'ok' : 'quiet'}`}>
                {bedtime.should_send
                  ? `预计 ${bedtime.send_time} 推微信`
                  : bedtime.blocked_reason || '今晚静默'}
              </span>
            </div>
            <pre className="bf-pre">{bedtime.weixin_text}</pre>
            <div className="bf-actions">
              <button
                type="button"
                className="btn secondary small"
                disabled={sendingWeixin || !bedtime.recipients.length}
                onClick={() => void handleSendBedtimeNow()}
              >
                <Send size={14} />
                {sendingWeixin ? '发送中…' : '立即发一次到微信'}
              </button>
            </div>
          </div>
          {cfg.bedtime_last_sent_date && (
            <div className="hh-meta">
              <BellRing size={13} />
              <span>最近自动推送：{cfg.bedtime_last_sent_date}</span>
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
