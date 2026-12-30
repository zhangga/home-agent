import { useState } from 'react'
import { AirVent, CarFront, CircleAlert, KeyRound, LoaderCircle, RefreshCw, Search } from 'lucide-react'
import { Modal } from './layout'
import { InstanceGrants, request, type Instance, type Params, type Plugin } from './plugin-shared'

export type CarPlugin = Plugin<{
  bound: boolean
  vehicle: string
  readOnly: boolean
  climateOwner?: string | null
  climateOwners?: string[]
}>
type Candidate = { id: string; model: string; deviceSuffix: string; battery: number | null; sensors: number }
type Signal = {
  label: string
  group: string
  unit: string
  value: number | string | null
  quality: 'fresh' | 'stale' | 'undated' | 'missing' | 'offline'
  reportedAt?: string
}
type Snapshot = { checkedAt: string; offline: boolean | null; signals: Record<string, Signal> }
type Props = {
  plugin: CarPlugin
  connected: boolean
  disabled: boolean
  update: (value: CarPlugin) => void
  setBusy: (value: boolean) => void
}

function readingTime(signal: Signal) {
  if (signal.quality === 'missing') return '未提供'
  if (!signal.reportedAt) return '上报时间未知'
  const date = signal.reportedAt.replace('T', ' ').slice(0, 19)
  if (signal.quality === 'stale') return '已过期 · ' + date
  if (signal.quality === 'offline') return '上次上报 · ' + date
  return '上报于 ' + date.slice(5)
}

function Reading({ signal }: { signal: Signal }) {
  const { label, value, quality, unit } = signal
  return <div className={'car-reading ' + quality}>
    <dt>{label}</dt>
    <dd>{value ?? '—'}{value != null && unit && <span>{unit === 'min' ? ' 分钟' : unit}</span>}</dd>
    <dd className="car-time">{readingTime(signal)}</dd>
  </div>
}

function CarStatus({ snapshot }: { snapshot: Snapshot }) {
  const { signals, checkedAt, offline } = snapshot
  const readings = Object.entries(signals)
  function group(...names: string[]) {
    return <dl className="car-readings">
      {readings.filter(([, s]) => names.includes(s.group)).map(([id, s]) => <Reading key={id} signal={s} />)}
    </dl>
  }
  return <div className="car-snapshot" role="region" aria-label="车况快照">
    <p className="car-asof">查询时间 · {checkedAt.replace('T', ' ').slice(0, 19)}（北京时间）</p>
    {offline !== false && <p className="warnline"><CircleAlert size={16} />
      {offline ? 'HA 显示车辆离线，只能查看上次记录。' : '无法确认车辆是否在线，请核对各项上报时间。'}</p>}
    {group('battery', 'range')}
    <details open><summary>充电状态</summary>{group('charging')}</details>
    <details open><summary>空调与温度</summary>
      <p>开关和温度分别上报。设定温度不能说明空调是否开启。</p>
      {group('climate', 'temperature')}
    </details>
    <details><summary>车门、门锁与车窗</summary>
      <p>只显示各位置的上次记录，无法确认整车已锁好。车窗开度 0% 表示关闭。</p>
      {group('locks', 'doors', 'windows')}
    </details>
    <small>仅读取 HA 已有记录。各项上报时间独立，超过 5 分钟标为过期。此快照不会自动更新。</small>
  </div>
}

