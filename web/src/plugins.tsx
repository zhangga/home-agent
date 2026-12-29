import { useEffect, useState, type FormEvent } from 'react'
import {
  ArrowUpRight, Boxes, Check, CircleAlert, CircleCheck, ExternalLink, HousePlug, KeyRound,
  LoaderCircle, Network, Plug, RefreshCw, Search, Server, ShieldCheck, UsersRound,
} from 'lucide-react'
import { Head, Modal } from './layout'
import { InstanceGrants, request, type Instance, type Plugin, type Params } from './plugin-shared'
import { CarPanel, type CarPlugin } from './li-auto'
import './plugins.css'

type Settings = {
  mode: 'existing' | 'managed'
  url: string
  port: number
  hasToken: boolean
  image: string
  context: string
}
type PluginList = { home_assistant: Plugin<Settings>; home_car: CarPlugin }
type Inventory = {
  devices: number
  entities: number
  disabled: number
  automations: number
  domains: Record<string, number>
  platforms: Record<string, number>
}
type Health = { code: string; message: string; inventory?: Inventory }
type Confirmation = { action: 'disable' | 'forget' | 'grant' | 'start' | 'stop' | 'restart'; instance?: Instance }
const containerNames: Record<string, string> = {
  absent: '尚未创建', running: '运行中', exited: '已停止', created: '待启动', restarting: '重启中',
  paused: '已暂停', dead: '异常退出', removing: '移除中',
}
const confirmations = {
  disable: ['停用 Home Assistant 插件', '停用插件'],
  forget: ['移除本机令牌', '移除令牌'],
  grant: ['授权助手检查连接', '确认授权'],
  start: ['启动专用 Home Assistant', '确认启动'],
  stop: ['停止专用 Home Assistant', '确认停止'],
  restart: ['重启专用 Home Assistant', '确认重启'],
}

function InventorySummary({ data }: { data: Inventory }) {
  return <div className="ha-inventory">
    <div className="ha-totals">
      <div><b>{data.devices}</b>关联设备</div>
      <div><b>{data.entities}</b>已启用实体</div>
      <div><b>{data.disabled}</b>已禁用实体</div>
    </div>
    {Object.keys(data.platforms).length > 0 && <p>按集成统计</p>}
    <div className="ha-platforms">{Object.entries(data.platforms).map(([name, count]) =>
      <span key={name}>{name} <b>{count}</b></span>)}</div>
    {Object.keys(data.domains).length > 0 && <details>
      <summary>按实体类型查看</summary>
      <div className="ha-platforms">{Object.entries(data.domains).map(([name, count]) =>
        <span key={name}>{name} <b>{count}</b></span>)}</div>
    </details>}
    <small>按已启用的注册实体统计，集成和类型各列出前 20 项。设备在线状态请在 HA 中查看。</small>
  </div>
}

