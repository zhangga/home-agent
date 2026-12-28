import { useEffect, useState } from 'react'
import { Headphones, Laptop, Mic, RotateCcw, Speaker } from 'lucide-react'

type Route = 'array' | 'mac'
type Device = { id: string; name: string; rate: number; isDefault: boolean }
type AudioState = {
  input: Route
  inputDevice: string
  activeInputName: string
  output: Route
  outputDevice: string
  arrayInputOnline: boolean
  arrayOutputReady: boolean
  macInputs: Device[]
  macOutputs: Device[]
  ephemeral: boolean
}
type Update = Partial<Pick<AudioState, 'input' | 'inputDevice' | 'output' | 'outputDevice'>>
class AudioRouteError extends Error {}

async function request(update?: Update): Promise<AudioState> {
  const response = await fetch('/api/audio', {
    method: update ? 'PUT' : 'GET',
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(10000),
    headers: update ? { 'Content-Type': 'application/json' } : undefined,
    body: update ? JSON.stringify(update) : undefined,
  })
  const data = await response.json()
  if (!response.ok) {
    throw new AudioRouteError(typeof data?.error === 'string' ? data.error : '音频通道切换未完成，请重试。')
  }
  if (!data || !['array', 'mac'].includes(data.input) || !['array', 'mac'].includes(data.output)
    || !Array.isArray(data.macInputs) || !Array.isArray(data.macOutputs)) {
    throw new AudioRouteError('无法确认当前音频通道，请刷新页面核对。')
  }
  return data
}

export function AudioRoutePanel() {
  const [state, setState] = useState<AudioState>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function apply(update?: Update) {
    setBusy(true)
    setError('')
    try {
      setState(await request(update))
    } catch (err) {
      setError(err instanceof AudioRouteError ? err.message : '无法读取或切换音频通道，请重试。')
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    void apply()
  }, [])

  if (!state) {
    return (
      <section className="card panel audio-route" aria-label="测试音频通道">
        <div className="tts-title">
          <h2><Laptop size={20} />测试音频通道</h2>
          <span className="badge quiet">仅本次运行有效</span>
        </div>
        {error ? (
          <p className="mt-3">
            {error}{' '}
            <button type="button" className="link" onClick={() => apply()}>重读音频通道</button>
          </p>
        ) : <p className="mt-3">正在读取音频通道…</p>}
      </section>
    )
  }

  const usingMac = state.input === 'mac' || state.output === 'mac'
  return (
    <section className="card panel audio-route" aria-label="测试音频通道">
      <div className="tts-title">
        <h2><Laptop size={20} />测试音频通道</h2>
        <span className={'badge ' + (usingMac ? '' : 'quiet')}>
          {usingMac && <i />}
          {usingMac ? 'Mac 测试中 · 仅本次运行有效' : '仅本次运行有效'}
        </span>
        {usingMac && (
          <button
            type="button"
            className="btn secondary small audio-reset"
            disabled={busy}
            onClick={() => apply({ input: 'array', output: 'array' })}
          >
            <RotateCcw size={14} />恢复客厅设备
          </button>
        )}
      </div>
      <div className="audio-grid">
        <div className="audio-lane">
          <div className="audio-lane-head">
            <Mic size={16} />
            <strong>收音麦克风</strong>
            <span className="audio-sub">
              {state.input === 'mac' ? state.activeInputName : state.arrayInputOnline ? 'XVF3800 在线' : 'XVF3800 离线'}
            </span>
          </div>
          <div className="audio-switch" role="group" aria-label="收音来源">
            <button
              type="button"
              disabled={busy}
              aria-pressed={state.input === 'array'}
              onClick={() => state.input !== 'array' && apply({ input: 'array' })}
            >
              客厅麦克风
            </button>
            <button
              type="button"
              disabled={busy || !state.macInputs.length}
              aria-pressed={state.input === 'mac'}
              onClick={() => state.input !== 'mac' && apply({ input: 'mac', inputDevice: state.inputDevice })}
            >
              Mac 本机
            </button>
          </div>
          {state.input === 'mac' && state.macInputs.length > 0 && (
            <label className="audio-select">
              <span>Mac 输入设备</span>
              <select
                aria-label="Mac 麦克风"
                disabled={busy}
                value={state.inputDevice}
                onChange={e => apply({ input: 'mac', inputDevice: e.target.value })}
              >
                {state.macInputs.map(dev => (
                  <option key={dev.id || '__default__'} value={dev.id}>{dev.name}</option>
                ))}
              </select>
            </label>
          )}
          <small>
            {state.input === 'mac'
              ? '切回客厅麦克风或重启服务后自动释放 Mac 麦克风。若无声请检查系统设置中的麦克风权限。'
              : '默认接收客厅 XVF3800 无线音频；重启服务后始终恢复客厅设备。'}
          </small>
        </div>

        <div className="audio-lane">
          <div className="audio-lane-head">
            <Speaker size={16} />
            <strong>播报输出</strong>
            <span className="audio-sub">
              {state.output === 'mac' ? 'Mac 本机输出' : state.arrayOutputReady ? '客厅音箱就绪' : '等待阵列连接'}
            </span>
          </div>
          <div className="audio-switch" role="group" aria-label="播报输出">
            <button
              type="button"
              disabled={busy}
              aria-pressed={state.output === 'array'}
              onClick={() => state.output !== 'array' && apply({ output: 'array' })}
            >
              客厅音箱
            </button>
            <button
              type="button"
              disabled={busy || !state.macOutputs.length}
              aria-pressed={state.output === 'mac'}
              onClick={() => state.output !== 'mac' && apply({ output: 'mac', outputDevice: state.outputDevice })}
            >
              Mac 本机
            </button>
          </div>
          {state.output === 'mac' && state.macOutputs.length > 0 && (
            <label className="audio-select">
              <span>Mac 输出设备</span>
              <select
                aria-label="Mac 输出设备"
                disabled={busy}
                value={state.outputDevice}
                onChange={e => apply({ output: 'mac', outputDevice: e.target.value })}
              >
                {state.macOutputs.map(dev => (
                  <option key={dev.id || '__default__'} value={dev.id}>{dev.name}</option>
                ))}
              </select>
            </label>
          )}
          <small className={state.output === 'mac' ? 'audio-headphone-tip' : ''}>
            {state.output === 'mac'
              ? <><Headphones size={14} />Mac 外放无硬件回声消除，建议戴耳机。</>
              : '默认经 Wi-Fi 送回 XVF3800 外接音箱；切到 Mac 输出仅本次运行有效。'}
          </small>
        </div>
      </div>
      {error && <p className="warnline" role="alert">{error}</p>}
    </section>
  )
}