function ClimateAccess({ plugin, busy, run }: {
  plugin: CarPlugin
  busy: boolean
  run: (action: string, data?: Params) => void
}) {
  const [open, setOpen] = useState(false)
  const [selected, select] = useState<string[]>([])
  const [token, setToken] = useState('')
  const [confirmed, confirm] = useState(false)
  const { instances, settings } = plugin
  const owners = settings.climateOwners ?? (settings.climateOwner ? [settings.climateOwner] : [])
  const current = owners.map(id => instances.find(i => i.id === id))
  const ownerNames = owners.map((id, idx) => current[idx]?.name || id).join('、')
  const anyUnavailable = owners.some((id, idx) => {
    const inst = current[idx]
    return !inst || !inst.climateAuthorized
  })
  const candidates = instances.filter(i => i.climateEligible && i.authorized && !i.blocked)
  const validSelected = selected.filter(id => candidates.some(i => i.id === id))
  const ready = !busy && !owners.length && confirmed && token.trim() && validSelected.length > 0

  function close() {
    setOpen(false)
    setToken('')
    select([])
    confirm(false)
  }

  function toggle(id: string) {
    select(prev => prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id])
    confirm(false)
  }

  return <section className="car-climate-access" aria-label="前排空调控制授权">
    <div className="ha-buttons">
      <h3><AirVent size={17} />前排空调控制</h3>
      {owners.length > 0
        ? <button className="link danger" disabled={busy} onClick={() => run('disable-climate')}>撤销空调控制</button>
        : <button className="btn secondary small" disabled={busy || !candidates.length}
            onClick={() => setOpen(true)}>单独授权</button>}
    </div>
    {owners.length > 0
      ? <>
          <p>已授权「{ownerNames}」开关前排空调和调温，每次操作需两步口头或文字确认。{anyUnavailable && '当前存在受限助手，请核对访客模式、身份和助手挂载。'}撤销控制会保留查车权限。</p>
          {owners.length > 1 && <ul className="car-climate-owners" aria-label="已授权空调控制的助手">
            {owners.map((id, idx) => {
              const inst = current[idx]
              return <li key={id}>
                <span>{inst?.name || id} · {id}{inst && !inst.climateAuthorized ? '（当前受限）' : ''}</span>
                <button className="link danger" disabled={busy}
                  onClick={() => run('disable-climate', { instance: id })}>撤销此助手</button>
              </li>
            })}
          </ul>}
        </>
      : <p>默认关闭。可授权给已获查车授权的客厅助手或成年个人微信助手，每次操作需两步口头或文字确认。</p>}
    {!owners.length && !candidates.length && <small>请先给客厅或成年个人助手授权查车。访客模式下无法启用控制。</small>}
    {open && <Modal title="授权前排空调控制" close={close}>
      <p>理想 i6 · 本机编号 {settings.vehicle.slice(-6)}。允许开关前排空调和调温（16–30°C）。每次操作会先复述动作与温度，等本人下一轮确认后才下发；访客模式下暂停控制。</p>
      <div className="car-climate-form">
        <fieldset className="car-bind">
          <legend>允许控制空调的助手（可多选）</legend>
          {candidates.map(i => <label key={i.id}>
            <input type="checkbox" checked={selected.includes(i.id)}
              onChange={() => toggle(i.id)} />
            {i.name} · {i.id}
          </label>)}
        </fieldset>
        <label>HA 独立控制令牌
          <input type="password" autoComplete="new-password" value={token} onChange={e => setToken(e.target.value.trim())} />
        </label>
        <small>需单独安装 HA 前排空调扩展并明确开启控制。令牌仅保存在本机，不可复用查车令牌。授权检查不会向车辆发指令。</small>
        <div className="car-bind"><label>
          <input type="checkbox" checked={confirmed} disabled={!validSelected.length} onChange={e => confirm(e.target.checked)} />
          我已核对车辆和所选助手，允许通过两步确认控制前排空调
        </label></div>
      </div>
      <div className="modal-actions">
        <button className="btn secondary" onClick={close}>取消</button>
        <button className="btn primary" disabled={!ready} onClick={() => {
          run('enable-climate', { instances: validSelected, vehicle: settings.vehicle, confirm: confirmed, token })
          close()
        }}>确认授权控制</button>
      </div>
    </Modal>}
  </section>
}

