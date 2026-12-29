import { useEffect, useRef, useState } from 'react'
import { Check, CheckCheck, Eye, EyeOff, MapPin, Package, PackageCheck, Pill, Plus, Trash2 } from 'lucide-react'
import { householdApi, type MedicineBatch, type Pickups } from './household-api'
import { Modal } from './layout'
import './intake.css'

type Actions = { busy: boolean; run: (action: () => Promise<unknown>) => Promise<void> }
type Closing = { station: string; ids: number[]; action: 'collect' | 'delete'; number?: number }

export function PickupPanel({ data, busy, run }: Actions & { data: Pickups }) {
  const [station, setStation] = useState('')
  const [code, setCode] = useState('')
  const [deadline, setDeadline] = useState('')
  const [time, setTime] = useState('')
  const [reused, setReused] = useState(false)
  const [notice, setNotice] = useState('')
  const [closing, setClosing] = useState<Closing | null>(null)
  const [revealed, setRevealed] = useState<{ station: string; codes: Map<number, string> } | null>(null)
  const [revealError, setRevealError] = useState('')
  const request = useRef(0)
  const revision = data.groups.flatMap(group => group.pickups.map(p => p.id)).join(',')

  function hide() {
    request.current++
    setRevealed(null)
  }
  useEffect(() => {
    hide()
    document.addEventListener('visibilitychange', hide)
    window.addEventListener('pagehide', hide)
    return () => {
      request.current++
      document.removeEventListener('visibilitychange', hide)
      window.removeEventListener('pagehide', hide)
    }
  }, [revision])
  useEffect(() => {
    if (!revealed) return
    const timer = window.setTimeout(hide, 30000)
    return () => clearTimeout(timer)
  }, [revealed])

  async function toggle(target: string) {
    hide()
    setRevealError('')
    if (revealed?.station === target) return
    const id = request.current
    try {
      const result = await householdApi.revealPickups(target)
      if (request.current !== id || document.hidden) return
      const rows = result.groups[0]?.pickups ?? []
      const current = data.groups.find(g => g.station === target)!.pickups
      if (current.length !== rows.length || current.some(p => !rows.find(r => r.id === p.id)?.code)) {
        setRevealError('取件清单有变化，请刷新后再查看。')
        return
      }
      setRevealed({ station: target, codes: new Map(rows.map(p => [p.id, p.code!])) })
    } catch (error) {
      if (request.current === id) setRevealError(error instanceof Error ? error.message : '加载取件码失败。')
    }
  }

  function register(again = false) {
    hide()
    setNotice('')
    void run(async () => {
      const result = await householdApi.registerPickup({
        station: station.trim(), code: code.trim(), deadline: time && deadline ? deadline + 'T' + time : deadline,
        new_delivery: again,
      })
      const status = result.entries[0].status
      if (status === 'collected') {
        setReused(true)
        return
      }
      setNotice({ new: '已登记 1 件快递。', updated: '已补充取件期限。', unchanged: '这件快递已在待取清单中。' }[status])
      setStation('')
      setCode('')
      setDeadline('')
      setTime('')
    })
  }

  function ask(target: Closing) {
    hide()
    setNotice('')
    setClosing(target)
  }

  return (
    <section className="card panel pickup-panel" aria-label="快递取件">
      <header className="pickup-heading">
        <div>
          <h2>待取快递</h2>
          <p>把取件短信或截图发给微信助手，说“帮全家记下这件快递”。</p>
        </div>
        {data.count > 0 && <span className="hh-tag">{data.groups.length} 个取件点 · {data.count} 件</span>}
      </header>
      <form className="hh-form pickup-form" autoComplete="off" onSubmit={e => {
        e.preventDefault()
        if (!busy && code.trim() && station.trim()) register()
      }}>
        <label>取件点<input value={station} maxLength={64} required disabled={busy} placeholder="如东门驿站"
          onChange={e => setStation(e.target.value)} /></label>
        <label>取件码<input value={code} maxLength={36} required disabled={busy} placeholder="保留前导零和分段"
          autoComplete="off" spellCheck={false} onChange={e => setCode(e.target.value)} /></label>
        <label>截止日期（可选）<input type="date" value={deadline} disabled={busy}
          onChange={e => { setDeadline(e.target.value); if (!e.target.value) setTime('') }} /></label>
        <label>截止时间（可选）<input type="time" value={time} disabled={busy || !deadline} onChange={e => setTime(e.target.value)} /></label>
        <button className="btn primary small" disabled={busy || !station.trim() || !code.trim()}>
          <Plus size={16} />登记快递
        </button>
      </form>
      {notice && <p className="pickup-notice" role="status">{notice}</p>}
      {revealError && <p className="warnline" role="alert">{revealError}</p>}
      {data.count === 0 ? (
        <div className="hh-empty pickup-empty">
          <PackageCheck size={32} strokeWidth={1.5} />
          <strong>没有待取的快递</strong>
          <p>登记后，可以直接问麦克“今天有几个快递？”</p>
        </div>
      ) : data.groups.map(({ station: name, pickups }) => {
        const visible = revealed?.station === name
        return (
          <article className="pickup-station" aria-label={name} key={name}>
            <div className="pickup-heading">
              <h3><MapPin size={17} /><span>{name}</span><small>{pickups.length} 件</small></h3>
              <div className="pickup-buttons">
                <button className="btn small secondary" disabled={busy} onClick={() => void toggle(name)}>
                  {visible ? <EyeOff size={15} /> : <Eye size={15} />}{visible ? '隐藏取件码' : '显示取件码'}
                </button>
                {pickups.length > 1 && <button className="btn small secondary" disabled={busy}
                  onClick={() => ask({ station: name, action: 'collect', ids: pickups.map(p => p.id) })}>
                  <CheckCheck size={16} />本站已取完
                </button>}
              </div>
            </div>
            {pickups.map((p, i) => (
              <div className="pickup-row" key={p.id}>
                <div className="pickup-code">
                  <Package size={16} /><span>第 {i + 1} 件</span>
                  {visible ? <strong>{revealed.codes.get(p.id)}</strong> : <span aria-label="取件码已隐藏">••••••</span>}
                </div>
                <div className="pickup-date">
                  {p.deadline && <span className={p.overdue ? 'hh-tag warn' : ''}>
                    {p.overdue ? '已过取件期限' : '截止'} {p.deadline.replace('T', ' ')}
                  </span>}
                  <span>{p.created_at.slice(0, 16).replace('T', ' ')} 登记</span>
                </div>
                <div className="pickup-buttons">
                  <button className="btn small secondary" disabled={busy}
                    onClick={() => ask({ station: name, ids: [p.id], action: 'collect', number: i + 1 })}>
                    <Check size={15} />已取
                  </button>
                  <button className="icon danger" disabled={busy} aria-label={'删除第 ' + (i + 1) + ' 件快递'}
                    onClick={() => ask({ station: name, ids: [p.id], action: 'delete', number: i + 1 })}>
                    <Trash2 size={16} />
                  </button>
                </div>
              </div>
            ))}
          </article>
        )
      })}
      {data.count > 0 && <p className="pickup-hint">取件码显示 30 秒后自动隐藏。标记已取后会清除取件码。</p>}
      {reused && <Modal title="确认是新包裹？" close={() => setReused(false)}>
        <p>过去 7 天内，这个取件点的同一取件码已核销。只有新包裹恰好用到同一个码时才需要重新登记。</p>
        <div className="modal-actions">
          <button className="btn secondary" onClick={() => setReused(false)}>取消</button>
          <button className="btn primary" disabled={busy} onClick={() => { setReused(false); register(true) }}>登记新包裹</button>
        </div>
      </Modal>}
      {closing && <Modal title={closing.action === 'collect' ? '确认已取？' : '删除误录的快递？'} close={() => setClosing(null)}>
        <strong className="wrap-anywhere">{closing.station} · {closing.number ? '第 ' + closing.number + ' 件' : '共 ' + closing.ids.length + ' 件'}</strong>
        <p>{closing.action === 'collect' ? '确认后将清除这些包裹的取件码。' : '只移除本条记录，不会标记为已取。'}</p>
        <div className="modal-actions">
          <button className="btn secondary" onClick={() => setClosing(null)}>取消</button>
          <button className={'btn ' + (closing.action === 'collect' ? 'primary' : 'destructive')} disabled={busy} onClick={() => {
            setClosing(null)
            void run(async () => {
              const result = await householdApi.closePickups(closing.action, closing.ids)
              setNotice((closing.action === 'collect' ? '已取 ' : '已删除 ') + result.count + ' 件快递。')
            })
          }}>{closing.action === 'collect' ? '确认已取' : '确认删除'}</button>
        </div>
      </Modal>}
    </section>
  )
}

