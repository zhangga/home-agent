import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Bell,
  BellRing,
  BookOpen,
  CalendarDays,
  Check,
  CheckCircle2,
  ListChecks,
  MapPin,
  MessageSquareText,
  Package,
  Plus,
  Radio,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Sunrise,
  Trash2,
  UsersRound,
  XCircle,
} from 'lucide-react'
import { onPhone } from './api'
import { Head, Modal } from './layout'
import {
  householdApi,
  type HouseholdMember,
  type HouseholdSnapshot,
  type ScheduleItem,
} from './household-api'
import { AutoCapturePanel } from './auto-capture'
import { BriefingsPanel } from './briefings'
import { FamilyNotesPanel } from './family-notes'
import { MedicineLabels, PickupPanel } from './intake'
import { TimetablePanel } from './timetable'
import './household.css'

type SubTab = 'lists' | 'pickups' | 'notes' | 'courses' | 'briefings' | 'items' | 'schedules' | 'members' | 'relays' | 'auto-capture'

const roleLabels: Record<HouseholdMember['role'], string> = {
  parent: '家长',
  adult: '成人',
  child: '儿童',
}
const recurrenceLabels: Record<ScheduleItem['recurrence'], string> = {
  none: '一次性',
  daily: '每天',
  weekly: '每周',
  monthly: '每月',
  weekdays: '工作日',
  weekends: '周末',
  custom: '自定义',
}
const kindLabels: Record<ScheduleItem['kind'], string> = {
  reminder: '提醒',
  event: '日程',
  todo: '待办',
}
const relayStatusInfo: Record<string, { label: string; cls: string }> = {
  pending: { label: '待发送（5秒可取消）', cls: 'warn' },
  dispatching: { label: '发送中', cls: 'warn' },
  queued_weixin: { label: '等待微信投递', cls: 'warn' },
  delivered_weixin: { label: '已送达微信', cls: 'ok' },
  queued_room: { label: '等待客厅播放', cls: 'warn' },
  playing_room: { label: '客厅播放中', cls: 'warn' },
  played_room: { label: '播放完成', cls: 'ok' },
  delivered_room: { label: '已提交，播放未确认', cls: 'quiet' },
  cancelled: { label: '已取消', cls: 'quiet' },
  failed: { label: '未送达', cls: 'warn' },
}

function fmtTime(iso: string | null): string {
  if (!iso) return '未定时间'
  return iso.replace('T', ' ').slice(0, 16)
}

function isAllDaySchoolEvent(item: ScheduleItem): boolean {
  return item.source === 'school_notice' && fmtTime(item.due_at).endsWith(' 00:00')
}

function scheduleTime(item: ScheduleItem): string {
  return isAllDaySchoolEvent(item) ? fmtTime(item.due_at).slice(0, 10) + ' 全天' : fmtTime(item.next_notify_at || item.due_at)
}

