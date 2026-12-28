import { useCallback, useEffect, useState } from 'react'
import { BookMarked, Check, RefreshCw, Save, UsersRound } from 'lucide-react'
import './hotwords-panel.css'

type HotwordsSnapshot = {
  path: string
  exists: boolean
  text: string
  terms: string[]
  skipped: string[]
  count: number
  maxTerms: number
  recommendedMax: number
  overRecommended: boolean
  memberSuggestions: string[]
  added?: string[]
}

async function hwCall<T>(path: string, method: 'GET' | 'PUT' | 'POST' = 'GET', body?: unknown): Promise<T> {
  const hasBody = method === 'PUT' || method === 'POST'
  const res = await fetch(path, {
    method,
    headers: hasBody ? { 'Content-Type': 'application/json' } : undefined,
    body: hasBody ? JSON.stringify(body ?? {}) : undefined,
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(10000),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    throw new Error(typeof data?.error === 'string' ? data.error : '请求失败，请稍后重试。')
  }
  return data as T
}

export function HotwordsPanel() {
  const [data, setData] = useState<HotwordsSnapshot | null>(null)
  const [draft, setDraft] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    try {
      const snap = await hwCall<HotwordsSnapshot>('/api/hotwords')
      setData(snap)
      setDraft(snap.text)
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法读取本地热词表。')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const dirty = data !== null && draft !== data.text

  async function handleSave() {
    setSaving(true)
    setError('')
    setNotice('')
    try {
      const snap = await hwCall<HotwordsSnapshot>('/api/hotwords', 'PUT', { text: draft })
      setData(snap)
      setDraft(snap.text)
      setNotice(`已保存 ${snap.count} 个有效热词，下一句话自动生效（无需重启）。`)
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存热词表失败。')
    } finally {
      setSaving(false)
    }
  }

  async function handleSyncMembers() {
    setSyncing(true)
    setError('')
    setNotice('')
    try {
      if (dirty) {
        await hwCall<HotwordsSnapshot>('/api/hotwords', 'PUT', { text: draft })
      }
      const snap = await hwCall<HotwordsSnapshot>('/api/hotwords/sync-members', 'POST', {})
      setData(snap)
      setDraft(snap.text)
      const added = snap.added ?? []
      setNotice(
        added.length
          ? `已从成员档案同步 ${added.length} 个称呼：${added.join('、')}。`
          : '家庭成员姓名与称呼已全部在热词表中，无需重复添加。'
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : '同步成员称呼失败。')
    } finally {
      setSyncing(false)
    }
  }

  const suggestionCount = data?.memberSuggestions.length ?? 0

  return (
    <section className="card panel hw-panel" aria-label="家庭本地热词表">
      <div className="hw-head">
        <div className="hw-title">
          <span className="tile mint">
            <BookMarked size={22} />
          </span>
          <div>
            <h2>家庭本地热词表</h2>
            <p className="hint">
              每行一个词（支持 <code>#</code> 注释），提高家人称呼、学校/小区地名与常说专词的识别率；保存后下一句话自动生效。
            </p>
          </div>
        </div>
        {data && (
          <span className={'hw-count' + (data.overRecommended ? ' warn' : '')}>
            已生效 {data.count} 个 · 建议 ≤ {data.recommendedMax}
          </span>
        )}
      </div>

      {loading && !data ? (
        <p className="hint mt-3">正在读取本地热词表…</p>
      ) : (
        <>
          <textarea
            aria-label="本地热词编辑框"
            className="hw-editor"
            rows={8}
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value)
              setNotice('')
            }}
            placeholder={'# 每行一个热词（至少 2 个字），支持 # 注释\n小舟\n东门\n取快递'}
          />

          <div className="hw-actions">
            <button
              type="button"
              className="btn primary small"
              disabled={saving || syncing || !dirty}
              onClick={() => void handleSave()}
            >
              <Save size={15} />
              {saving ? '保存中…' : '保存热词'}
            </button>
            <button
              type="button"
              className="btn secondary small"
              disabled={saving || syncing}
              onClick={() => void handleSyncMembers()}
            >
              <UsersRound size={15} />
              {syncing
                ? '同步中…'
                : suggestionCount > 0
                  ? `同步成员称呼 (+${suggestionCount})`
                  : '同步成员称呼'}
            </button>
            <button
              type="button"
              className="btn secondary small"
              disabled={saving || syncing}
              onClick={() => void load()}
            >
              <RefreshCw size={15} />
              重新读取
            </button>
            {dirty && <span className="hw-dirty">有未保存修改</span>}
          </div>

          {notice && (
            <p className="hw-notice" role="status">
              <Check size={15} />
              {notice}
            </p>
          )}
          {error && (
            <p className="warnline mt-2" role="alert">
              {error}
            </p>
          )}
          {data?.overRecommended && (
            <p className="warnline mt-2" role="status">
              当前有效热词共 {data.count} 个，超过建议上限 {data.recommendedMax} 个，过多热词可能轻微影响通用识别率。
            </p>
          )}
          {!!data?.skipped.length && (
            <p className="hint mt-2">
              已自动跳过 {data.skipped.length} 条：{data.skipped.slice(0, 5).join('；')}
              {data.skipped.length > 5 ? '…' : ''}
            </p>
          )}
          {!!data?.terms.length && (
            <div className="hw-tags" aria-label="已生效热词列表">
              {data.terms.map((term) => (
                <span key={term} className="hw-tag">
                  {term}
                </span>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  )
}
