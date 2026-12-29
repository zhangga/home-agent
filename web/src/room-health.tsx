import { useCallback, useEffect, useRef, useState } from 'react'
import { Activity, CheckCircle2, ChevronRight, CircleAlert, CircleMinus, RefreshCw } from 'lucide-react'
import { Modal } from './layout'
import './room-health.css'

type Notice = 'queued' | 'unconfirmed' | null
type Incident = {
  started_at: number
  repaired_at: number | null
  recovered_at: number | null
  faults: string[]
  alert: Notice
  recovery: Notice
}
type Missed = {
  kind: 'alarm' | 'timer'
  fire_at: number
  reason: 'output' | 'overdue' | 'interrupted'
  result: 'pending' | 'room' | 'weixin' | 'unconfirmed' | 'expired'
}
type Health = {
  checked_at: number | null
  status: 'checking' | 'healthy' | 'paused' | 'stale' | 'fault'
  checks: { key: string; name: string; reason: string; ok: boolean | null }[]
  notices: { options: { id: string; name: string }[]; selected: string; status: 'off' | 'unavailable' | 'configured' }
  incidents: Incident[]
  missed: Missed[]
}
type Update = { action: 'check' } | { action: 'notifications'; member_id: string }

const format = (seconds: number, date = false) => {
  const d = new Date(seconds * 1000)
  const stamp = d.toTimeString().slice(0, date ? 5 : 8)
  return date ? `${d.getMonth() + 1} 月 ${d.getDate()} 日 ${stamp}` : stamp
}
const reason = { output: '未能播放', overdue: '已过响铃时间', interrupted: '播放中断' }
const result = { room: '已补报', weixin: '微信已提交', pending: '待补报', unconfirmed: '结果未确认', expired: '已过期' }

function History({ data }: { data: Health }) {
  return <div className="health-log">
    <h3>最近记录</h3>
    {!data.incidents.length && !data.missed.length && <p className="hint">暂无异常或漏响记录。</p>}
    {data.missed.length > 0 && <ul aria-label="漏响记录">
      {data.missed.map((item, i) => <li key={i}>
        <span>{format(item.fire_at, true)} · {item.kind === 'alarm' ? '闹钟' : '倒计时'}</span>
        <strong>{result[item.result]}</strong>
        <small>{reason[item.reason]}</small>
      </li>)}
    </ul>}
    {data.incidents.length > 0 && <ul aria-label="故障与恢复">
      {data.incidents.map(item => <li key={item.started_at}>
        <span>{item.faults.join('、')}</span>
        <strong className={item.recovered_at ? '' : 'health-warning'}>
          {item.recovered_at ? '已恢复' : '待恢复'}
        </strong>
        <small>{format(item.started_at, true)} 发现
          {item.repaired_at && ' · ' + format(item.repaired_at, true) + ' 尝试重连'}
          {item.recovered_at && ' · ' + format(item.recovered_at, true) + ' 恢复'}
        </small>
        {item.alert && <small>
          {item.alert === 'queued' ? '故障通知已提交微信' : '故障通知结果未确认'}
          {item.recovery && (item.recovery === 'queued' ? ' · 恢复通知已提交微信' : ' · 恢复通知结果未确认')}
        </small>}
      </li>)}
    </ul>}
  </div>
}

