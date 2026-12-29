import { useEffect, useRef, useState } from 'react'
import { Check, LoaderCircle, Play, Square, Volume2 } from 'lucide-react'
import { TtsOutput } from './tts-output'
import './tts-panel.css'

type Engine = 'kokoro' | 'system'
type Choice = { engine: Engine; voice: string; speed: number }
type Voice = { id: string; label: string; name: string; speed: number; language?: string }
type Settings = Choice & {
  voices: Voice[]
  systemVoices: Voice[]
  sample: string
  installed: boolean
  degraded: boolean
  kokoroRunning?: boolean
}
const equal = (a: Choice, b: Choice) => a.engine === b.engine && a.voice === b.voice && a.speed === b.speed
const preset = (engine: Engine, v: Voice): Choice => ({ engine, voice: v.id, speed: v.speed })
const speedLabel = (speed: number) => speed.toFixed(2) + '×'
const validSpeed = (speed: number) => Number.isFinite(speed) && speed >= 0.8 && speed <= 1.5
class SpeechError extends Error {}

function encodeChoice(choice: Choice) {
  return choice.engine === 'kokoro'
    ? { voice: choice.voice, speed: choice.speed }
    : { engine: 'system', voice: choice.voice, speed: choice.speed }
}

async function request(method: 'GET' | 'PUT' | 'POST', choice?: Choice, signal?: AbortSignal) {
  const response = await fetch(method === 'POST' ? '/api/tts/preview' : '/api/tts', {
    method, cache: 'no-store', redirect: 'error', signal: signal || AbortSignal.timeout(10000),
    headers: choice ? { 'Content-Type': 'application/json' } : undefined,
    body: choice && JSON.stringify(encodeChoice(choice)),
  })
  if (!response.ok) {
    const data = await response.json()
    throw new SpeechError(typeof data?.error === 'string' ? data.error : '请求未完成，请重试。')
  }
  return response
}

