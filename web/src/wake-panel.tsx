import { useEffect, useRef, useState } from 'react'
import { AudioLines, ChevronDown, Pencil, Plus, Timer, Trash2 } from 'lucide-react'
import { Modal } from './layout'
import type { AgentRuntime } from './household-api'

const states = {
  off: '已关闭', starting: '准备中', paused: '已暂停', offline: '阵列离线', unavailable: '暂不可用',
  ready: '等待唤醒', waiting: '等待提问', thinking: '正在查询', speaking: '正在播报',
}
type Turn = {
  time: string
  speaker?: string
  text?: string
  status: string
  ms: number | null
  qaMs: number | null
}
export type AgentSession = {
  auto_reset?: {
    enabled: boolean
    reset_hour: number
    idle_reset_minutes: number
    max_turns: number
    max_tokens: number
  }
  turns_since_reset?: number
  last_input_tokens?: number | null
  current_epoch?: number | null
  last_reset_at?: string | null
  last_reset_reason?: string | null
  reset_count?: number
}
export type WakeAgent = AgentRuntime & {
  instance: 'homeagent'
  ready: boolean
  session?: AgentSession
}
type Wake = {
  enabled: boolean; names: string[]; state: keyof typeof states; detail: string; history: Turn[]
  followupSeconds?: number
  input?: 'array' | 'mac'
  output?: 'array' | 'mac'
  agent?: WakeAgent
  activeTimers?: number
}
type Update = { enabled: boolean } | { names: string[] }
class WakeError extends Error {}

const duration = (ms: number | null) => ms === null ? '—' : (ms / 1000).toFixed(ms > 4000 && ms < 4005 ? 3 : 2) + ' 秒'
const validMs = (ms: unknown) => ms === null || (typeof ms === 'number' && Number.isFinite(ms) && ms >= 0)
const turnStatus = (status: string, speaker?: string) =>
  speaker && status === `已回答（${speaker}）` ? '已回答' : status

const sameNames = (a: string[], b: string[]) => a.length === b.length && a.every((name, i) => name === b[i])

async function request(signal: AbortSignal, update?: Update): Promise<Wake> {
  const response = await fetch('/api/wake', {
    method: update ? 'PUT' : 'GET',
    headers: update ? { 'Content-Type': 'application/json' } : undefined,
    body: JSON.stringify(update),
    cache: 'no-store',
    redirect: 'error',
    signal,
  })
  const data = await response.json()
  if (!response.ok && typeof data?.error === 'string') throw new WakeError(data.error)
  const wake: Wake = data
  if (
    !response.ok || typeof wake?.enabled !== 'boolean' || !Array.isArray(wake.names) ||
    (!wake.names.length && wake.state !== 'unavailable') ||
    !wake.names.every(name => typeof name === 'string' && name.trim()) ||
    !Object.hasOwn(states, wake.state) || typeof wake.detail !== 'string' || !Array.isArray(wake.history) ||
    !wake.history.every((item) => typeof item?.time === 'string' && typeof item.status === 'string' &&
      (item.speaker == null || typeof item.speaker === 'string') &&
      (item.text == null || typeof item.text === 'string') &&
      validMs(item.ms) && validMs(item.qaMs))
  ) throw new WakeError('无法确认常驻唤醒状态，正在重新读取。')
  if (update && ('names' in update ? !sameNames(wake.names, update.names) : wake.enabled !== update.enabled)) {
    throw new WakeError('返回的唤醒设置与修改不一致，请重新核对。')
  }
  return wake
}

