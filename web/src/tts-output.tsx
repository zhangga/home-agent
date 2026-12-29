import { useEffect, useRef, useState } from 'react'
import { Bell, Moon, Play, Volume1, Volume2 } from 'lucide-react'

type Night = {
  night_whisper_start: string
  night_whisper_end: string
  night_whisper_scale: number
}
type Controls = Night & {
  output_volume: number
  night_whisper_enabled: boolean
  notice_chime_enabled: boolean
}
type Output = Controls & { night_whisper_active: boolean; effective_volume: number }
const percent = (v: number) => Math.round(v * 100)

async function request(update?: Partial<Controls>): Promise<Output> {
  const response = await fetch('/api/tts/output', {
    method: update ? 'PUT' : 'GET', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: update ? { 'Content-Type': 'application/json' } : undefined,
    body: update ? JSON.stringify(update) : undefined,
  })
  const data = await response.json()
  if (!response.ok || typeof data?.output_volume !== 'number') {
    throw new Error(data?.error || '未收到音量设置。')
  }
  return data
}

export function TtsOutput() {
  const [saved, setSaved] = useState<Output>()
  const [night, setNight] = useState<Partial<Night>>({})
  const [level, setLevel] = useState<number>()
  const [error, setError] = useState('')
  const [syncError, setSyncError] = useState('')
  const [saving, setSaving] = useState(false)
  const version = useRef(0)
  const writing = useRef(false)
  const pendingVolume = useRef<number | undefined>(undefined)
  const dragging = useRef(false)
  const sample = useRef<HTMLAudioElement>(null)

  useEffect(() => {
    // Pick up spoken adjustments without letting an older read undo a slider change.
    let reading = false
    async function refresh() {
      if (reading || writing.current || document.hidden) return
      reading = true
      const id = ++version.current
      try {
        const data = await request()
        if (id === version.current) {
          setSaved(data)
          setSyncError('')
        }
      } catch {
        if (id === version.current) setSyncError('暂时无法同步音量设置。')
      } finally {
        reading = false
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, 2500)
    return () => { version.current++; window.clearInterval(timer) }
  }, [])

  async function save(update: Partial<Controls>) {
    // Coalesce rapid keyboard and pointer changes while a write is in flight.
    if (writing.current) {
      if (update.output_volume !== undefined) pendingVolume.current = update.output_volume
      return
    }
    writing.current = true
    version.current++
    setSaving(true)
    setError('')
    try {
      const data = await request(update)
      setSaved(data)
      setSyncError('')
      if ('night_whisper_start' in update) setNight({})
    } catch (err) {
      setError(err instanceof Error && /[\u4e00-\u9fff]/.test(err.message) ? err.message : '音量设置未确认，请稍后重试。')
    } finally {
      writing.current = false
      const next = pendingVolume.current
      pendingVolume.current = undefined
      if (next !== undefined) {
        void save({ output_volume: next })
      } else {
        if (!dragging.current) setLevel(undefined)
        setSaving(false)
      }
    }
  }

  if (!saved) return <p className="tts-note" role={syncError ? 'alert' : 'status'}>{syncError || '正在读取音量设置…'}</p>
  const volume = level ?? percent(saved.output_volume)
  const active = saved.night_whisper_active
  const scale = night.night_whisper_scale ?? saved.night_whisper_scale
  const start = night.night_whisper_start ?? saved.night_whisper_start
  const end = night.night_whisper_end ?? saved.night_whisper_end
  const preview = () => {
    if (!sample.current) return
    sample.current.currentTime = 0
    sample.current.volume = saved.effective_volume
    void sample.current.play().catch(() => setError('提示音试听失败，请检查浏览器音频权限。'))
  }

  return (
    <div className="tts-output" role="group" aria-label="播报音量与提示音">
      <div className="tts-output-grid">
        <div className="tts-speed">
          <div>
            <label htmlFor="tts-volume">播报音量 <strong>{volume}%</strong></label>
            <button type="button" className="link" disabled={saving || volume === 85}
              onClick={() => save({ output_volume: .85 })}>恢复默认音量</button>
          </div>
          <div>
            <Volume1 size={17} />
            <input type="range" id="tts-volume" aria-label="播报音量" aria-valuetext={volume + '%'}
              min="20" max="100" step="1" value={volume}
              onPointerDown={event => {
                dragging.current = true
                event.currentTarget.setPointerCapture(event.pointerId)
              }}
              onPointerCancel={() => { dragging.current = false; setLevel(undefined) }}
              onPointerUp={event => {
                dragging.current = false
                void save({ output_volume: event.currentTarget.valueAsNumber / 100 })
              }}
              onChange={event => {
                setLevel(event.target.valueAsNumber)
                if (!dragging.current) void save({ output_volume: event.target.valueAsNumber / 100 })
              }} />
            <Volume2 size={17} />
          </div>
          <small aria-live="polite">{active
            ? '夜间轻声中，实际音量约 ' + Math.round(volume * saved.night_whisper_scale) + '%'
            : '调节后自动保存，仅影响麦克的播报。'}</small>
        </div>
        <div>
          <div className="tts-output-title">
            <Moon size={17} />夜间轻声
            <button role="switch" className="qa-switch" aria-label="夜间轻声" type="button"
              aria-checked={saved.night_whisper_enabled} disabled={saving}
              onClick={() => save({ night_whisper_enabled: !saved.night_whisper_enabled })}><span /></button>
          </div>
          <small>{saved.night_whisper_start} – {saved.night_whisper_end} · 平时的 {percent(saved.night_whisper_scale)}%</small>
          <details>
            <summary>调整时段和比例</summary>
            <form onSubmit={event => {
              event.preventDefault()
              void save({ night_whisper_start: start, night_whisper_end: end, night_whisper_scale: scale })
            }}>
              <label>开始<input type="time" required aria-label="轻声开始时间" value={start}
                onChange={e => setNight({ ...night, night_whisper_start: e.target.value })} /></label>
              <label>结束<input type="time" required aria-label="轻声结束时间" value={end}
                onChange={e => setNight({ ...night, night_whisper_end: e.target.value })} /></label>
              <label className="tts-ratio">轻声比例 {percent(scale)}%
                <input type="range" min="20" max="100" aria-label="轻声比例" value={percent(scale)}
                  onChange={e => setNight({ ...night, night_whisper_scale: e.target.valueAsNumber / 100 })} />
              </label>
              <button type="submit" className="btn small secondary" disabled={saving || !Object.keys(night).length}>
                保存轻声设置
              </button>
            </form>
          </details>
        </div>
        <div>
          <div className="tts-output-title">
            <Bell size={17} />播报提示音
            <button role="switch" className="qa-switch" aria-label="播报提示音" type="button"
              aria-checked={saved.notice_chime_enabled} disabled={saving}
              onClick={() => save({ notice_chime_enabled: !saved.notice_chime_enabled })}><span /></button>
          </div>
          <small>晨报、提醒和传话前响一声。</small>
          <audio ref={sample} src="/api/tts/chime" preload="none" />
          <button type="button" className="link" onClick={preview}><Play size={13} />本机试听提示音</button>
        </div>
      </div>
      {(error || syncError) && <p className="warnline" role="alert">{error || syncError}</p>}
    </div>
  )
}
