import { useCallback, useEffect, useRef, useState } from 'react'
import { AlarmClock, BellRing, ChevronDown, Plus, Timer, Volume2, X } from 'lucide-react'
import './timers.css'

type Item = {
  id: number
  kind: 'timer' | 'alarm'
  label: string
  fire_at: string
  remaining_s: number
  status: 'active' | 'ringing'
}
type Snapshot = { items: Item[]; alarm_volume: number; alarm_gradual: boolean; enabled: boolean; guest_mode: boolean }
type Action =
  | { action: 'create'; kind: 'timer'; label: string; seconds: number }
  | { action: 'create'; kind: 'alarm'; label: string; time: string }
  | { action: 'cancel'; id: number }
  | { action: 'adjust' | 'snooze'; id: number; seconds: number }
  | { action: 'settings'; alarm_volume?: number; alarm_gradual?: boolean }
type Save = (action: Action) => Promise<boolean>

const title = (item: Item) => item.label || (item.kind === 'timer' ? '倒计时' : '闹钟')
const two = (n: number) => String(n).padStart(2, '0')

async function request(action?: Action): Promise<Snapshot> {
  const res = await fetch('/api/timers', {
    method: action ? 'POST' : 'GET', headers: action ? { 'Content-Type': 'application/json' } : undefined,
    body: JSON.stringify(action), cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
  })
  const data = await res.json()
  if (!res.ok || !Array.isArray(data?.items) || typeof data.alarm_volume !== 'number') {
    throw new Error(data?.error || '未收到最新计时状态。')
  }
  return data
}

function useTimers() {
  const [state, setState] = useState<Snapshot>()
  const [saving, setSaving] = useState(false)
  const [offline, setOffline] = useState(false)
  const [error, setError] = useState('')
  const version = useRef(0)
  const reading = useRef(false)
  const writing = useRef(false)

  // Voice commands and other tabs may have changed the same timers.
  const refresh = useCallback(async () => {
    if (reading.current || writing.current || document.hidden) return
    reading.current = true
    const id = ++version.current
    try {
      const data = await request()
      if (id === version.current) {
        setState(data)
        setOffline(false)
      }
    } catch {
      if (id === version.current) setOffline(true)
    } finally {
      reading.current = false
    }
  }, [])

  useEffect(() => {
    void refresh()
    const timer = window.setInterval(refresh, 2000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      version.current++
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [refresh])

  async function save(action: Action) {
    if (writing.current || offline) return false
    version.current++
    writing.current = true
    setSaving(true)
    setError('')
    try {
      setState(await request(action))
      return true
    } catch (err) {
      setError(err instanceof Error && /[\u4e00-\u9fff]/.test(err.message)
        ? err.message : '操作结果未确认，请核对计时状态。')
      return false
    } finally {
      writing.current = false
      setSaving(false)
    }
  }
  return { state, offline, error, save, saving, refresh }
}

function Countdown({ item }: { item: Item }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const tick = () => setNow(Date.now())
    const interval = window.setInterval(tick, 1000)
    document.addEventListener('visibilitychange', tick)
    return () => {
      window.clearInterval(interval)
      document.removeEventListener('visibilitychange', tick)
    }
  }, [])
  const seconds = Math.max(0, Math.ceil((Date.parse(item.fire_at) - now) / 1000))
  return <span role="timer" className="timer-digits">
    {[Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60].map(two).join(':')}
  </span>
}

