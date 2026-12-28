import { useCallback, useEffect, useRef, useState } from 'react'

import { usePhone } from './phone-api'

export type Member = { id: string; name: string }
export type IndividualMember = Member & { ready: boolean }
export type SpeakerStats = { correct: number; wrong: number; unknown: number }
export type CaptureStats = {
  separator?: 'ready' | 'missing' | 'error' | 'disabled'
  separated?: number
  processed?: number
  wakes?: number
  identified?: number
  unidentified?: number
  rejected: number
  reasons: Record<string, number>
  recent: { at: string; reason: string; score: number | null; margin: number | null }[]
}
export type WakeTurnRecord = {
  time: string
  speaker?: string
  text?: string
  status: string
  ms: number | null
  qaMs: number | null
}
export type Model = Member & { backend: 'mlx' | 'funasr'; available: boolean }
export type Voice = {
  individual: boolean
  thresholds: { score: number; margin: number | null } | null
  member: string | null
  phase: 'consent' | 'recording' | 'calibration_ready' | 'calibrating' | 'review' | 'test_ready' | 'testing' | 'result'
  seconds: number
  count: number
  calibration: number
  prompt: string
  notice: string
  members: Member[]
  trial: boolean
  saved: boolean
  canSave: boolean
  redo: string | null
  hits: Record<string, number>
  expected: string | null
  stats: Record<string, SpeakerStats>
  result: {
    speaker: string | null
    name: string | null
    score: number
    margin: number | null
    reason: string
  } | null
}
export type AutoCaptureSummary = {
  enabled: boolean
  buffered: number
  flushing: boolean
  pendingCount: number
  todayAppliedCount: number
  activeAppliedCount: number
  lastError: string
}
export type State = {
  phone?: 'off' | 'pairing' | 'paired'
  uptime: number
  mode: 'normal' | 'voice' | 'transcribe'
  mine: boolean
  paused: boolean
  ov: boolean | null
  memoryWarning?: string
  memoryVersion?: string
  autoCapture?: boolean
  autoCaptureSummary?: AutoCaptureSummary
  capture?: CaptureStats
  recentWakes?: WakeTurnRecord[]
  latency: number | null
  processing: boolean
  remaining: number
  notice: string
  mic: {
    online: boolean
    levels: number[]
    channels: number
    rate: number
    loss: number
    source?: 'array' | 'mac'
    device?: string
    output?: 'array' | 'mac'
  }
  model: string
  models: Model[]
  switching: string | null
  modelError: string | null
  speakerModel: 'eres2netv2'
  speakerSwitching: string | null
  speakerError: string | null
  speakerNeedsRetry?: boolean
  individualMembers: IndividualMember[]
  testReady: boolean
  roster: {
    required: boolean
    members: Member[]
    calibrated: boolean
    pending?: string[]
    testMembers: Record<string, string>
    error: string | null
  }
  voice: Voice | null
  entries: { text: string; latency: number; time: string }[]
}
export type Command = (action: string, payload?: Record<string, unknown>) => Promise<boolean>
export const onPhone = location.protocol === 'https:'
const useConnection = onPhone ? usePhone : useLocal

export function useLive() {
  const connection = useConnection()
  const send: Command = (action, payload) =>
    connection.send(action, action.startsWith('voice.')
      ? { ...payload, speakerModel: connection.state?.speakerModel }
      : payload)
  return { ...connection, send }
}

function useLocal() {
  const [state, setState] = useState<State | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const ws = useRef<WebSocket | null>(null)
  const sequence = useRef(0)
  const waiting = useRef(new Map<string, (success: boolean) => void>())
  useEffect(() => {
    let closed = false
    let retry = 0
    let timer = 0
    function connect() {
      const socket = new WebSocket('ws://' + location.host + '/api/live')
      ws.current = socket
      socket.onmessage = ({ data }) => {
        const message = JSON.parse(data)
        if (message.type === 'state') {
          setState(message)
          clearTimeout(timer)
          timer = window.setTimeout(() => socket.close(), 9000)
        } else if (message.type === 'ack') {
          if (!message.ok) setError(message.error || '操作未完成，请重试')
          waiting.current.get(message.id)?.(message.ok)
          waiting.current.delete(message.id)
          setPending(waiting.current.size > 0)
        }
      }
      socket.onclose = () => {
        clearTimeout(timer)
        waiting.current.forEach((resolve) => resolve(false))
        waiting.current.clear()
        setPending(false)
        setState(null)
        if (!closed) retry = window.setTimeout(connect, 1600)
      }
    }
    connect()
    return () => {
      closed = true
      clearTimeout(timer)
      clearTimeout(retry)
      ws.current?.close()
    }
  }, [])
  const send: Command = useCallback((action, payload = {}) => {
    if (ws.current?.readyState !== WebSocket.OPEN) {
      setError('服务连接已断开，请稍后重试')
      return Promise.resolve(false)
    }
    const id = String(++sequence.current)
    setError('')
    setPending(true)
    return new Promise<boolean>((resolve) => {
      waiting.current.set(id, resolve)
      ws.current!.send(JSON.stringify({ id, action, payload }))
    })
  }, [])
  useEffect(() => {
    if (!error) return
    const timer = window.setTimeout(() => setError(''), 5000)
    return () => clearTimeout(timer)
  }, [error])
  return { state, error, send, pending, tab: undefined, pair: null, logout: null, clearError: () => setError('') }
}
