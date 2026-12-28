import { useEffect, useRef, useState } from 'react'
import type { Command, State } from './api'

// An invitation stays in the fragment until this page loads. Never send it in a
// request URL, store it, or leave it in the address bar after opening the page.
function takeInvitation() {
  if (!location.hash.startsWith('#pair=')) return ''
  const value = location.hash.slice(6)
  history.replaceState(null, '', location.pathname)
  return value
}

async function post(path: string, data: Record<string, unknown>) {
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), 4500)
  try {
    return await fetch('/api/phone/' + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
      signal: controller.signal,
      cache: 'no-store',
      redirect: 'error',
    })
  } finally {
    clearTimeout(timeout)
  }
}

type Action = { action: string; payload: Record<string, unknown> }

export function usePhone() {
  // Live state and private requests share the same short-lived tab identity.
  const [tab] = useState(() => Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, '0'),
  ).join(''))
  const [state, setState] = useState<State | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [needsCode, setNeedsCode] = useState(false)
  const transport = useRef<{
    send: Command
    pair: (code: string) => void
    logout: () => void
  } | null>(null)

  useEffect(() => {
    let timer = 0
    let stopped = false
    let serial = 0
    let connected = false
    let sending = false
    let locked = false

    function signedOut(message: string) {
      clearTimeout(timer)
      serial++
      connected = false
      setState(null)
      setNeedsCode(true)
      setError(message)
    }

    async function live(command?: Action): Promise<boolean> {
      clearTimeout(timer)
      const id = ++serial
      try {
        const response = await post('live', { tab, command })
        if (stopped || id !== serial) return false
        if (response.status === 401 || response.status === 403) {
          signedOut(connected ? '本次手机访问已结束，请在 Mac 上重新开启配对。' : '')
          return false
        }
        if (!response.ok) throw new Error()
        const { state, ack } = await response.json()
        if (stopped || id !== serial) return false
        connected = true
        setState(state)
        setNeedsCode(false)
        if (ack && !ack.ok) setError(ack.error || '操作未完成，请重试')
        timer = window.setTimeout(() => void live(), state.mine ? 200 : 360)
        return !!ack?.ok
      } catch {
        if (stopped || id !== serial) return false
        setState(null)
        if (command) setError('连接中断，请重新连接后核对操作结果。')
        timer = window.setTimeout(() => void live(), 1500)
        return false
      }
    }

    async function pair(code: string) {
      if (locked) return
      locked = true
      setError('')
      setPending(true)
      try {
        const response = await post('pair', { code })
        if (stopped) return
        if (!response.ok) {
          signedOut('配对码有误或已失效，请查看 Mac 上的配对窗口。')
          return
        }
        location.hash = 'family'
        setNeedsCode(false)
        await live()
      } catch {
        if (!stopped) signedOut('无法连接，请确认手机和 Mac 在同一 Wi-Fi，且已开启配对。')
      } finally {
        locked = false
        setPending(false)
      }
    }

    async function logout() {
      clearTimeout(timer)
      serial++
      setPending(true)
      try {
        const response = await post('logout', { tab })
        if (!response.ok && response.status !== 401) throw new Error()
        signedOut('已断开连接。如需再次访问，请在 Mac 上重新开启配对。')
      } catch {
        signedOut('未能确认断开，请在 Mac 上关闭手机访问。')
      } finally {
        setPending(false)
      }
    }

    transport.current = {
      pair,
      logout,
      send: async (action, payload = {}) => {
        if (sending || !connected || stopped) return false
        sending = true
        setPending(true)
        setError('')
        try {
          // A delayed refresh must never overwrite the result of a command.
          return await live({ action, payload })
        } finally {
          sending = false
          setPending(false)
        }
      },
    }
    const invitation = takeInvitation()
    if (invitation) void pair(invitation)
    else void live()
    return () => {
      stopped = true
      clearTimeout(timer)
      transport.current = null
    }
  }, [tab])

  useEffect(() => {
    if (!error || needsCode) return
    const timer = setTimeout(() => setError(''), 5000)
    return () => clearTimeout(timer)
  }, [error, needsCode])

  // Screen locking can put a mobile browser to sleep in the middle of a reading.
  useEffect(() => {
    if (!state?.mine || !navigator.wakeLock) return
    let lock: WakeLockSentinel | undefined
    let done = false
    async function hold() {
      if (document.visibilityState !== 'visible') return
      const result = await navigator.wakeLock.request('screen').catch(() => undefined)
      if (done) void result?.release()
      else lock = result
    }
    void hold()
    document.addEventListener('visibilitychange', hold)
    return () => {
      done = true
      document.removeEventListener('visibilitychange', hold)
      void lock?.release()
    }
  }, [state?.mine])

  const send: Command = (action, payload) => transport.current!.send(action, payload)
  return {
    state, error, pending, send, tab,
    clearError: () => setError(''),
    pair: needsCode ? (code: string) => transport.current?.pair(code) : null,
    logout: () => transport.current?.logout(),
  }
}