function TimeFields({ busy, submit }: { busy: boolean; submit: Save }) {
  const [alarm, setAlarm] = useState(false)
  const [time, setTime] = useState('07:00')
  const [amount, setAmount] = useState(['0', '5', '0'])
  const [label, setLabel] = useState('')
  const now = new Date()
  const day = time > two(now.getHours()) + ':' + two(now.getMinutes()) ? '今天' : '明天'
  const seconds = Number(amount[0]) * 3600 + Number(amount[1]) * 60 + Number(amount[2])
  const invalid = !alarm && (seconds < 1 || seconds > 86400)

  return <form className="timer-form" aria-label="新建计时器或闹钟" onSubmit={event => {
    event.preventDefault()
    if (!invalid) void submit(alarm ? { action: 'create', kind: 'alarm', label: label.trim(), time }
      : { action: 'create', kind: 'timer', label: label.trim(), seconds })
  }}>
    <fieldset disabled={busy}>
      <div className="segmented">
        <button type="button" aria-pressed={!alarm} onClick={() => setAlarm(false)}>倒计时</button>
        <button type="button" aria-pressed={alarm} onClick={() => setAlarm(true)}>单次闹钟</button>
      </div>
      {alarm ? <label className="timer-time">
        {time ? day : '时间'}
        <input type="time" aria-label="闹钟时间" required value={time} onChange={e => setTime(e.target.value)} />
      </label> : <div className="timer-duration">
        {['时', '分', '秒'].map((unit, i) => <label key={unit}>
          <input type="number" min="0" max={i === 0 ? 24 : 59} inputMode="numeric"
            aria-label={['小时', '分钟', '秒'][i]} value={amount[i]} onFocus={e => e.target.select()}
            onChange={e => setAmount(amount.map((v, j) => i === j ? e.target.value : v))} />
          {unit}
        </label>)}
      </div>}
      <input aria-label="名称" placeholder={alarm ? '名称（选填），如起床' : '名称（选填），如炖汤'}
        maxLength={32} value={label} onChange={e => setLabel(e.target.value)} />
      <button className="btn primary" type="submit" disabled={invalid}>{alarm ? '设置闹钟' : '开始倒计时'}</button>
    </fieldset>
    {invalid && <small>倒计时请设在 1 秒到 24 小时之间。</small>}
  </form>
}

function TimerRow({ item, busy, paused, save }: { item: Item; busy: boolean; paused: boolean; save: Save }) {
  const [amount, setAmount] = useState('5')
  const [unit, setUnit] = useState(60)
  const ringing = item.status === 'ringing'
  const seconds = Number(amount) * unit
  const valid = Number.isInteger(Number(amount)) && seconds >= 1 && seconds <= 86400
  const due = new Date(item.fire_at)
  const day = due.toDateString() === new Date().toDateString() ? '今天' : '明天'
  const time = two(due.getHours()) + ':' + two(due.getMinutes()) + (due.getSeconds() ? ':' + two(due.getSeconds()) : '')
  const Icon = ringing ? BellRing : item.kind === 'timer' ? Timer : AlarmClock
  return <div className={'timer-row' + (ringing ? ' ringing' : '')} role="group" aria-label={title(item)}>
    <div className="timer-label">
      <Icon size={21} />
      <div><strong>{title(item)}</strong>
        <small>{item.kind === 'timer' ? '倒计时' : '闹钟'} · {day} {time}</small>
      </div>
    </div>
    {ringing ? <strong role="status">正在响铃</strong> : <Countdown item={item} />}
    <div className="timer-actions">
      <div className="timer-step">
        <input type="number" min="1" max={86400 / unit} aria-label={ringing ? '稍后时长' : '调整时长'}
          value={amount} onFocus={e => e.target.select()} onChange={e => setAmount(e.target.value)} />
        <select aria-label="时长单位" value={unit} onChange={e => setUnit(Number(e.target.value))}>
          <option value={60}>分钟</option><option value={1}>秒</option>
        </select>
      </div>
      {ringing ? <button className="btn secondary small" disabled={busy || paused || !valid}
        onClick={() => save({ action: 'snooze', id: item.id, seconds })}>稍后再响</button> :
        <>
          <button className="btn secondary small" disabled={busy || paused || !valid || seconds >= item.remaining_s}
            onClick={() => save({ action: 'adjust', id: item.id, seconds: -seconds })}>提前</button>
          <button className="btn secondary small" disabled={busy || paused || !valid || seconds + item.remaining_s > 86400}
            onClick={() => save({ action: 'adjust', id: item.id, seconds })}>延后</button>
        </>}
      <button className={ringing ? 'btn small primary' : 'link'} disabled={busy}
        onClick={() => save({ action: 'cancel', id: item.id })}>{ringing ? '停止' : '取消'}</button>
    </div>
  </div>
}