export function RoomHealth({ paused }: { paused: boolean }) {
  const [open, setOpen] = useState(false)
  const [data, setData] = useState<Health>()
  const [offline, setOffline] = useState(false)
  const [pending, setPending] = useState<Update['action']>()
  const [draft, setDraft] = useState<string>()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const revision = useRef(0)
  const busy = useRef(false)

  const refresh = useCallback(async (update?: Update) => {
    if (busy.current || (!update && document.hidden)) return
    const id = ++revision.current
    if (update) {
      busy.current = true
      setPending(update.action)
      setMessage('')
      setError('')
    }
    try {
      const response = await fetch('/api/health/room', {
        method: update ? 'POST' : 'GET', cache: 'no-store', redirect: 'error',
        headers: update ? { 'Content-Type': 'application/json' } : undefined,
        body: JSON.stringify(update), signal: AbortSignal.timeout(5000),
      })
      const snapshot = await response.json()
      if (id !== revision.current) return
      if (!response.ok || !Array.isArray(snapshot?.checks) || !snapshot.notices) {
        throw new Error(snapshot?.error || '未收到自检结果。')
      }
      setData(snapshot)
      setOffline(false)
      if (update?.action === 'notifications') {
        setDraft(undefined)
        setMessage(update.member_id ? '已保存通知接收人。' : '已关闭微信通知。')
      }
    } catch (err) {
      if (id !== revision.current) return
      if (!update || update.action === 'check') setOffline(true)
      if (update) setError(err instanceof Error && /[\u4e00-\u9fff]/.test(err.message)
        ? err.message : '未能确认结果，请重新自检。')
    } finally {
      if (update) { busy.current = false; setPending(undefined) }
    }
  }, [])

  useEffect(() => {
    const read = () => void refresh()
    read()
    const timer = window.setInterval(read, open ? 5000 : 15000)
    document.addEventListener('visibilitychange', read)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', read)
    }
  }, [refresh, open, paused])

  const status = offline ? 'stale' : paused ? 'paused' : data?.status ?? 'checking'
  const bad = data?.checks.filter(item => item.ok === false) ?? []
  const summary = {
    checking: '检查中', paused: '已暂停', healthy: '6 项正常', stale: '待核对', fault: bad.length + ' 项异常',
  }[status]
  const warn = status === 'fault' || status === 'stale'
  const notices = data?.notices
  const selected = draft ?? notices?.selected ?? ''
  return <>
    <button type="button" className={'health-open' + (warn ? ' health-warning' : '')}
      aria-haspopup="dialog" onClick={() => { setDraft(undefined); setError(''); setMessage(''); setOpen(true) }}>
      <Activity size={15} />自检 · {summary}<ChevronRight size={14} />
    </button>
    {open && <Modal title="设备与服务自检" wide close={() => setOpen(false)}>
      <div className="health-overview">
        <div>
          <strong className={warn ? 'health-warning' : ''}>{summary}</strong>
          <small>{status === 'paused' ? '恢复监听和唤醒后继续巡检' :
            status === 'stale' ? '未获取最新结果' :
            data?.checked_at ? format(data.checked_at) + ' 检查 · 每分钟自动巡检' : '正在等待首次检查'}</small>
        </div>
        <button className="btn secondary small" disabled={!!pending || paused} onClick={() => refresh({ action: 'check' })}>
          <RefreshCw size={14} />{pending === 'check' ? '检查中' : '立即自检'}
        </button>
      </div>
      {data && <div className="health-checks">
        {data.checks.map(item => {
          const ok = status === 'fault' || status === 'healthy' ? item.ok : null
          const Icon = ok === null ? CircleMinus : ok ? CheckCircle2 : CircleAlert
          return <span key={item.key} className={ok === false ? 'health-warning' : ''}>
            <Icon size={16} aria-label={ok === null ? '未检查' : ok ? '正常' : '异常'} />
            {ok === false ? item.reason : item.name}
          </span>
        })}
      </div>}
      {notices && <div className="health-notices">
        <h3>微信通知</h3>
        <p className="hint">连续异常 5 分钟后通知一次，恢复后再通知。漏响时优先在客厅补报，无法播报时用微信提醒。</p>
        <div>
          <select aria-label="微信通知接收人" value={selected} disabled={!!pending || offline}
            onChange={e => { setDraft(e.target.value); setError(''); setMessage('') }}>
            <option value="">关闭通知</option>
            {notices.options.map(option => <option key={option.id} value={option.id}>{option.name}</option>)}
          </select>
          <button className="btn secondary small" disabled={!!pending || offline ||
              (selected === notices.selected && notices.status !== 'unavailable')}
            onClick={() => refresh({ action: 'notifications', member_id: selected })}>保存设置</button>
        </div>
        {notices.status === 'unavailable'
          ? <p className="warnline">原接收人的微信关联不可用，请重新选择。</p>
          : !notices.options.length && <p className="hint">请先在成员档案中为成年成员关联独立微信实例。</p>}
        {message && <p className="hint" role="status">{message}</p>}
      </div>}
      {error && <p className="warnline" role="alert">{error}</p>}
      {data && <History data={data} />}
    </Modal>}
  </>
}