export function CarPanel({ plugin, connected, disabled, update, setBusy }: Props) {
  const [candidates, setCandidates] = useState<Candidate[]>([])
  const [selected, select] = useState('')
  const [confirmed, confirm] = useState(false)
  const [status, setStatus] = useState<Snapshot>()
  const [modal, setModal] = useState<'disable' | Instance>()
  const [action, setAction] = useState('')
  const [error, setError] = useState('')
  const { enabled, settings, instances } = plugin
  const cleanup = instances.some(i => i.cleanup)
  const busy = disabled || !!action

  async function run(name: string, data: Params = {}) {
    if (busy) return
    setModal(undefined)
    setError('')
    setBusy(true)
    setAction(name)
    if (['discover', 'check', 'disable'].includes(name)) setStatus(undefined)
    if (name === 'discover') {
      setCandidates([])
      select('')
      confirm(false)
    }
    try {
      const result = await request(name === 'refresh' ? '' : name, data, 'home_car')
      if (name === 'discover') setCandidates(result.vehicles)
      else if (name === 'check') setStatus(result)
      else update(name === 'refresh' ? result.home_car : result)
    } catch (err) {
      setStatus(undefined)
      setError(err instanceof Error && err.name === 'Error' ? err.message : '操作结果未知，请刷新后再试。')
    } finally {
      setBusy(false)
      setAction('')
    }
  }

  return <section className="card panel car-panel" aria-label="理想 i6 车况">
    <div className="panel-top">
      <h2><CarFront size={21} />理想 i6<span className="car-badge">{(settings.climateOwners?.length || settings.climateOwner) ? '空调已授权' : '只读车况'}</span></h2>
      {connected && <button className={'btn small ' + (enabled ? 'secondary' : 'primary')} disabled={busy}
        onClick={() => enabled ? setModal('disable') : run('enable')}>{enabled ? '停用查车' : '启用查车'}</button>}
    </div>
    {!enabled && <p>通过 HA 的 ha-lixiang 集成查看电量、续航、充电、空调、温度和门窗。默认只读，前排空调控制需单独授权。</p>}
    {action && <p className="ha-ready" role="status"><LoaderCircle className="animate-spin" size={16} />{action === 'check' ? '正在读取车况…' : '正在处理…'}</p>}
    {error && <p className="warnline" role="alert">{error}</p>}
    {enabled && !settings.bound && <div className="car-bind">
      <p>先在 HA 配置 ha-lixiang，在「Li Auto 选项」中关闭「允许远程控制」。理想账号仅在 HA 里配置。</p>
      <div><button className="btn secondary small" disabled={busy} onClick={() => run('discover')}>
        <Search size={15} />发现车辆</button></div>
      {!!candidates.length && <fieldset disabled={busy}>
        <legend>选择一辆理想 i6</legend>
        {candidates.map(c => <label key={c.id}>
          <input type="radio" name="vehicle" checked={selected === c.id} onChange={() => {select(c.id); confirm(false)}} />
          <span>{c.model} · 本机编号 {c.id.slice(-6)} · {c.sensors} 项信号{c.battery != null && ' · 上次电量 ' + c.battery + '%'}
            {c.deviceSuffix && <small>请核对 HA 设备页地址中的设备编号，末六位为 {c.deviceSuffix}</small>}</span>
        </label>)}
        <label>
          <input type="checkbox" disabled={!selected} checked={confirmed} onChange={e => confirm(e.target.checked)} />
          我已核对车辆，并在 HA 的理想集成中关闭车控
        </label>
        <button className="btn primary small" disabled={!selected || !confirmed}
          onClick={() => run('bind', {vehicle: selected, controlDisabled: confirmed})}>绑定车辆</button>
      </fieldset>}
    </div>}
    {((enabled && settings.bound) || cleanup) && <div className="ha-grid">
      {enabled && settings.bound && <div>
        <div className="ha-buttons">
          <button className="btn primary small" disabled={busy} onClick={() => run('check')}>
            <RefreshCw size={15} />查询车况</button>
          <small>已绑定 · {settings.vehicle.slice(-6)}</small>
        </div>
        {status ? <CarStatus snapshot={status} /> : <p>查询只读取 HA 的现有记录，不会唤醒车辆。更换车辆请先停用查车。</p>}
      </div>}
      <div className="car-grants" role="region" aria-label="查车授权">
        <div className="ha-buttons"><h3><KeyRound size={17} />查车授权</h3>
          <button className="link" disabled={busy} onClick={() => run('refresh')}>刷新查车授权</button>
        </div>
        <InstanceGrants instances={instances} busy={busy} allowGrant={enabled && settings.bound}
          grant={i => setModal(i)} revoke={i => run('revoke', {instance: i.id})} />
        {cleanup && <p className="warnline">授权已失效，请核对工作区的 home_car 条目后重试清理。</p>}
        {enabled && <small>客厅在访客模式下暂停查询。新挂载需重启对应助手才会加载，撤销立即生效。</small>}
        {enabled && settings.bound && <ClimateAccess plugin={plugin} busy={busy} run={run} />}
      </div>
    </div>}
    {modal && <Modal title={modal === 'disable' ? '停用理想 i6 查车' : '授权查询车况'} close={() => setModal(undefined)}>
      {modal === 'disable' ? <p>移除车辆绑定、全部查车和空调控制授权。HA 连接、其他工具和理想集成的轮询不受影响。</p>
        : <p>允许「{modal.name}」通过 car_status 查询所选车辆的只读车况。不会提供定位、刷新或车控工具。</p>}
      <div className="modal-actions">
        <button className="btn secondary" onClick={() => setModal(undefined)}>取消</button>
        {modal === 'disable' ? <button className="btn destructive" onClick={() => run('disable')}>确认停用查车</button>
          : <button className="btn primary" onClick={() => run('grant', {instance: modal.id})}>确认授权查车</button>}
      </div>
    </Modal>}
  </section>
}