function NameEditor({ saved, busy, offline, error, clearError, close, save }: {
  saved: string[]
  busy: boolean
  offline: boolean
  error: string
  clearError: () => void
  close: () => void
  save: (names: string[]) => void
}) {
  const [draft, setDraft] = useState(() => saved.length ? saved : [''])
  const fields = useRef<HTMLFieldSetElement>(null)
  const names = draft.map(name => name.trim())
  const keys = names.map(name => name.replace(/\s/g, '').toLowerCase().replace(/^(.+)同学$/u, '$1'))
  const duplicate = names.every(Boolean) && new Set(keys).size !== names.length
  const invalid = names.some(name => !/[\p{L}\p{N}]/u.test(name) || [...name].length > 24)
  const warning = duplicate ? '名字重复了。带不带“同学”都算同一个名字，只需保留一条。'
    : invalid && names.every(Boolean) ? '每个名字需包含文字或数字，长度不超过 24 个字符。' : ''
  const disabled = busy || offline || invalid || duplicate || sameNames(names, saved)

  function changeDraft(next: string[]) {
    clearError()
    setDraft(next)
  }

  function add() {
    changeDraft([...draft, ''])
    requestAnimationFrame(() => fields.current?.querySelectorAll('input')[draft.length]?.focus())
  }

  return (
    <Modal title="编辑唤醒名字" close={close}>
      <p>名字只需填一次。比如填“小鱼”，叫“小鱼”或“小鱼同学”都能唤醒。中文按拼音匹配，忽略声调，英文不区分大小写。</p>
      <form className="qa-name-editor" onSubmit={event => {
        event.preventDefault()
        if (!disabled) save(names)
      }}>
        <fieldset disabled={busy} ref={fields}>
          <legend>唤醒名字 <span className="count">{names.length}/8</span></legend>
          {draft.map((name, i) => (
            <div className="qa-name-field" key={i}>
              <input aria-label={`唤醒名字 ${i + 1}`} value={name} autoComplete="off"
                placeholder="输入名字，如小白"
                onChange={event => changeDraft(draft.map((item, j) => i === j ? event.target.value : item))} />
              {draft.length > 1 && <button type="button" className="icon" aria-label={`移除名字 ${i + 1}`}
                onClick={() => changeDraft(draft.filter((_, j) => i !== j))}><Trash2 size={17} /></button>}
            </div>
          ))}
          {draft.length < 8 && <button type="button" className="link mt-2" disabled={names.includes('')} onClick={add}>
            <Plus size={16} />添加名字
          </button>}
        </fieldset>
        <small>每个名字最多 24 个字符。保存即生效，当前问答会结束。</small>
        {(warning || offline || error) && <p className="warnline" role="alert">
          {warning || (offline ? '连接中断，重新连接后可继续保存。' : error)}
        </p>}
        <div className="modal-actions">
          <button type="button" className="btn secondary" disabled={busy} onClick={close}>取消</button>
          <button type="submit" className="btn primary" disabled={disabled}>{busy ? '保存中…' : '保存名字'}</button>
        </div>
      </form>
    </Modal>
  )
}

