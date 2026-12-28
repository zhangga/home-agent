import { useCallback, useEffect, useRef, useState } from 'react'
import { CheckCircle2, LoaderCircle, Mic, QrCode, Smartphone, Wifi } from 'lucide-react'
import { QRCodeSVG } from 'qrcode.react'
import './phone-access.css'

type Access = {
  status?: 'off' | 'pairing' | 'paired'
  url?: string
  code?: string
  token?: string
  fingerprint?: string
  remaining?: number
  error?: string
}

function remaining(seconds: number) {
  return [Math.floor(seconds / 60), seconds % 60].map((value) => String(value).padStart(2, '0')).join(':')
}

function Invitation({ access }: { access: Access }) {
  return (
    <>
      <div className="phone-invite">
        <h3>用手机相机扫码</h3>
        <p>手机和 Mac 需连接同一个家庭 Wi-Fi。</p>
        <div className="phone-options">
          <QRCodeSVG
            value={access.url + '#pair=' + access.token}
            size={184}
            marginSize={4}
            fgColor="#143b32"
            level="M"
            role="img"
            aria-label="手机配对二维码"
          />
          <div className="phone-manual">
            <span>或在手机浏览器打开</span>
            <strong>{access.url}</strong>
            <div>
              配对码
              <strong>{access.code}</strong>
            </div>
          </div>
        </div>
        <span className="count">5 分钟内有效，仅限一次 · 剩余 {remaining(access.remaining ?? 0)}</span>
      </div>
      <div className="phone-certificate">
        这台 Mac 使用自签名证书。如浏览器提示风险，请先核对地址和证书指纹，无法确认时请取消。
        <details>
          <summary>查看 SHA-256 证书指纹</summary>
          <code>{access.fingerprint}</code>
        </details>
      </div>
    </>
  )
}

export function PhoneAccess({ close }: { close: () => void }) {
  const [access, setAccess] = useState<Access | null>(null)
  const error = access?.error
  const [busy, setBusy] = useState(false)
  const active = useRef<AbortController | null>(null)

  const request = useCallback(async (action?: 'start' | 'stop') => {
    if (!action && active.current) return
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    const timeout = window.setTimeout(() => controller.abort(), 8000)
    if (action) setBusy(true)
    try {
      const options = action && {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      }
      const response = await fetch(action ? '/api/phone/' + action : '/api/phone', {
        ...options,
        cache: 'no-store',
        signal: controller.signal,
      })
      const next: Access = await response.json()
      if (active.current !== controller) return
      setAccess(next.status ? next : { error: next.error || '操作未完成，请稍后重试。' })
    } catch {
      if (active.current === controller) {
        setAccess({ error: '暂时无法获取手机访问状态，正在重新连接。' })
      }
    } finally {
      clearTimeout(timeout)
      if (active.current === controller) {
        active.current = null
        setBusy(false)
      }
    }
  }, [])

  useEffect(() => {
    void request()
    const timer = window.setInterval(() => void request(), 2000)
    return () => {
      clearInterval(timer)
      active.current?.abort()
      active.current = null
    }
  }, [request])

  return (
    <>
      {error && (
        <p className="warnline" role="alert">
          {error}
        </p>
      )}
      {!access && !error && <p role="status">正在获取手机访问状态…</p>}
      {access?.status === 'off' && (
        <>
          <div className="phone-intro">
            <span className="tile mint">
              <Smartphone size={25} />
            </span>
            <h3>在手机上管理 Home Agent</h3>
            <p>
              连接同一个家庭 Wi-Fi 后，配对的手机可以查看、更正和删除家庭发言，也可以登记声纹、切换转写模型。
            </p>
          </div>
          <p className="hint">一次只能配对一台手机，访问权限保留 2 小时。请勿分享二维码或配对码。</p>
          <button className="btn primary full" disabled={busy} onClick={() => request('start')}>
            {busy ? <LoaderCircle className="animate-spin" size={18} /> : <QrCode size={18} />}
            开启配对
          </button>
        </>
      )}
      {access?.status === 'pairing' && (
        <>
          <Invitation access={access} />
          <button className="btn secondary full" disabled={busy} onClick={() => request('stop')}>
            取消配对
          </button>
        </>
      )}
      {access?.status === 'paired' && (
        <>
          <div className="phone-intro" role="status">
            <span className="tile mint">
              <CheckCircle2 size={26} />
            </span>
            <h3>手机已配对</h3>
            <p>在手机上打开「家庭记忆」查看发言，或打开「家庭成员」登记声纹。朗读时请保持页面在前台。</p>
            <span className="count">
              本次访问有效期 2 小时 · 剩余 {Math.ceil((access.remaining ?? 0) / 60)} 分钟
            </span>
          </div>
          <p>关掉这个窗口后，手机仍可管理这台 Mac。你可以随时回到这里关闭手机访问。</p>
          <div className="modal-actions">
            <button className="btn secondary danger" disabled={busy} onClick={() => request('stop')}>
              关闭手机访问
            </button>
            <button className="btn primary" disabled={busy} onClick={close}>
              完成
            </button>
          </div>
        </>
      )}
    </>
  )
}

type PairPhoneProps = { submit: (code: string) => void; error: string; busy: boolean }

export function PairPhone({ submit, error, busy }: PairPhoneProps) {
  const [code, setCode] = useState('')
  return (
    <main className="phone-pair">
      <div className="phone-shell">
        <div className="logo">
          <img src="/assets/brand.svg" width="38" height="38" alt="" />
          Home Agent
        </div>
        <form
          className="card"
          onSubmit={(event) => {
            event.preventDefault()
            if (!busy && code.length === 6) submit(code)
          }}
        >
          <h1>连接到 Mac</h1>
          <p>在 Mac 管理页打开「手机访问」，点击「开启配对」，输入屏幕上的配对码。</p>
          <label>
            6 位配对码
            <input
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              enterKeyHint="go"
              pattern="[0-9]{6}"
              placeholder="000000"
              value={code}
              onChange={(event) => setCode(event.target.value.replace(/\D/g, '').slice(0, 6))}
              disabled={busy}
              required
            />
          </label>
          {error && (
            <p className="warnline" role="alert">
              {error}
            </p>
          )}
          <button className="btn primary full" type="submit" disabled={busy || code.length !== 6}>
            {busy && <LoaderCircle className="animate-spin" size={18} />}
            {busy ? '正在连接…' : '连接'}
          </button>
        </form>
        <div className="phone-network">
          <Wifi size={16} />
          请与 Mac 连接同一个家庭 Wi-Fi
        </div>
      </div>
    </main>
  )
}

export function PhoneSession({ close, logout }: { close: () => void; logout: () => void }) {
  return (
    <>
      <div className="phone-intro">
        <span className="tile mint">
          <Mic size={24} />
        </span>
        <h3>客厅麦克风负责收音</h3>
        <p>用手机控制登记和测试，无需打开手机麦克风。朗读期间请保持页面在前台，避免锁屏或切换网络。</p>
      </div>
      <p className="hint">断开后，如需再次访问，请在 Mac 上重新开启配对。</p>
      <div className="modal-actions">
        <button className="btn secondary danger" onClick={logout}>
          断开连接
        </button>
        <button className="btn primary" onClick={close}>
          知道了
        </button>
      </div>
    </>
  )
}