export function TtsPanel() {
  const [saved, setSaved] = useState<Settings>()
  const [draft, setDraft] = useState<Choice>()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [playback, setPlayback] = useState<'idle' | 'loading' | 'playing'>('idle')
  const active = useRef<AbortController | null>(null)

  async function settings(update?: Choice) {
    setError('')
    setSaving(true)
    try {
      const response = await request(update ? 'PUT' : 'GET', update)
      const raw = await response.json()
      const engine: Engine = raw?.engine === 'system' ? 'system' : 'kokoro'
      const systemVoices: Voice[] = Array.isArray(raw?.systemVoices) ? raw.systemVoices : []
      const data: Settings = { ...raw, engine, systemVoices }
      const validVoice = (v: Voice) => !!(v?.id && v.label && v.name && validSpeed(v.speed))
      const activeList = engine === 'system' ? systemVoices : data.voices
      if (!Array.isArray(data?.voices) || !data.voices.every(validVoice)
        || !systemVoices.every(validVoice)
        || !activeList.some(v => v.id === data.voice) || !validSpeed(data.speed)
        || typeof data.sample !== 'string' || typeof data.installed !== 'boolean'
        || typeof data.degraded !== 'boolean'
        || (update && !equal(data, update))) {
        throw new SpeechError('无法确认播报设置，请刷新页面核对。')
      }
      setSaved(data)
      setDraft({ engine: data.engine, voice: data.voice, speed: data.speed })
      setConfirmed(!!update)
    } catch (err) {
      setError(err instanceof SpeechError ? err.message : '未收到播报设置，请重试。')
    } finally {
      setSaving(false)
    }
  }

  useEffect(() => {
    void settings()
    return () => active.current?.abort()
  }, [])

  function stop() {
    active.current?.abort()
    active.current = null
    setPlayback('idle')
  }

  function select(choice: Choice) {
    stop()
    setError('')
    setConfirmed(false)
    setDraft(choice)
  }

  function switchEngine(engine: Engine) {
    if (!saved || !draft || draft.engine === engine) return
    if (saved.engine === engine) {
      select({ engine, voice: saved.voice, speed: saved.speed })
      return
    }
    const list = engine === 'system' ? saved.systemVoices : saved.voices
    if (!list.length) return
    select(preset(engine, list[0]))
  }

  async function preview(choice: Choice) {
    if (active.current) return stop()
    const controller = new AbortController()
    const { signal } = controller
    active.current = controller
    setPlayback('loading')
    setError('')
    const timer = window.setTimeout(() => {
      stop()
      setError('试听准备超时，请重试。')
    }, 15000)
    signal.addEventListener('abort', () => clearTimeout(timer))
    try {
      // Start in the click gesture. No speaker command, object URL or saved draft.
      const context = new AudioContext()
      signal.addEventListener('abort', () => void context.close())
      await context.resume()
      const response = await request('POST', choice, signal)
      const buffer = await context.decodeAudioData(await response.arrayBuffer())
      if (signal.aborted) return
      clearTimeout(timer)
      const source = context.createBufferSource()
      source.buffer = buffer
      source.connect(context.destination)
      source.onended = () => { if (!signal.aborted) stop() }
      source.start()
      if (choice.engine === 'kokoro') {
        setSaved(prev => prev && { ...prev, degraded: false })
      }
      setPlayback('playing')
    } catch (err) {
      if (signal.aborted) return
      stop()
      setError(err instanceof SpeechError ? err.message : '试听失败，请检查浏览器的音频权限或稍后重试。')
    }
  }

  if (!saved || !draft) return (
    <section className="card panel tts" aria-label="播报声音">
      <h2>播报声音</h2>
      {error ? <p>{error} <button className="link" onClick={() => settings()}>重读播报设置</button></p>
        : <p>正在读取播报设置…</p>}
      <TtsOutput />
    </section>
  )

  const savedList = saved.engine === 'system' ? saved.systemVoices : saved.voices
  const current = savedList.find(v => v.id === saved.voice) ?? savedList[0]
  const draftList = draft.engine === 'system' ? saved.systemVoices : saved.voices
  const dirty = !equal(saved, draft)
  const original = draftList.length ? preset(draft.engine, draftList[0]) : draft
  const kokoroUnavailable = draft.engine === 'kokoro' && !saved.installed
  const systemUnavailable = draft.engine === 'system' && !saved.systemVoices.length

  return (
    <section className="card panel tts" aria-label="播报声音">
      <div className="tts-title">
        <h2><Volume2 size={20} />播报声音</h2>
        <div className="tts-engines" role="group" aria-label="语音合成引擎">
          <button type="button" disabled={saving} aria-pressed={draft.engine === 'kokoro'}
            onClick={() => switchEngine('kokoro')}>Kokoro 本地合成</button>
          <button type="button" disabled={saving || !saved.systemVoices.length}
            aria-pressed={draft.engine === 'system'}
            onClick={() => switchEngine('system')}>Mac 系统语音</button>
        </div>
        <span className="tts-current" aria-live="polite">
          {confirmed && '已保存 · '}
          {saved.engine === 'system' ? (
            <>当前 Mac 系统语音 · {current?.name ?? '系统默认'} · {speedLabel(saved.speed)}
              {saved.kokoroRunning === false && ' · Kokoro 已关闭'}</>
          ) : !saved.installed || saved.degraded ? (
            '当前使用系统语音'
          ) : (
            <>当前 {current.label} · {speedLabel(saved.speed)}</>
          )}
        </span>
      </div>
      {kokoroUnavailable ? (
        <p className="mt-3">本机尚未安装 Kokoro 中文模型。安装后即可试听和调整，或切换为 Mac 系统语音。</p>
      ) : systemUnavailable ? (
        <p className="mt-3">本机未找到可用的中文系统语音，请在 macOS 系统设置中下载中文语音后重试。</p>
      ) : (
        <>
          {draft.engine === 'system' && (
            <p className="tts-note">
              切换并保存后将立即关闭 Kokoro 合成进程以释放本机内存；重启服务后继续使用 Mac 系统语音。
            </p>
          )}
          <fieldset className="tts-controls" disabled={saving}>
            <div className={'tts-voices' + (draft.engine === 'system' ? ' system' : '')} role="group" aria-label="播报音色">
              {draftList.map(v => (
                <button key={v.id} type="button" aria-pressed={draft.voice === v.id}
                  onClick={() => select(preset(draft.engine, v))}>
                  {draft.engine === 'kokoro' ? (
                    <><strong>{v.label}</strong> {v.name}</>
                  ) : (
                    <span className="tts-sys-voice">
                      <strong>{v.name}</strong>
                      <small>{v.label}</small>
                    </span>
                  )}
                  {draft.voice === v.id && <Check size={16} />}
                </button>
              ))}
            </div>
            <div className="tts-speed">
              <div>
                <label htmlFor="tts-speed">语速 <strong>{speedLabel(draft.speed)}</strong></label>
                <button type="button" className="link" disabled={equal(original, draft)}
                  onClick={() => select(original)}>恢复默认</button>
              </div>
              <div>
                <span>慢</span>
                <input type="range" id="tts-speed" min="0.80" max="1.50" step="0.01" value={draft.speed}
                  aria-label="播报语速" aria-valuetext={speedLabel(draft.speed)}
                  onChange={e => select({ ...draft, speed: e.target.valueAsNumber })} />
                <span>快</span>
              </div>
            </div>
          </fieldset>
          <div className="tts-footer">
            <button type="button" className="btn secondary tts-play" disabled={saving} onClick={() => preview(draft)}>
              {playback === 'idle' ? <><Play size={16} />试听</> : playback === 'loading' ?
                <><LoaderCircle className="animate-spin" size={16} />取消试听</> : <><Square size={15} />停止试听</>}
            </button>
            <div className="tts-sample">
              “{saved.sample}”
              <small>试听只在当前浏览器播放。保存后，从下一次播报开始使用。</small>
            </div>
            <button type="button" className="btn primary" disabled={!dirty || saving} onClick={() => settings(draft)}>
              {saving ? '保存中…' : '保存声音'}
            </button>
          </div>
          {saved.engine === 'kokoro' && saved.degraded && <p className="warnline">Kokoro 暂不可用，可以点击试听重试。</p>}
          {error && <p className="warnline" role="alert">{error}</p>}
        </>
      )}
      <TtsOutput />
    </section>
  )
}
