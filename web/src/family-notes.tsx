import { useEffect, useState } from 'react'
import { RotateCcw, Search } from 'lucide-react'
import { householdApi, type FamilyNote } from './household-api'
import { Modal } from './layout'

const categories = { general: '生活资料', study: '学习资料', dictation: '听写词' }
const sources: Record<string, string> = { weixin: '微信', voice: '客厅音响', admin: '本机管理页' }
const pageSize = 20

export function FamilyNotesPanel({ refresh }: { refresh: number }) {
  const [draft, setDraft] = useState('')
  const [filters, setFilters] = useState({ category: '' as FamilyNote['category'] | '', query: '', offset: 0 })
  const [page, setPage] = useState<{ notes: FamilyNote[]; has_more: boolean } | null>(null)
  const [selected, setSelected] = useState<FamilyNote | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  // Read from OpenViking only on demand, never during dashboard polling.
  useEffect(() => {
    let active = true
    setError('')
    setPage(null)
    householdApi.findNotes({ ...filters, limit: pageSize }).then(result => {
      if (!active) return
      if (!result.notes.length && filters.offset) {
        setFilters({ ...filters, offset: filters.offset - pageSize })
        return
      }
      setPage(result)
    }).catch(err => {
      if (!active) return
      setError(err instanceof Error ? err.message : '无法读取共享资料。')
    })
    return () => { active = false }
  }, [filters, refresh])

  function search(category = filters.category, query = draft.trim(), offset = 0) {
    setDraft(query)
    setNotice('')
    setFilters({ category, query, offset })
  }

  async function remove(note: FamilyNote) {
    setBusy(true)
    setNotice('')
    try {
      const { deleted } = await householdApi.deleteNote(note.id)
      setNotice(deleted ? '已撤回这条共享资料。' : '这条资料已不在家庭共享记忆中。')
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
      <p className="light mb-3 text-sm">这里显示家庭 OpenViking 中的共享资料。全家人可通过微信或客厅音响查询，个人原件留在各自的空间。</p>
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
          {filters.query || filters.category ? '没有匹配的资料，请换个关键词或类别。' : '还没有共享资料。可以在微信里说“把这份错题本共享给全家”。'}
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
          <p>这条资料会从家庭 OpenViking 删除。个人原件、已有对话和已同步的日程、课表不受影响。</p>
          <div className="modal-actions">
            <button className="btn secondary" disabled={busy} onClick={() => setSelected(null)}>取消</button>
            <button className="btn destructive" disabled={busy} onClick={() => void remove(selected)}>确认撤回</button>
          </div>
        </Modal>
      )}
    </section>
  )
}