function AlarmSettings({ state, busy, save }: { state: Snapshot; busy: boolean; save: Save }) {
  const [level, setLevel] = useState<number>()
  const dragging = useRef(false)
  const writing = useRef(false)
  const pending = useRef<number | undefined>(undefined)
  const volume = level ?? Math.round(state.alarm_volume * 100)

  // Keep keyboard focus, saving only the final value of overlapping input.
  async function commit(value: number) {
    pending.current = value
    if (writing.current) return
    writing.current = true
    while (pending.current !== undefined) {
      const next = pending.current
      pending.current = undefined
      await save({ action: 'settings', alarm_volume: next / 100 })
    }
    writing.current = false
    if (!dragging.current) setLevel(undefined)
  }
  return <div className="timer-sound">
    <label htmlFor="alarm-level"><Volume2 size={17} />响铃音量 <strong>{volume}%</strong></label>
    <input id="alarm-level" type="range" min="20" max="100" aria-label="响铃音量" aria-valuetext={volume + '%'}
      value={volume} disabled={busy && !writing.current} onChange={event => {
        setLevel(event.target.valueAsNumber)
        if (!dragging.current) void commit(event.target.valueAsNumber)
      }}
      onPointerDown={event => {
        dragging.current = true
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onPointerCancel={() => { dragging.current = false; setLevel(undefined) }}
      onPointerUp={event => {
        dragging.current = false
        void commit(event.currentTarget.valueAsNumber)
      }} />
    <div>渐强响铃
      <button type="button" role="switch" className="qa-switch" aria-label="渐强响铃"
        disabled={busy} aria-checked={state.alarm_gradual}
        onClick={() => save({ action: 'settings', alarm_gradual: !state.alarm_gradual })}><span /></button>
    </div>
    <small>倒计时和闹钟共用，不受夜间轻声影响。</small>
  </div>
}

export function Timers() {
  const { state, offline, error, save, saving, refresh } = useTimers()
  const [open, setOpen] = useState(false)
  const [creating, setCreating] = useState(false)
  const items = state?.items ?? []
  const ringing = items.filter(item => item.status === 'ringing')
  const paused = !state?.enabled || state.guest_mode
  const busy = saving || offline
  const first = items[0]

  return <section className="card timers" aria-label="计时器与闹钟">
    <div className="timer-head">
      <h2><button type="button" aria-expanded={open} aria-controls="timer-body"
        onClick={() => setOpen(!open)}>
        <AlarmClock size={21} />计时器与闹钟<ChevronDown size={16} />
      </button></h2>
      <div className="timer-summary">
        {offline ? '同步中断' : !state ? '正在读取…' : ringing.length ? '正在响铃' : !first ?
          '暂无计时任务' : open ? items.length + ' 个进行中' :
          <><span>{title(first)}</span><Countdown item={first} />{items.length > 1 && '另有 ' + (items.length - 1) + ' 个'}</>}
      </div>
      <button className="btn small secondary" disabled={busy || (paused && !creating)}
        onClick={() => { setCreating(!open || !creating); setOpen(true) }}>
        {open && creating ? <><X size={15} />取消新建</> : <><Plus size={15} />新建</>}
      </button>
    </div>
    {offline ? <div className="warnline flex flex-wrap gap-2 items-center" role="alert">
      暂时无法同步计时任务。<button className="link" onClick={refresh}>重试</button>
    </div> : error && <p className="warnline" role="alert">{error}</p>}
    {state && paused && <small>{state.guest_mode ? '访客模式下暂停响铃。' :
      '常驻唤醒未就绪，暂时无法响铃。'}仍可取消任务或修改响铃设置。</small>}
    <div id="timer-body" hidden={offline}>
      {creating && <div hidden={!open}><TimeFields busy={busy || paused} submit={async action => {
        const ok = await save(action)
        if (ok) setCreating(false)
        return ok
      }} /></div>}
      {(open ? items : ringing).map(item => <TimerRow key={item.id + item.status}
        item={item} busy={busy} paused={paused} save={save} />)}
      {open && state && <AlarmSettings state={state} busy={busy} save={save} />}
    </div>
  </section>
}