function HomeAssistant({ initial }: { initial: PluginList }) {
  const [plugin, setPlugin] = useState(initial.home_assistant)
  const [car, setCar] = useState(initial.home_car)
  const [carBusy, setCarBusy] = useState(false)
  const saved = plugin.settings
  const [mode, setMode] = useState(saved.mode || 'existing')
  const [url, setUrl] = useState(saved.mode === 'existing' ? saved.url : '')
  const [port, setPort] = useState(String(saved.port || 8123))
  const [token, setToken] = useState('')
  const [health, setHealth] = useState<Health>()
  const [container, setContainer] = useState('')
  const [active, setBusy] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [modal, setModal] = useState<Confirmation>()
  const busy = active || carBusy
  const managed = saved.mode === 'managed'
  const same = mode === saved.mode && (managed ? Number(port) === saved.port : url.trim() === saved.url)
  const dirty = !same || !!token
  const authorized = plugin.instances.filter(i => i.authorized)
  const inventory = health?.inventory

  function resetForm(settings: Settings) {
    setMode(settings.mode || 'existing')
    setUrl(settings.mode === 'existing' ? settings.url : '')
    setPort(String(settings.port || 8123))
    setToken('')
  }

  async function run(action: string, data: Params = {}) {
    if (busy) return
    setBusy(action)
    setModal(undefined)
    setMessage('')
    setError('')
    if (!['grant', 'revoke', 'inspect'].includes(action)) setHealth(undefined)
    if (['start', 'stop', 'restart', 'inspect'].includes(action)) setContainer('')
    try {
      const result = await request(action === 'refresh' ? '' : action, data)
      const reply = action === 'refresh' ? result.home_assistant : result
      if (action === 'refresh') setCar(result.home_car)
      if (car?.enabled && ['configure', 'disable', 'forget'].includes(action)) {
        setCar((await request('')).home_car)
      }
      if (action === 'check' || action === 'discover') {
        setHealth(reply)
      } else if (reply.container) {
        setContainer(reply.container)
      } else {
        setPlugin(reply)
        if (action !== 'grant' && action !== 'revoke') {
          resetForm(reply.settings)
          if (action !== 'disable' && action !== 'enable') setContainer('')
        }
        if (action === 'configure') setMessage('设置已保存。' + (reply.settings.hasToken ? '可以检查连接了。' : '请在 HA 完成初始化并创建长期访问令牌。'))
        if (action === 'grant') setMessage('已写入挂载配置。请在方便时重启该助手以加载工具。')
        if (action === 'revoke') setMessage('授权已撤销。旧会话也无法再查询。')
        if (action === 'forget') setMessage('本机令牌已移除。需要彻底作废时，请在 HA 个人资料中撤销。')
      }
    } catch (err) {
      setError(err instanceof Error && err.name === 'Error' ? err.message : '操作结果未知，请刷新状态后再试。')
    } finally {
      setBusy('')
    }
  }

  function save(event: FormEvent) {
    event.preventDefault()
    const target: Params = mode === 'existing' ? { mode, url: url.trim() } : { mode, port: Number(port) }
    if (token) target.token = token
    void run('configure', target)
  }

  return <div className="ha-page">
    <section className={'ha-banner card' + (plugin.enabled ? ' enabled' : '')} aria-label="Home Assistant 插件">
      <div className="ha-emblem"><HousePlug size={32} strokeWidth={1.6} /></div>
      <div className="ha-title">
        <h2>{plugin.name}<span className={'recording ' + (plugin.enabled ? '' : 'inactive')}><i />{plugin.enabled ? '已启用' : '已停用'}</span></h2>
        <p>{plugin.enabled ? '按需使用，无常驻插件进程。连接检查、查车和前排空调控制分别授权。'
          : '连接家庭自动化服务。启用后可接入已有 HA，也可以单独启动本机专用容器。'}</p>
      </div>
      <button className={'btn ' + (plugin.enabled ? 'secondary' : 'primary')} disabled={!!busy}
        onClick={() => plugin.enabled ? setModal({ action: 'disable' }) : run('enable')}>
        {plugin.enabled ? '停用插件' : <><Plug size={17} />启用插件</>}
      </button>
    </section>
    {error && <p role="alert" className="warnline">{error}</p>}
    {(message || active) && <p role="status" className="ha-notice">
      {active ? <><LoaderCircle size={17} className="animate-spin" />{busy === 'start' ? '正在启动，首次下载镜像可能需要几分钟…' : '正在处理…'}</> : <><Check size={17} />{message}</>}
    </p>}
    {!plugin.enabled && <div className="ha-idle">
      <ShieldCheck size={20} /><p>{saved.url ? '连接设置已保留。重新启用后需要按助手重新授权。' : '未连接家庭设备，也未给任何助手添加工具。'}停用插件不会停止 HA 或其中的自动化。</p>
    </div>}
    <div className="ha-grid">
      {plugin.enabled && <section className="card panel" aria-label="连接设置">
        <div className="panel-top"><h2><Network size={20} />连接设置</h2>
          {same && saved.url && (!managed || container === 'running') && <a className="link" href={saved.url} target="_blank" rel="noreferrer">
            打开 HA <ArrowUpRight size={16} /></a>}
        </div>
        <form onSubmit={save} autoComplete="off">
          <fieldset disabled={!!busy} className="ha-form">
            <div className="segmented" role="group" aria-label="接入方式">
              {(['existing', 'managed'] as const).map(m =>
                <button key={m} type="button" aria-pressed={mode === m} onClick={() => {setMode(m); setToken('')}}>
                  {m === 'existing' ? '已有 HA' : '本机托管'}
                </button>)}
            </div>
            {mode === 'existing' ? <label>Home Assistant 地址
              <input type="url" required maxLength={512} placeholder="http://homeassistant.local:8123"
                value={url} onChange={e => {setUrl(e.target.value); setToken('')}} />
              <small>填写根地址。远程连接使用 HTTPS，局域网 HTTP 只适用于可信网络。</small>
            </label> : <label>本机端口
              <input type="number" min={1024} max={65535} required value={port}
                onChange={e => {setPort(e.target.value); setToken('')}} />
              <small>只允许本机访问。需要 {saved.context === 'orbstack' ? 'OrbStack' : 'Docker Engine'} 和 Compose。保存后再启动容器，不会自动安装。</small>
            </label>}
            <label>长期访问令牌
              <input type="password" maxLength={4096} autoComplete="new-password" spellCheck={false}
                placeholder={same && saved.hasToken ? '已保存，留空保持不变' : '可在 HA 首次设置后填写'}
                value={token} onChange={e => setToken(e.target.value)} />
              <small>在 HA 个人资料的「安全」中创建。仅保存在本机，不向助手提供。</small>
            </label>
            {!same && saved.hasToken && <p className="warnline">更换地址或接入方式不会沿用旧令牌。{authorized.length > 0 && '请先撤销已有授权。'}</p>}
            {car?.enabled && dirty && <p className="warnline">更换连接或令牌会解除车辆绑定，撤销查车和空调控制授权。</p>}
            <div className="ha-buttons">
              <button className="btn primary" disabled={!dirty || (!same && authorized.length > 0)}>保存设置</button>
              {dirty && <button type="button" className="link" onClick={() => resetForm(saved)}>取消更改</button>}
              {saved.hasToken && !dirty && <button type="button" className="link danger" onClick={() => setModal({action: 'forget'})}>移除令牌</button>}
            </div>
          </fieldset>
        </form>
        <div className="ha-health">
          <div className="ha-buttons">
            <button className="btn secondary small" disabled={!!busy || dirty || !saved.url} onClick={() => run('check')}><RefreshCw size={15} />检查连接</button>
            <button className="btn secondary small" disabled={!!busy || dirty || !saved.hasToken} onClick={() => run('discover')}><Search size={15} />发现设备</button>
          </div>
          {health && !dirty ? <p role="status" className={health.code === 'ready' ? 'ha-ready' : 'warnline'}>
            {health.code === 'ready' ? <CircleCheck size={17} /> : <CircleAlert size={17} />}{health.message}</p>
            : <small>{dirty ? '先保存更改，再检查连接。' : '只在手动检查或助手查询时访问 HA。'}</small>}
          {!dirty && inventory && <InventorySummary data={inventory} />}
        </div>
      </section>}
      <div className="ha-side">
        {managed && <section className="card panel" aria-label="专用容器">
          <div className="panel-top">
            <h2><Boxes size={20} />专用容器</h2>
            <button className="link" disabled={!!busy} onClick={() => run('inspect')}><RefreshCw size={15} />刷新状态</button>
          </div>
          <div className="ha-server"><Server size={19} />{containerNames[container] || '尚未检查'} · {saved.url}</div>
          <p>HA {saved.image.split(':').at(-1)} · {saved.context} · 内存上限 1 GB</p>
          <div className="ha-buttons">
            {plugin.enabled && (container === 'running'
              ? <button className="btn secondary small" disabled={!!busy || dirty} onClick={() => setModal({action:'restart'})}>重启容器</button>
              : <button className="btn primary small" disabled={!!busy || dirty} onClick={() => setModal({action:'start'})}>启动容器</button>)}
            {!['absent', 'created', 'exited'].includes(container) &&
              <button className="btn secondary small danger" disabled={!!busy} onClick={() => setModal({action:'stop'})}>停止容器</button>}
          </div>
          <small>首次启动后，打开 HA 完成初始化。停止会中断所有自动化，保留配置目录。</small>
        </section>}
        {(plugin.enabled || plugin.instances.length > 0) && <section className="card panel" aria-label="助手授权">
          <div className="panel-top">
            <h2><UsersRound size={20} />助手授权<span className="count">{authorized.length}</span></h2>
            <button className="link" disabled={!!busy || dirty} onClick={() => run('refresh')}><RefreshCw size={15} />刷新授权</button>
          </div>
          <p className="ha-scope"><KeyRound size={17} />只读工具 · 检查 HA 是否就绪</p>
          <InstanceGrants instances={plugin.instances} busy={!!busy} allowGrant={saved.hasToken && !dirty}
            grant={instance => setModal({action:'grant', instance})} revoke={i => run('revoke', {instance: i.id})} />
          {plugin.enabled && <small>{!saved.hasToken ? '先保存连接地址和令牌，再选择助手。' : '新挂载需要重启对应助手才会加载。撤销立即生效，不会自动重启助手。'}</small>}
          {plugin.instances.some(i => i.cleanup) && <p className="warnline">原配置可能已编辑。请检查工作区中的 home_assistant 条目，再重试清理。</p>}
        </section>}
      </div>
    </div>
    {car && ((plugin.enabled && saved.hasToken) || car.instances.some(i => i.cleanup)) &&
      <CarPanel key={String(car.enabled) + car.settings.vehicle} plugin={car} update={setCar}
        disabled={!!active || dirty} setBusy={setCarBusy} connected={plugin.enabled && saved.hasToken} />}
    {modal && <Modal title={confirmations[modal.action][0]} close={() => setModal(undefined)}>
      {modal.action === 'disable' && <p>将立即撤销 {authorized.length} 个助手的授权并移除插件挂载。{car?.enabled && '同时解除车辆绑定，撤销查车和空调控制授权。'}保留本机连接设置，Home Assistant 和自动化继续运行。</p>}
      {modal.action === 'forget' && <p>移除后，所有已授权助手都会失去连接，检查连接的授权仍然保留。{car?.enabled && '车辆绑定、查车与空调控制授权将移除。'}在 HA 中创建的令牌仍有效。</p>}
      {modal.action === 'grant' && <p>向「{modal.instance?.name}」的 {modal.instance?.runtime} 工作区添加只读工具 ha_status。它只能检查连接。不会自动重启助手。</p>}
      {modal.action === 'start' && <p>将在 {saved.context} 启动专用容器。首次启动会下载固定版本镜像并创建本机配置目录，端口为 {saved.port}。</p>}
      {['restart','stop'].includes(modal.action) && <>
        <p>会中断此 HA 实例内的全部设备连接和自动化，包括其他助手正在使用的服务。配置和数据会保留。</p>
        <p className="warnline">{inventory
          ? '上次发现 ' + inventory.devices + ' 台关联设备、' + inventory.automations + ' 个自动化实体，实际影响可能更多。'
          : '当前没有设备清单。请先在 HA 核对受影响的设备和自动化。'}</p>
        {container === 'running' && <a href={saved.url} target="_blank" rel="noreferrer" className="link">前往 HA 核对 <ExternalLink size={15} /></a>}
      </>}
      <div className="modal-actions">
        <button className="btn secondary" onClick={() => setModal(undefined)}>取消</button>
        <button className={'btn ' + (['start', 'grant'].includes(modal.action) ? 'primary' : 'destructive')}
          onClick={() => run(modal.action, modal.instance ? {instance: modal.instance.id} : {confirm: true})}>
          {confirmations[modal.action][1]}
        </button>
      </div>
    </Modal>}
  </div>
}

export default function Plugins() {
  const [initial, setInitial] = useState<PluginList>()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    request('').then(data => { if (active) setInitial(data) })
      .catch(() => { if (active) setError('无法读取插件设置，请检查本机服务和配置。') })
    return () => { active = false }
  }, [])
  return <>
    <Head title="插件" copy="按需连接家庭服务，分别管理每个助手的访问权限。" />
    {error ? <p className="warnline" role="alert">{error}</p> : initial ? <HomeAssistant initial={initial} /> : <p>正在读取插件设置…</p>}
  </>
}
