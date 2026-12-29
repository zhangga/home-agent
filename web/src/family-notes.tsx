import { useEffect, useState } from 'react'
import { RotateCcw, Search } from 'lucide-react'
import { householdApi, type FamilyNote, type HouseholdSnapshot } from './household-api'
import { Modal } from './layout'

const categories = { general: '生活资料', study: '学习资料', dictation: '听写词' }
const sources: Record<string, string> = { weixin: '微信', voice: '客厅音响', admin: '本机管理页' }
const pageSize = 20

export function FamilyNotesPanel({ snapshot }: { snapshot: HouseholdSnapshot }) {
  const [draft, setDraft] = useState('')
  const [filters, setFilters] = useState({ category: '' as FamilyNote['category'] | '', query: '', offset: 0 })
  const [page, setPage] = useState<{ notes: FamilyNote[]; has_more: boolean } | null>(null)
  const [selected, setSelected] = useState<FamilyNote | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  // Follow the dashboard refresh without putting private notes in the shared snapshot.
  useEffect(() => {
    let active = true
    householdApi.findNotes({ ...filters, limit: pageSize }).then(result => {
      if (!active) return
      if (!result.notes.length && filters.offset) {
        setFilters({ ...filters, offset: filters.offset - pageSize })
        return
      }
      setPage(result)
      setError('')
    }).catch(err => {
      if (!active) return
      setPage(null)
      setError(err instanceof Error ? err.message : '无法读取共享资料。')
    })
    return () => { active = false }
  }, [filters, snapshot])

  function search(category = filters.category, query = draft.trim(), offset = 0) {
    setDraft(query)
    setError('')
    setNotice('')
    setPage(null)
    setFilters({ category, query, offset })
  }

  async function remove(note: FamilyNote) {
    setBusy(true)
    setNotice('')
    try {
      const { deleted } = await householdApi.deleteNote(note.id)
      setNotice(deleted ? '已撤回这条共享资料。' : '这条资料已不在家庭共享记忆中。')
      setPage(null)
      setFilters({ ...filters })
    } catch (err) {
      setError(err instanceof Error ? err.message : '撤回失败，请稍后重试。')
    } finally {
      setBusy(false)
      setSelected(null)
    }
  }

  return (
    <section className="card panel" aria-label="共享资料">
      <p className="light mb-3 text-sm">这里的资料全家都能查。想留在个人空间，可以在微信里说“只给我记”。</p>
      <form className="hh-form" onSubmit={e => { e.preventDefault(); search() }}>
        <select
          aria-label="资料类别"
          value={filters.category}
          onChange={e => search(e.target.value as typeof filters.category)}
        >
          <option value="">全部资料</option>
          <option value="general">生活资料</option>
          <option value="study">学习资料（含听写）</option>
          <option value="dictation">听写词</option>
        </select>
        <input
          type="search"
          aria-label="搜索共享资料"
          className="grow"
          placeholder="搜索标题或内容"
          value={draft}
          onChange={e => {
            setDraft(e.target.value)
            if (!e.target.value && filters.query) search(filters.category, '')
          }}
        />
        <button className="btn primary small" type="submit"><Search size={15} />搜索</button>
      </form>
      {notice && <p role="status" className="hint">{notice}</p>}
      {error && <p role="alert" className="warnline">{error}</p>}
      {!page ? (
        !error && <p className="light">正在读取共享资料…</p>
      ) : !page.notes.length ? (
        <div className="hh-empty">
          {filters.query || filters.category ? '没有匹配的资料，请换个关键词或类别。' : '还没有共享资料。试试在微信里发一份错题本。'}
        </div>
      ) : (
        <>
          {(filters.offset > 0 || page.has_more) && (
            <div className="flex flex-wrap items-center justify-end gap-3">
              <button className="btn secondary small" disabled={!filters.offset}
                onClick={() => search(filters.category, filters.query, filters.offset - pageSize)}>上一页</button>
              <span className="light text-sm">第 {filters.offset / pageSize + 1} 页</span>
              <button className="btn secondary small" disabled={!page.has_more}
                onClick={() => search(filters.category, filters.query, filters.offset + pageSize)}>下一页</button>
            </div>
          )}
          {page.notes.map(note => (
            <article className="hh-row" key={note.id}>
              <div className="hh-row-main wrap-anywhere">
                <div className="flex flex-wrap items-center gap-2">
                  <strong>{note.title}</strong>
                  <span className="hh-tag">{categories[note.category]}</span>
                </div>
                <p className="mt-1 whitespace-pre-wrap text-sm">{note.content}</p>
                <div className="hh-meta">
                  <time dateTime={note.note_date}>{note.note_date}</time>
                  <span>{sources[note.source] || note.source}</span>
                  <span>{note.added_by || '家人'}</span>
                </div>
              </div>
              <button className="btn small secondary" aria-label={'撤回 ' + note.title} onClick={() => setSelected(note)}>
                <RotateCcw size={14} />撤回
              </button>
            </article>
          ))}
        </>
      )}
      {selected && (
        <Modal title="撤回共享资料？" close={() => !busy && setSelected(null)}>
          <div className="wrap-anywhere">
            <strong>{selected.title}</strong>
            <div className="hh-meta">{selected.note_date} · {selected.added_by || '家人'}</div>
            <p className="mt-1 whitespace-pre-wrap">{selected.content}</p>
          </div>
          <p>撤回后，全家都无法再从共享资料中查到这一条。个人空间里的原件会保留。</p>
          <div className="modal-actions">
            <button className="btn secondary" disabled={busy} onClick={() => setSelected(null)}>取消</button>
            <button className="btn destructive" disabled={busy} onClick={() => void remove(selected)}>确认撤回</button>
          </div>
        </Modal>
      )}
    </section>
  )
}
