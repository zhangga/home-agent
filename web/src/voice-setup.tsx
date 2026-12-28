import { useState } from 'react'
import { ChevronRight, Plus, X } from 'lucide-react'
import type { Command, IndividualMember, Member, State } from './api'

const slots = [...'ABCD']
const freeSlot = (members: Member[]) => slots.find((id) => !members.some((m) => m.id === id))
const modes = { individual: '逐人登记', group: '整组登记', trial: '临时试读' }

export function memberStatus(s: State, member: IndividualMember) {
  if (!member.ready) return '原声纹 · 待补录'
  return s.roster.pending?.includes(member.id) ? '已保存 · 待应用' : '已登记'
}

type SetupProps = {
  s: State
  send: Command
  busy: boolean
  member?: Member
  close: () => void
}

export function RegistrationForm({ s, send, busy, member, close }: SetupProps) {
  const existing = s.individualMembers ?? s.roster.members.map((m) => ({ ...m, ready: true }))
  const [mode, setMode] = useState<keyof typeof modes>('individual')
  const individual = mode === 'individual'
  const trial = mode === 'trial'
  const [slot, setSlot] = useState(() =>
    member?.id ?? existing.find((m) => !m.ready)?.id ?? freeSlot(existing) ?? 'A')
  const person = existing.find((m) => m.id === slot)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const name = person?.name ?? drafts[slot] ?? ''
  // Slots are stable IDs used by historical memories, even after removing a row.
  const [rows, setRows] = useState<Member[]>(() => {
    const initial = [...s.roster.members]
    while (initial.length < 2) initial.push({ id: freeSlot(initial)!, name: '' })
    return initial
  })
  const addMember = () => setRows([...rows, { id: freeSlot(rows)!, name: '' }])
  const chooseMode = (next: keyof typeof modes) => {
    if (next === 'group' && rows.length === 1) addMember()
    setMode(next)
  }
  const selected = individual ? [{ id: slot, name }] : rows
  const members = Object.fromEntries(selected.map((m) => [m.id, m.name.trim() || '成员 ' + m.id]))
  const duplicate = individual
    ? existing.some((m) => m.id !== slot && m.name.toLowerCase() === members[slot].toLowerCase())
    : new Set(Object.values(members).map((n) => n.toLowerCase())).size !== rows.length
  const begin = async () => {
    if (await send('voice.start', { members, trial, individual })) close()
  }
  return (
    <>
      {!member && (
        <div className="segmented enrollment-mode" role="group" aria-label="登记方式">
          {(Object.keys(modes) as (keyof typeof modes)[]).map((key) => (
            <button key={key} aria-pressed={mode === key} onClick={() => chooseMode(key)}>{modes[key]}</button>
          ))}
        </div>
      )}
      {individual ? (
        <>
          {!member && (
            <fieldset className="speaker-picker">
              <legend>选择成员代号</legend>
              <div className="speaker-options">
                {slots.map((id) => {
                  const entry = existing.find((m) => m.id === id)
                  return (
                    <button key={id} aria-pressed={slot === id} onClick={() => setSlot(id)}>
                      <span>{id}</span>
                      <strong>{entry?.name ?? '空位'}</strong>
                    </button>
                  )
                })}
              </div>
            </fieldset>
          )}
          <div>
            <label className="flex items-center gap-3">
              <span className="avatar">{slot}</span>
              <input
                maxLength={24}
                aria-label={'成员 ' + slot + ' 显示名'}
                placeholder={'成员 ' + slot + ' 的显示名'}
                value={name}
                readOnly={!!person}
                onChange={(event) => setDrafts({ ...drafts, [slot]: event.target.value })}
              />
            </label>
            {person && <small className="wrap-anywhere">{memberStatus(s, person)} · 保留原代号和显示名</small>}
          </div>
        </>
      ) : (
        <>
          <div className="fields">
            {rows.map(({ name, id }) => (
              <label key={id} className="flex gap-3 items-center">
                <span className="avatar">{id}</span>
                <input
                  maxLength={24}
                  placeholder={'成员 ' + id}
                  value={name}
                  onChange={(e) => setRows(rows.map((m) => (m.id === id ? { id, name: e.target.value } : m)))}
                  aria-label={'成员 ' + id + ' 显示名'}
                />
                {rows.length > (trial ? 1 : 2) && (
                  <button className="icon" aria-label={'移除成员 ' + id}
                    onClick={() => setRows(rows.filter((m) => m.id !== id))}>
                    <X size={17} />
                  </button>
                )}
              </label>
            ))}
          </div>
          {rows.length < 4 && (
            <button className="link" onClick={addMember}>
              <Plus size={16} /> 添加成员
            </button>
          )}
        </>
      )}
      {duplicate && <p className="warnline">成员显示名不能相同。</p>}
      <p>
        {individual ? '只需本人到场，确认保存后仅更新此人的声纹。' :
          trial ? '可以只留 1 位成员试读，结束后清空，不改变原档案。' :
          '确认保存后会替换整组声纹档案。'}
        {!trial && 'Mac 会保存声纹和 3 句校准语音的特征，供以后自动校准，不保存录音。'}
      </p>
      <p className="hint">{selected.length === 1 ? '本人' : '每人'}需要 60 秒有效人声和 3 句校准。使用客厅麦克风，期间暂停客厅唤醒与监听。</p>
      <button
        className="btn primary full"
        disabled={busy || !s.mic.online || duplicate || s.speakerNeedsRetry}
        onClick={begin}
      >
        {s.mic.online ? '下一步，确认朗读' : '等待麦克风连接'}
        <ChevronRight size={17} />
      </button>
    </>
  )
}