export function MedicineLabels({ batches, busy, run }: Actions & { batches: MedicineBatch[] }) {
  const [removing, setRemoving] = useState<MedicineBatch | null>(null)
  return (
    <div className="medicine-labels">
      {batches.map(batch => (
        <div key={batch.batch_id}>
          <Pill size={15} /><span>{batch.specification || '规格未核实'}</span>
          <span>包装有效期 {batch.expires_on || '未核实'}</span>
          <button className="icon danger" aria-label={'删除药盒批次 ' + batch.item_name + ' ' + batch.expires_on}
            disabled={busy} onClick={() => setRemoving(batch)}><Trash2 size={15} /></button>
        </div>
      ))}
      {removing && <Modal title="删除这批药盒？" close={() => setRemoving(null)}>
        <strong className="wrap-anywhere">{removing.item_name} · {removing.specification || '规格未核实'}</strong>
        <p>包装有效期 {removing.expires_on || '未核实'}。删除最后一批后，随药盒新建的位置也会移除。</p>
        <div className="modal-actions">
          <button className="btn secondary" onClick={() => setRemoving(null)}>取消</button>
          <button className="btn destructive" disabled={busy} onClick={() => {
            setRemoving(null)
            void run(() => householdApi.deleteMedicine(removing.batch_id))
          }}>确认删除</button>
        </div>
      </Modal>}
    </div>
  )
}
