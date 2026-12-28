import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowRight, Bot, RefreshCw, RotateCcw } from 'lucide-react'
import { Head } from './layout'
import { WakePanel, type AgentSession, type WakeAgent } from './wake-panel'
import { AudioRoutePanel } from './audio-route-panel'
import { TtsPanel } from './tts-panel'
import { MIKE_SETUP_PREVIEW } from './config-guide'
import { householdApi, type OvsaInstance } from './household-api'
import './qa-model.css'

const RESET_REASON_LABEL: Record<string, string> = {
  daily: '凌晨自动',
  idle_turns: '闲置高轮次',
  idle_tokens: '闲置高 Token',
  hard_turns: '高轮次保护',
  hard_tokens: '高 Token 保护',
  manual: '手动',
}

function formatResetSummary(session: AgentSession | null): string {
  const policy = session?.auto_reset
  const enabled = policy?.enabled !== false
  const hour = String(policy?.reset_hour ?? 4).padStart(2, '0')
  const idleMin = Math.round(policy?.idle_reset_minutes ?? 30)
  const maxTurns = policy?.max_turns ?? 20
  const maxTokensK = Math.round((policy?.max_tokens ?? 80000) / 1000)

  const parts: string[] = []
  if (typeof session?.turns_since_reset === 'number') {
    parts.push(`本轮会话 ${session.turns_since_reset} 轮`)
  }
  if (typeof session?.last_input_tokens === 'number' && session.last_input_tokens > 0) {
    parts.push(`约 ${(session.last_input_tokens / 1000).toFixed(1)}k tokens`)
  }
  if (session?.last_reset_at) {
    const timePart = session.last_reset_at.slice(11, 16) || session.last_reset_at
    const reason = session.last_reset_reason ? RESET_REASON_LABEL[session.last_reset_reason] || session.last_reset_reason : ''
    parts.push(`上次重置 ${timePart}${reason ? `（${reason}）` : ''}`)
  }
  const rule = enabled
    ? `每日 ${hour}:00 或闲置 ${idleMin} 分钟满 ${maxTurns} 轮 / ${maxTokensK}k tokens 自动静默重置`
    : '已关闭自动重置（便于对比持续会话效果，仍可随时手动重置）'
  return parts.length ? `${parts.join(' · ')}；${rule}` : rule
}