export function Household({ initialTab = 'lists' }: { initialTab?: SubTab }) {
  const [tab, setTab] = useState<SubTab>(initialTab)
  const [data, setData] = useState<HouseholdSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notesRefresh, setNotesRefresh] = useState(0)
  const [schoolRemoval, setSchoolRemoval] = useState<{ label: string; action: () => Promise<unknown> } | null>(null)

  // Form states
  const [listName, setListName] = useState('买菜清单')
  const [listItemText, setListItemText] = useState('')
  const [listItemQty, setListItemQty] = useState('')

  const [itemSearch, setItemSearch] = useState('')
  const [itemName, setItemName] = useState('')
  const [itemLoc, setItemLoc] = useState('')
  const [itemNote, setItemNote] = useState('')

  const [schedTitle, setSchedTitle] = useState('')
  const [schedKind, setSchedKind] = useState<'reminder' | 'event' | 'todo'>('reminder')
  const [schedDue, setSchedDue] = useState('')
  const [schedRec, setSchedRec] = useState<ScheduleItem['recurrence']>('none')
  const [schedTarget, setSchedTarget] = useState('')
  const [schedChannel, setSchedChannel] = useState<'auto' | 'room' | 'none'>('auto')

  const [memId, setMemId] = useState('')
  const [memName, setMemName] = useState('')
  const [memRole, setMemRole] = useState<HouseholdMember['role']>('adult')
  const [memAliases, setMemAliases] = useState('')
  const [memInstance, setMemInstance] = useState('')
  const [memVoice, setMemVoice] = useState('')
  const [memNotes, setMemNotes] = useState('')

  const load = useCallback(async () => {
    setError('')
    try {
      const snap = await householdApi.snapshot()
      setData(snap)
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法读取家庭事实库')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => { void load() }, 8000)
    return () => clearInterval(timer)
  }, [load])

  useEffect(() => {
    setTab(initialTab)
  }, [initialTab])

  async function run(action: () => Promise<unknown>) {
    setBusy(true)
    setError('')
    try {
      await action()
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败，请重试。')
    } finally {
      setBusy(false)
    }
  }

  function removeItem(source: string | undefined, label: string, action: () => Promise<unknown>) {
    if (source === 'school_notice') setSchoolRemoval({ label, action })
    else void run(action)
  }

  const totalListCount = useMemo(() => {
    if (!data) return 0
    return Object.values(data.lists).reduce((acc, arr) => acc + arr.filter((x) => !x.checked).length, 0)
  }, [data])

  const filteredItems = useMemo(() => {
    if (!data) return []
    const q = itemSearch.trim().toLowerCase()
    if (!q) return data.items
    const matching = new Set(data.medicine_batches?.filter(b =>
      (b.specification + ' ' + b.expires_on).toLowerCase().includes(q)).map(b => b.item_id))
    return data.items.filter((i) =>
      matching.has(i.id) || `${i.item_name} ${i.location} ${i.note} ${i.aliases.join(' ')}`.toLowerCase().includes(q)
    )
  }, [data, itemSearch])

  const memberNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const m of data?.members ?? []) map.set(m.id, m.name)
    return map
  }, [data])

  const guestOn = !!data?.state.guest_mode
  const weixinInstances = (data?.instances ?? []).filter((i) => i.channel === 'weixin')

  return (
    <>
      <Head
        title="家庭记忆与协同"
        copy={
          data ? (
            <>
              <span>家庭记忆 · 客厅与微信共享</span>
              <span className="sep" />
              免打扰 {data.state.quiet_hours_start}–{data.state.quiet_hours_end}
              {data.state.in_quiet_hours ? '（当前生效）' : ''}
            </>
          ) : '正在读取家庭事实库…'
        }
      >
        <div className="hh-head-actions">
          <button
            className={'hh-guest-pill' + (guestOn ? ' on' : '')}
            disabled={busy || !data}
            onClick={() => run(() => householdApi.setGuestMode(!guestOn))}
            title="开启访客模式后，客厅仅提供公开问答，不主动播报私事"
          >
            {guestOn ? <ShieldAlert size={16} /> : <ShieldCheck size={16} />}
            {guestOn ? '访客模式：已开启' : '访客模式：关闭'}
          </button>
          <button className="btn secondary small" disabled={busy} onClick={() => {
            if (tab === 'notes') setNotesRefresh(value => value + 1)
            void load()
          }}>
            <RefreshCw size={15} />
            刷新
          </button>
        </div>
      </Head>

      {error && <p className="warnline mb-4" role="alert">{error}</p>}

      {schoolRemoval && (
        <Modal title="删除学校安排？" close={() => setSchoolRemoval(null)}>
          <strong className="wrap-anywhere">{schoolRemoval.label}</strong>
          <p>对应的学校日程和关联的课表调整会一起删除。若删除的是复课通知，关联假期将恢复为复课日期待通知。</p>
          <p>共享资料中的学校通知摘要会保留。</p>
          <div className="modal-actions">
            <button className="btn secondary" onClick={() => setSchoolRemoval(null)}>取消</button>
            <button className="btn destructive" disabled={busy} onClick={() => {
              setSchoolRemoval(null)
              void run(schoolRemoval.action)
            }}>确认删除</button>
          </div>
        </Modal>
      )}

      <div className="hh-tabs" role="tablist" aria-label="家庭记忆分类">
        <button className="hh-tab" role="tab" aria-selected={tab === 'lists'} onClick={() => setTab('lists')}>
          <ListChecks size={16} />共享清单 <span className="hh-count">{totalListCount}</span>
        </button>
        {!onPhone && (
          <button className="hh-tab" role="tab" aria-selected={tab === 'pickups'} onClick={() => setTab('pickups')}>
            <Package size={16} />快递取件 <span className="hh-count">{data?.pickups?.count ?? 0}</span>
          </button>
        )}
        {!onPhone && (
          <button className="hh-tab" role="tab" aria-selected={tab === 'notes'} onClick={() => setTab('notes')}>
            <BookOpen size={16} />共享资料
          </button>
        )}
        <button className="hh-tab" role="tab" aria-selected={tab === 'courses'} onClick={() => setTab('courses')}>
          <CalendarDays size={16} />课程表 <span className="hh-count">{data?.timetable.courses.length ?? 0}</span>
        </button>
        <button className="hh-tab" role="tab" aria-selected={tab === 'briefings'} onClick={() => setTab('briefings')}>
          <Sunrise size={16} />早晚简报
        </button>
        <button className="hh-tab" role="tab" aria-selected={tab === 'items'} onClick={() => setTab('items')}>
          <MapPin size={16} />物品位置 <span className="hh-count">{data?.items.length ?? 0}</span>
        </button>
        <button className="hh-tab" role="tab" aria-selected={tab === 'schedules'} onClick={() => setTab('schedules')}>
          <Bell size={16} />日程与提醒 <span className="hh-count">{data?.schedules.length ?? 0}</span>
        </button>
        <button className="hh-tab" role="tab" aria-selected={tab === 'members'} onClick={() => setTab('members')}>
          <UsersRound size={16} />成员与实例 <span className="hh-count">{data?.members.length ?? 0}</span>
        </button>
        <button className="hh-tab" role="tab" aria-selected={tab === 'relays'} onClick={() => setTab('relays')}>
          <MessageSquareText size={16} />传话记录 <span className="hh-count">{data?.relays.length ?? 0}</span>
        </button>
        {!onPhone && (
          <button className="hh-tab" role="tab" aria-selected={tab === 'auto-capture'} onClick={() => setTab('auto-capture')}>
            <Radio size={16} />自动收录
            {!!data?.auto_capture_summary?.pending_count && (
              <span className="hh-count ac-pending-pill">{data.auto_capture_summary.pending_count} 待确认</span>
            )}
          </button>
        )}
      </div>

      {tab === 'notes' && !onPhone ? (
        <FamilyNotesPanel refresh={notesRefresh} />
      ) : loading && !data ? (
        <section className="card panel"><p>正在加载…</p></section>
      ) : !data ? (
        <section className="card panel"><p>暂时无法连接本机家庭事实库。</p></section>
      ) : tab === 'auto-capture' && !onPhone ? (
        <AutoCapturePanel schedules={data.schedules} onHouseholdChanged={load} />
      ) : tab === 'courses' ? (
        <TimetablePanel timetable={data.timetable} members={data.members} busy={busy} run={run} removeItem={removeItem} />
      ) : tab === 'briefings' ? (
        <BriefingsPanel briefings={data.briefings} members={data.members} busy={busy} run={run} />
      ) : tab === 'pickups' && !onPhone ? (
        <PickupPanel data={data.pickups} busy={busy} run={run} />
      ) : tab === 'lists' ? (
        <section className="card panel">
          <form
            className="hh-form"
            onSubmit={(e) => {
              e.preventDefault()
              const content = listItemText.trim()
              if (!content) return
              void run(async () => {
                await householdApi.addListItems(listName.trim() || '买菜清单', [{ content, quantity: listItemQty.trim() }])
                setListItemText('')
                setListItemQty('')
              })
            }}
          >
            <input
              aria-label="清单名称"
              value={listName}
              onChange={(e) => setListName(e.target.value)}
              placeholder="清单名称（如买菜清单）"
              style={{ width: 150 }}
            />
            <input
              aria-label="物品名称"
              className="grow"
              value={listItemText}
              onChange={(e) => setListItemText(e.target.value)}
              placeholder="添加条目，如 牛奶、鸡蛋、电池…"
            />
            <input
              aria-label="数量"
              value={listItemQty}
              onChange={(e) => setListItemQty(e.target.value)}
              placeholder="数量（可选）"
              style={{ width: 120 }}
            />
            <button className="btn primary small" type="submit" disabled={busy || !listItemText.trim()}>
              <Plus size={16} />添加
            </button>
          </form>

          {!Object.keys(data.lists).length ? (
            <div className="hh-empty">
              <p>还没有共享清单条目。可以直接对麦克说“买菜清单加一盒牛奶”，或在上方添加。</p>
            </div>
          ) : (
            <div className="hh-grid">
              {Object.entries(data.lists).map(([name, items]) => {
                const doneCount = items.filter((i) => i.checked).length
                return (
                  <div className="hh-card" key={name}>
                    <div className="hh-card-head">
                      <h3>{name}</h3>
                      {doneCount > 0 && (
                        <button
                          className="link"
                          disabled={busy}
                          onClick={() => run(() => householdApi.updateListItems({ action: 'clear_checked', list_name: name }))}
                        >
                          清空已完成 ({doneCount})
                        </button>
                      )}
                    </div>
                    {items.map((entry) => (
                      <div key={entry.id} className={'hh-list-row' + (entry.checked ? ' checked' : '')}>
                        <button
                          className="icon"
                          aria-label={entry.checked ? '取消勾选 ' + entry.content : '勾选完成 ' + entry.content}
                          disabled={busy}
                          onClick={() =>
                            run(() =>
                              householdApi.updateListItems({
                                action: entry.checked ? 'uncheck' : 'check',
                                item_ids: [entry.id],
                              })
                            )
                          }
                        >
                          {entry.checked ? <CheckCircle2 size={18} /> : <Check size={18} />}
                        </button>
                        <span className="hh-list-text">{entry.content}</span>
                        {entry.source === 'auto_capture' && <span className="hh-tag quiet">自动收录</span>}
                        {entry.quantity && <span className="hh-qty">{entry.quantity}</span>}
                        <button
                          className="icon danger"
                          aria-label={'删除 ' + entry.content}
                          disabled={busy}
                          onClick={() =>
                            run(() => householdApi.updateListItems({ action: 'delete', item_ids: [entry.id] }))
                          }
                        >
                          <Trash2 size={15} />
                        </button>
                      </div>
                    ))}
                  </div>
                )
              })}
            </div>
          )}
        </section>
      ) : tab === 'items' ? (
        <section className="card panel">
          <form
            className="hh-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (!itemName.trim() || !itemLoc.trim()) return
              void run(async () => {
                await householdApi.setItem({
                  item_name: itemName.trim(),
                  location: itemLoc.trim(),
                  note: itemNote.trim(),
                })
                setItemName('')
                setItemLoc('')
                setItemNote('')
              })
            }}
          >
            <input
              aria-label="任意物品名称"
              value={itemName}
              onChange={(e) => setItemName(e.target.value)}
              placeholder="物品名称（如 孩子医保卡）"
              style={{ width: 170 }}
            />
            <input
              aria-label="存放位置"
              className="grow"
              value={itemLoc}
              onChange={(e) => setItemLoc(e.target.value)}
              placeholder="当前位置（如 主卧床头柜抽屉）"
            />
            <input
              aria-label="备注"
              value={itemNote}
              onChange={(e) => setItemNote(e.target.value)}
              placeholder="备注（可选）"
              style={{ width: 150 }}
            />
            <button className="btn primary small" type="submit" disabled={busy || !itemName.trim() || !itemLoc.trim()}>
              <Plus size={16} />保存位置
            </button>
          </form>

          {data.items.length > 0 && (
            <div className="mb-3 flex items-center gap-2">
              <Search size={16} />
              <input
                aria-label="搜索物品"
                value={itemSearch}
                onChange={(e) => setItemSearch(e.target.value)}
                placeholder="按名称、位置、规格或有效期筛选…"
                style={{ padding: '7px 11px', borderRadius: 10, border: '1px solid #d4ddd7', width: 285, minWidth: 0 }}
              />
            </div>
          )}

          {!filteredItems.length ? (
            <div className="hh-empty">
              <p>{data.items.length ? '没有匹配的物品。' : '还没有物品位置记录。可以对麦克说“记一下医保卡在床头柜”，不限物品种类。'}</p>
            </div>
          ) : (
            <div>
              {filteredItems.map((item) => {
                const batches = data.medicine_batches?.filter(b => b.item_id === item.id) ?? []
                return <div className="hh-row" key={item.id}>
                  <div className="hh-row-main wrap-anywhere">
                    <strong>{item.item_name}</strong>
                    <span className="ml-2" style={{ color: 'var(--green)', fontWeight: 500 }}>→ {item.location}</span>
                    {item.source === 'auto_capture' && <span className="ml-2 hh-tag quiet">自动收录</span>}
                    <div className="hh-meta">
                      {item.note && <span>备注：{item.note}</span>}
                      {item.aliases.length > 0 && <span>别名：{item.aliases.join(' / ')}</span>}
                      <span>更新人：{item.updated_by || '家人'}</span>
                      <span>{fmtTime(item.updated_at)}</span>
                    </div>
                    {batches.length > 0 && <MedicineLabels batches={batches} busy={busy} run={run} />}
                  </div>
                  {!batches.length && <button
                    className="icon danger"
                    aria-label={'删除物品 ' + item.item_name}
                    disabled={busy}
                    onClick={() => run(() => householdApi.deleteItem(item.item_name))}
                  >
                    <Trash2 size={16} />
                  </button>}
                </div>
              })}
            </div>
          )}
        </section>
      ) : tab === 'schedules' ? (
        <section className="card panel">
          <form
            className="hh-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (!schedTitle.trim()) return
              void run(async () => {
                await householdApi.upsertSchedule({
                  title: schedTitle.trim(),
                  kind: schedKind,
                  due_at: schedDue ? new Date(schedDue).toISOString() : null,
                  recurrence: schedRec,
                  target_member: schedTarget || null,
                  channel: schedKind === 'todo' ? 'none' : schedChannel,
                })
                setSchedTitle('')
                setSchedDue('')
              })
            }}
          >
            <input
              aria-label="事项标题"
              className="grow"
              value={schedTitle}
              onChange={(e) => setSchedTitle(e.target.value)}
              placeholder="事项或提醒内容（如 每周三提醒交作业）"
            />
            <select aria-label="类型" value={schedKind} onChange={(e) => setSchedKind(e.target.value as ScheduleItem['kind'])}>
              <option value="reminder">提醒</option>
              <option value="event">日程</option>
              <option value="todo">待办</option>
            </select>
            <input
              aria-label="时间"
              type="datetime-local"
              value={schedDue}
              onChange={(e) => setSchedDue(e.target.value)}
            />
            <select
              aria-label="重复周期"
              value={schedRec}
              onChange={(e) => setSchedRec(e.target.value as ScheduleItem['recurrence'])}
            >
              <option value="none">一次性</option>
              <option value="daily">每天</option>
              <option value="weekdays">工作日</option>
              <option value="weekends">周末</option>
              <option value="weekly">每周</option>
              <option value="monthly">每月</option>
            </select>
            <select aria-label="提醒对象" value={schedTarget} onChange={(e) => setSchedTarget(e.target.value)}>
              <option value="">全家</option>
              {data.members.map((m) => (
                <option key={m.id} value={m.id}>{m.name}</option>
              ))}
            </select>
            <select
              aria-label="提醒渠道"
              value={schedChannel}
              onChange={(e) => setSchedChannel(e.target.value as 'auto' | 'room' | 'none')}
            >
              <option value="auto">微信优先+客厅兜底</option>
              <option value="room">客厅音箱</option>
              <option value="none">不主动推送</option>
            </select>
            <button className="btn primary small" type="submit" disabled={busy || !schedTitle.trim()}>
              <Plus size={16} />添加
            </button>
          </form>

          {!data.schedules.length ? (
            <div className="hh-empty">
              <p>当前没有进行中的日程、待办或周期提醒。</p>
            </div>
          ) : (
            <div>
              {data.schedules.map((s) => (
                <div className="hh-row hh-schedule" key={s.id}>
                  <div className="hh-row-main">
                    <strong>{s.title}</strong>
                    <div className="hh-meta">
                      <span className="hh-tag">{kindLabels[s.kind]}</span>
                      <span className="hh-tag quiet">{recurrenceLabels[s.recurrence]}</span>
                      {s.source === 'auto_capture' && <span className="hh-tag quiet">自动收录</span>}
                      {s.source === 'school_notice' && <span className="hh-tag">学校通知同步</span>}
                      {s.channel === 'none' && <span className="hh-tag quiet">不单独到点提醒</span>}
                      <span>时间：{scheduleTime(s)}</span>
                      <span>对象：{s.target_member_id ? (memberNameById.get(s.target_member_id) ?? s.target_member_id) : '全家'}</span>
                    </div>
                  </div>
                  {s.channel === 'none' && s.due_at && !isAllDaySchoolEvent(s) && (
                    <button
                      className="btn secondary small"
                      disabled={busy}
                      onClick={() => run(() => householdApi.updateScheduleChannel(s.id, 'auto'))}
                    >
                      <BellRing size={14} />开启提醒
                    </button>
                  )}
                  <button
                    className="btn secondary small"
                    disabled={busy}
                    onClick={() => run(() => householdApi.updateScheduleStatus(s.id, 'done'))}
                  >
                    <Check size={14} />完成
                  </button>
                  <button
                    className="icon danger"
                    aria-label={'删除事项 ' + s.title}
                    disabled={busy}
                    onClick={() => removeItem(s.source, `${scheduleTime(s)} · ${s.title}`,
                      () => householdApi.updateScheduleStatus(s.id, 'delete'))}
                  >
                    <Trash2 size={16} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      ) : tab === 'members' ? (
        <div className="flex flex-col gap-4">
          <section className="card panel">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
              <h2>家庭成员档案</h2>
              <a className="btn secondary small" href="#guide">填写说明</a>
            </div>
            <form
              className="hh-form"
              onSubmit={(e) => {
                e.preventDefault()
                if (!memId.trim() || !memName.trim()) return
                void run(async () => {
                  await householdApi.upsertMember({
                    id: memId.trim(),
                    name: memName.trim(),
                    role: memRole,
                    aliases: memAliases.split(/[,，]/).map((x) => x.trim()).filter(Boolean),
                    instance_id: memInstance || null,
                    voice_id: memVoice || null,
                    notes: memNotes.trim(),
                  })
                  setMemId('')
                  setMemName('')
                  setMemAliases('')
                  setMemInstance('')
                  setMemVoice('')
                  setMemNotes('')
                })
              }}
            >
              <input aria-label="成员 ID" value={memId} onChange={(e) => setMemId(e.target.value)} placeholder="ID（如 dad）" style={{ width: 110 }} />
              <input aria-label="姓名" value={memName} onChange={(e) => setMemName(e.target.value)} placeholder="姓名" style={{ width: 120 }} />
              <select aria-label="角色" value={memRole} onChange={(e) => setMemRole(e.target.value as HouseholdMember['role'])}>
                <option value="parent">家长</option>
                <option value="adult">成人</option>
                <option value="child">儿童</option>
              </select>
              <input aria-label="常用称呼" className="grow" value={memAliases} onChange={(e) => setMemAliases(e.target.value)} placeholder="称呼别名（逗号分隔，如 爸爸,老公）" />
              <select aria-label="关联个人实例" value={memInstance} onChange={(e) => setMemInstance(e.target.value)}>
                <option value="">不关联微信实例</option>
                {weixinInstances.map((inst) => (
                  <option key={inst.id} value={inst.id}>{inst.displayName} ({inst.id})</option>
                ))}
              </select>
              <select aria-label="声纹槽位" value={memVoice} onChange={(e) => setMemVoice(e.target.value)}>
                <option value="">无声纹</option>
                <option value="A">声纹 A</option>
                <option value="B">声纹 B</option>
                <option value="C">声纹 C</option>
                <option value="D">声纹 D</option>
              </select>
              <input aria-label="成员备注" value={memNotes} onChange={(e) => setMemNotes(e.target.value)} placeholder="备注（如 6岁）" style={{ width: 120 }} />
              <button className="btn primary small" type="submit" disabled={busy || !memId.trim() || !memName.trim()}>
                <Plus size={16} />保存成员
              </button>
            </form>

            {data.members.map((m) => (
              <div className="hh-row" key={m.id}>
                <div className="hh-row-main">
                  <strong>{m.name}</strong>
                  <span className="ml-2 hh-tag">{roleLabels[m.role]}</span>
                  {m.instance_id && <span className="ml-2 hh-tag ok">微信实例：{m.instance_id}</span>}
                  {m.voice_id && <span className="ml-2 hh-tag quiet">声纹 {m.voice_id}</span>}
                  <div className="hh-meta">
                    <span>ID：{m.id}</span>
                    {m.aliases.length > 0 && <span>称呼：{m.aliases.join(' / ')}</span>}
                    {m.notes && <span>备注：{m.notes}</span>}
                  </div>
                </div>
                <button
                  className="btn secondary small"
                  onClick={() => {
                    setMemId(m.id)
                    setMemName(m.name)
                    setMemRole(m.role)
                    setMemAliases(m.aliases.join(','))
                    setMemInstance(m.instance_id ?? '')
                    setMemVoice(m.voice_id ?? '')
                    setMemNotes(m.notes)
                  }}
                >
                  编辑
                </button>
                <button
                  className="icon danger"
                  aria-label={'删除成员 ' + m.name}
                  disabled={busy}
                  onClick={() => run(() => householdApi.deleteMember(m.id))}
                >
                  <Trash2 size={16} />
                </button>
              </div>
            ))}
          </section>

          <section className="card panel">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
              <h2>本机标准 SuperAgent 实例（ovsa）</h2>
              <a className="btn secondary small" href="#guide">模型设置说明</a>
            </div>
            {!data.instances.length ? (
              <p>未检测到本机 ovsa 实例配置。</p>
            ) : (
              <div className="hh-grid">
                {data.instances.map((inst) => (
                  <div className="hh-card" key={inst.id}>
                    <div className="hh-card-head">
                      <strong>{inst.displayName}</strong>
                      <span className="hh-tag ok">{inst.channel || 'standard'}</span>
                    </div>
                    <div className="hh-meta">
                      <span>实例：{inst.id}</span>
                      {inst.runtimeSource === 'config' && <span>仅显示配置值</span>}
                      <span>运行时：{inst.runtime || '未知'}</span>
                      {(inst.model || inst.runtimeSource) && <span className="wrap-anywhere">模型：{inst.model || '未知'}</span>}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>
      ) : (
        <section className="card panel">
          {!data.relays.length ? (
            <div className="hh-empty">
              <p>暂无传话记录。试着在微信里对个人助手说“帮我在客厅播报，大家吃饭啦”。也可以在客厅说“麦克，告诉妈妈今晚不用做饭了”，5 秒内可喊取消。</p>
            </div>
          ) : (
            <div>
              {data.relays.map((r) => {
                const st = relayStatusInfo[r.status] ?? { label: r.status, cls: 'quiet' }
                return (
                  <div className="hh-row" key={r.id}>
                    <div className="hh-row-main">
                      <strong>{r.sender_name} → {r.recipient_name}：{r.message}</strong>
                      <div className="hh-meta">
                        <span className={'hh-tag ' + st.cls}>{st.label}</span>
                        <span>{fmtTime(r.created_at)}</span>
                        {r.detail && <span>{r.detail}</span>}
                      </div>
                    </div>
                    {r.status === 'pending' && (
                      <button
                        className="btn secondary small"
                        disabled={busy}
                        onClick={() => run(() => householdApi.cancelRelay(r.id))}
                      >
                        <XCircle size={15} />立即取消
                      </button>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </section>
      )}
    </>
  )
}