function History({ history }: { history: Turn[] }) {
  return (
    <section aria-label="最近问答" className="qa-history">
      <h2><Timer size={20} />最近问答<span>目标 4 秒内</span></h2>
      {history.length ? (
        <div className="qa-rounds">
          <table>
            <thead>
              <tr><th>时间</th><th>对话与结果</th><th>开始回传</th><th>其中问答</th></tr>
            </thead>
            <tbody>{history.slice(0, 12).map(({ time, speaker, text, status, ms, qaMs }, i) => (
              <tr key={i}>
                <td className="qa-turn-time">{time}</td>
                <td>
                  {speaker || text ? (
                    <div className="qa-turn-cell">
                      <div className="qa-turn-main">
                        {speaker && <span className="qa-speaker">{speaker}</span>}
                        {text && <span className="qa-utterance">{text}</span>}
                      </div>
                      <div className="qa-turn-status">{turnStatus(status, speaker)}</div>
                    </div>
                  ) : status}
                </td>
                <td className={ms !== null && ms > 4000 ? 'slow' : ''}>{duration(ms)}</td>
                <td>{duration(qaMs)}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : <p className="qa-no-turns">还没有问答记录。唤醒后，这里会显示说话人、原话与耗时。</p>}
      <small>从最后一帧人声到发出首个回答包。提示音不算回答，未计网络和音箱延迟。</small>
    </section>
  )
}

export function WakePanel({
  saving = false,
  onAgentChange,
}: {
  saving?: boolean
  onAgentChange?: (agent?: WakeAgent) => void
}) {
  const [wake, setWake] = useState<Wake>()
  const [changing, setChanging] = useState(false)
  const [editing, setEditing] = useState(false)
  const [error, setError] = useState('')
  const [offline, setOffline] = useState(false)
  const poll = useRef<AbortController | null>(null)
  const agent = wake?.agent?.instance === 'homeagent' && typeof wake.agent.ready === 'boolean' ? wake.agent : undefined

  useEffect(() => {
    onAgentChange?.(offline ? undefined : agent)
  }, [agent, offline, onAgentChange])

  useEffect(() => {
    if (changing || saving) return
    let timer: number
    function stop() {
      window.clearTimeout(timer)
      poll.current?.abort()
    }
    async function read() {
      stop()
      if (document.hidden) return
      const controller = new AbortController()
      poll.current = controller
      try {
        const next = await request(AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]))
        if (!controller.signal.aborted) {
          setWake(next)
          setOffline(false)
        }
      } catch {
        if (!controller.signal.aborted) setOffline(true)
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(read, 1500)
      }
    }
    void read()
    document.addEventListener('visibilitychange', read)
    return () => {
      stop()
      document.removeEventListener('visibilitychange', read)
    }
  }, [changing, saving])

  async function change(update: Update) {
    if (!wake || changing || saving || offline) return
    poll.current?.abort()
    setChanging(true)
    setError('')
    try {
      setWake(await request(AbortSignal.timeout(10000), update))
      setEditing(false)
    } catch (err) {
      setError(err instanceof WakeError ? err.message : '未收到保存确认，请核对当前唤醒设置。')
    } finally {
      setChanging(false)
    }
  }

  const state = wake?.state
  const name = wake?.names[0]
  const runtimeLabel = offline || !agent || agent.runtimeSource === 'unknown'
    ? '运行时和模型未知'
    : [agent.runtimeSource === 'config' ? '配置值' : '标准实例', agent.runtime || '运行时未知', agent.model || '模型未知'].join(' · ')
  const quiet = !state || state === 'off' || state === 'paused'
  const warn = offline || state === 'offline' || state === 'unavailable'
  return (
    <div className="card panel qa-wake">
      <section aria-label="常驻唤醒">
        <div className="qa-wake-top">
          <h2><AudioLines size={21} />常驻唤醒</h2>
          <span className={'badge ' + (warn ? 'warn' : quiet ? 'quiet' : '')} aria-live="polite">
            <i />{offline ? '连接中断' : changing && !editing ? '切换中' : state ? states[state] : '读取中'}
          </span>
          {wake?.input === 'mac' && <span className="badge quiet">Mac 收音</span>}
          {wake?.output === 'mac' && <span className="badge quiet">Mac 播报</span>}
          <button role="switch" aria-label="常驻唤醒" aria-checked={!!wake?.enabled}
            disabled={!wake || offline || changing || saving} onClick={() => wake && change({ enabled: !wake.enabled })}><span /></button>
        </div>
        <p className="qa-wake-detail">{offline ? '暂时读不到当前状态，正在重新连接。' : wake?.detail}</p>
        {agent && <div className="mt-2 flex flex-wrap items-center gap-2 text-sm" aria-live="polite">
          <strong>麦克 · 标准 SuperAgent</strong>
          <span className="badge quiet qa-runtime">{runtimeLabel}</span>
          <span className={'badge ' + (offline ? 'quiet' : agent.ready ? '' : 'warn')}>
            <i />{offline ? '状态未知' : agent.ready ? '已就绪' : '未连接'}
          </span>
          {!!wake?.activeTimers && <a className="badge quiet" href="#home">计时器与闹钟共 {wake.activeTimers} 个</a>}
        </div>}
        {!editing && error && <p className="warnline" role="alert">{error}</p>}
        {wake && <div className="qa-names">
          <div className="flex items-center justify-between">
            <strong>唤醒名字</strong>
            <button className="link" disabled={offline || changing || saving}
              onClick={() => { setError(''); setEditing(true) }}><Pencil size={14} />编辑名字</button>
          </div>
          <div className="flex flex-wrap gap-2" aria-live="polite">
            {wake.names.map(item => <span key={item}>{item}</span>)}
          </div>
        </div>}
        {name && <div className="qa-example">“{name}，把鸡蛋加到买菜清单里”</div>}
        {name && <p>也可以先叫“{name}”，听到“我在”后，6 秒内开口提问。</p>}
        <p>
          支持自然语言自由问答、任意物品位置、周期提醒、共享清单与 5 秒可取消微信传话。
          {!!wake?.followupSeconds && <> 播完后 {wake.followupSeconds} 秒内全家人可直接接力追问，无需重复叫名字。</>}
        </p>
        <details>
          <summary>查看常用说法<ChevronDown size={15} /></summary>
          <ul>
            <li>调节播报声音可以说“{name || '麦克'}，小声一点”“音量调到百分之六十”或“恢复默认音量”。</li>
            <li>没听清时说“再说一遍”。三分钟内可以重听上一轮回答，超过追问时间先叫名字。</li>
            <li>报时或倒计时可以说“{name || '麦克'}，现在几点了”“倒计时 8 分钟”“5 分钟后叫我关火”“再加两分钟”。</li>
            <li>设闹钟可以说“{name || '麦克'}，明早六点半叫我”。响铃时直接说“停”或“再睡五分钟”。在<a className="underline" href="#home">总览</a>可查看和调整。</li>
            <li>任意物品位置：{name || '麦克'}，记一下孩子医保卡在主卧床头柜 / 医保卡在哪儿？</li>
            <li>共享清单：{name || '麦克'}，买菜清单加一盒牛奶 / 买菜清单有什么，顺便发我微信</li>
            <li>5 秒可取消传话：{name || '麦克'}，告诉妈妈今晚不用做饭了（5 秒内喊“取消”立即撤回）</li>
          </ul>
        </details>
      </section>
      <History history={wake?.history ?? []} />
      {editing && wake && <NameEditor saved={wake.names} busy={changing || saving} offline={offline}
        error={error} clearError={() => setError('')} save={names => change({ names })}
        close={() => { if (!changing) { setEditing(false); setError('') } }} />}
    </div>
  )
}