export function QaModel() {
  const [instances, setInstances] = useState<OvsaInstance[] | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [session, setSession] = useState<AgentSession | null>(null)
  const [agent, setAgent] = useState<WakeAgent>()
  const agentReady = !!agent?.ready
  const configOnly = agent?.runtimeSource === 'config'
  const [resetting, setResetting] = useState(false)
  const [togglingAutoReset, setTogglingAutoReset] = useState(false)
  const togglingRef = useRef(false)
  const [resetNotice, setResetNotice] = useState('')
  const [resetError, setResetError] = useState('')

  async function loadInstances() {
    setLoading(true)
    setError('')
    try {
      const snap = await householdApi.snapshot()
      setInstances(snap.instances)
    } catch (err) {
      setError(err instanceof Error ? err.message : '暂时无法读取标准实例信息。')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { void loadInstances() }, [])

  const handleAgentChange = useCallback((next?: WakeAgent) => {
    setAgent(next)
    if (next && !togglingRef.current) {
      setSession(next.session ?? null)
    }
  }, [])

  const autoResetEnabled = session?.auto_reset?.enabled !== false

  async function toggleAutoReset() {
    if (togglingAutoReset || !agentReady) return
    const nextEnabled = !autoResetEnabled
    togglingRef.current = true
    setTogglingAutoReset(true)
    setResetNotice('')
    setResetError('')
    try {
      const res = await fetch('/api/wake/auto-reset', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: nextEnabled }),
        cache: 'no-store',
        redirect: 'error',
        signal: AbortSignal.timeout(10000),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.error === 'string' ? data.error : '保存自动重置开关失败，请稍后重试。')
      }
      if (data?.session && typeof data.session === 'object') {
        setSession(data.session as AgentSession)
      }
      setResetNotice(nextEnabled
        ? '已开启客厅会话自动重置（防 Token 膨胀）。'
        : '已关闭客厅会话自动重置，便于对比持续会话效果。')
    } catch (err) {
      setResetError(err instanceof Error ? err.message : '保存自动重置开关失败，请稍后重试。')
    } finally {
      togglingRef.current = false
      setTogglingAutoReset(false)
    }
  }

  async function resetSession() {
    if (resetting) return
    setResetting(true)
    setResetNotice('')
    setResetError('')
    try {
      const res = await fetch('/api/wake/reset-session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
        cache: 'no-store',
        redirect: 'error',
        signal: AbortSignal.timeout(15000),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.error === 'string' ? data.error : '重置会话失败，请稍后重试。')
      }
      if (data?.session && typeof data.session === 'object') {
        setSession(data.session as AgentSession)
      }
      setResetNotice('已静默开启新会话，家庭事实与长期记忆不受影响。')
    } catch (err) {
      setResetError(err instanceof Error ? err.message : '重置会话失败，请稍后重试。')
    } finally {
      setResetting(false)
    }
  }

  const mike = instances?.find((inst) => inst.id === 'homeagent')

  return (
    <>
      <Head
        title="语音与播报"
        copy="设置麦克的唤醒名字、客厅/Mac 测试音频通道和本地播报语音；麦克的大模型与工具由标准 SuperAgent 实例统一管理。"
      />
      <WakePanel onAgentChange={handleAgentChange} />
      <AudioRoutePanel />
      <TtsPanel />
      <section className="card panel mt-5" aria-label="标准 SuperAgent 实例">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Bot size={20} />
            <h2>标准麦克实例（ovsa）</h2>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              className="btn secondary small"
              disabled={resetting || !agentReady}
              onClick={() => void resetSession()}
            >
              <RotateCcw size={14} />{resetting ? '重置中…' : '重置会话'}
            </button>
            <button className="btn secondary small" disabled={loading} onClick={() => void loadInstances()}>
              <RefreshCw size={14} />刷新
            </button>
            <a className="btn secondary small" href="#guide">
              配置说明
            </a>
            <a className="btn secondary small" href="#members">
              管理成员与实例 <ArrowRight size={14} />
            </a>
          </div>
        </div>
        {error ? (
          <p className="warnline mt-3" role="alert">{error}</p>
        ) : mike ? (
          <div className="mt-3">
            <div className="stat"><span>实例名称</span><strong>{mike.displayName}（{mike.id}）</strong></div>
            <div className="stat"><span>{configOnly ? '配置运行时' : '运行时'}</span><strong className="qa-runtime">{agent?.runtime || '未知'}</strong></div>
            <div className="stat"><span>{configOnly ? '配置模型' : '当前模型'}</span><strong className="qa-runtime">{agent?.model || '未知'}</strong></div>
            <div className="stat"><span>语音频道</span><strong>{mike.channel || 'home-voice'}</strong></div>
            <div className="stat">
              <span>自动重置防膨胀</span>
              <div className="flex flex-wrap items-center justify-end gap-2.5">
                <span className={'badge ' + (autoResetEnabled ? '' : 'quiet')}>
                  <i />{togglingAutoReset ? '保存中' : autoResetEnabled ? '已开启' : '已关闭'}
                </span>
                <button
                  type="button"
                  role="switch"
                  className="qa-switch"
                  aria-label="自动重置客厅会话"
                  aria-checked={autoResetEnabled}
                  disabled={togglingAutoReset || !agentReady}
                  onClick={() => void toggleAutoReset()}
                >
                  <span />
                </button>
              </div>
            </div>
            <div className="stat"><span>会话状态</span><strong>{formatResetSummary(session)}</strong></div>
            {resetNotice && <p className="hint mt-3" role="status">{resetNotice}</p>}
            {resetError && <p className="warnline mt-3" role="alert">{resetError}</p>}
            <p className="hint mt-3">
              空闲时自动重置会话可减少上下文占用，家庭事实和长期记忆不受影响。
              重新运行 <code>setup-mike</code> 时，省略运行时和模型会优先沿用实时值，离线时沿用配置值。
              切换运行时需同时指定 <code>--runtime</code> 和 <code>--model</code>。只挂载家庭工具用 <code>mount</code>。
            </p>
          </div>
        ) : loading ? (
          <p className="mt-3" role="status">正在读取本机 ovsa 实例…</p>
        ) : (
          <p className="mt-3 wrap-anywhere">
            尚未检测到 <code>homeagent</code> 实例配置。新建时请选择 <code>--runtime codex</code> 或 <code>--runtime agy</code>，
            并将下方的「模型ID」替换为对应运行时的可用模型。在仓库根目录预览注册命令。
            <code className="my-2 block">{MIKE_SETUP_PREVIEW}</code>
            核对后去掉 <code>--dry-run</code> 再执行，随后运行 <code>ovsa start homeagent</code> 启动麦克。
          </p>
        )}
      </section>
    </>
  )
}
