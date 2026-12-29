import { useEffect, useMemo, useRef, useState } from 'react'
import {
  BellRing,
  CalendarClock,
  CalendarDays,
  CalendarOff,
  PauseCircle,
  Pencil,
  PlayCircle,
  Plus,
  Radio,
  Sparkles,
  Square,
  Trash2,
  Volume2,
} from 'lucide-react'
import {
  householdApi,
  type CourseBreak,
  type CourseDayOverride,
  type CourseEntry,
  type DailyCoursePlan,
  type HouseholdMember,
  type TimetableSnapshot,
} from './household-api'

const WEEKDAYS: [number, string][] = [
  [1, '周一'],
  [2, '周二'],
  [3, '周三'],
  [4, '周四'],
  [5, '周五'],
  [6, '周六'],
  [7, '周日'],
]

const OVERRIDE_KIND_LABELS: Record<CourseDayOverride['kind'], string> = {
  note: '临时叮嘱 / 穿搭带物',
  use_weekday: '调休按某天课表',
  skip_all: '当天全部停播',
  skip_school: '当天仅停校内课',
  skip_extracurricular: '当天仅停兴趣班',
}

function calendarBadge(plan: DailyCoursePlan): { text: string; cls: string } {
  const { kind, holiday_name } = plan.calendar
  if (kind === 'statutory_holiday') return { text: `法定节假日 · ${holiday_name}`, cls: 'quiet' }
  if (kind === 'adjusted_workday') return { text: `法定调休上课日 · ${holiday_name}`, cls: 'warn' }
  if (kind === 'weekend') return { text: '周末', cls: 'quiet' }
  return { text: '工作日', cls: 'ok' }
}

function ResumeCourseForm({ item, member, busy, save }: {
  item: CourseBreak
  member: string
  busy: boolean
  save: (date: string) => void
}) {
  const [date, setDate] = useState('')
  const firstDay = new Date(item.start_date)
  firstDay.setUTCDate(firstDay.getUTCDate() + 1)
  return (
    <form className="hh-form mt-2" onSubmit={e => { e.preventDefault(); save(date) }}>
      <input
        type="date"
        aria-label={`${item.title}复课日期 · ${member}`}
        min={firstDay.toISOString().slice(0, 10)}
        value={date}
        required
        disabled={busy}
        onChange={e => setDate(e.target.value)}
      />
      <button type="submit" className="btn secondary small" aria-label={`设置复课日期 · ${member}`}
        disabled={busy || !date || date <= item.start_date}>
        设置复课日期
      </button>
    </form>
  )
}

function PreviewCard({
  label,
  dateKey,
  plan,
  previewingKey,
  previewPhase,
  announcingKey,
  onPreview,
  onAnnounce,
}: {
  label: string
  dateKey: string
  plan: DailyCoursePlan
  previewingKey: string | null
  previewPhase: 'idle' | 'loading' | 'playing'
  announcingKey: string | null
  onPreview: (key: string, date: string) => void
  onAnnounce: (key: string, date: string) => void
}) {
  const badge = calendarBadge(plan)
  const isActive = previewingKey === dateKey
  const isLoading = isActive && previewPhase === 'loading'
  const isAnnouncing = announcingKey === dateKey
  const hasText = Boolean(plan.announcement_text)
  return (
    <div className="tt-preview-card">
      <div className="tt-preview-head">
        <div>
          <strong>{label}</strong>
          <span className="tt-preview-date">
            {plan.date} {plan.calendar.weekday_zh}
          </span>
        </div>
        <span className={`hh-tag ${badge.cls}`}>{badge.text}</span>
      </div>
      <div className="tt-preview-time">
        <CalendarClock size={14} />
        {plan.should_announce ? (
          <span>预计 {plan.broadcast_time} 客厅音箱播报</span>
        ) : (
          <span>{plan.blocked_reason || '当日静默不播报'}</span>
        )}
      </div>
      <p className={'tt-preview-body' + (hasText ? '' : ' muted')}>
        {plan.announcement_text || '暂无需要播报的校内课、兴趣班或特别提醒。'}
      </p>
      {hasText && (
        <div className="tt-preview-actions">
          <button
            type="button"
            className="btn secondary small"
            aria-label={isActive ? `停止试听${label}` : `本机试听${label}`}
            onClick={() => onPreview(dateKey, plan.date)}
          >
            {isActive ? <Square size={14} /> : <Volume2 size={14} />}
            {isLoading ? '合成中…' : isActive ? '停止试听' : '本机试听'}
          </button>
          <button
            type="button"
            className="btn secondary small"
            aria-label={`音箱播报${label}`}
            disabled={isAnnouncing}
            onClick={() => onAnnounce(dateKey, plan.date)}
          >
            <Radio size={14} />
            {isAnnouncing ? '发送中…' : '音箱播报'}
          </button>
        </div>
      )}
    </div>
  )
}

export function TimetablePanel({
  timetable,
  members,
  busy,
  run,
  removeItem,
}: {
  timetable: TimetableSnapshot
  members: HouseholdMember[]
  busy: boolean
  run: (action: () => Promise<unknown>) => Promise<void>
  removeItem: (source: string | undefined, label: string, action: () => Promise<unknown>) => void
}) {
  const settings = timetable.settings
  const defaultChild = useMemo(() => {
    if (settings.default_member_id) return settings.default_member_id
    return members.find((m) => m.role === 'child')?.id || members[0]?.id || ''
  }, [members, settings.default_member_id])

  const [weekdayTime, setWeekdayTime] = useState(settings.weekday_time || '07:40')
  const [weekendTime, setWeekendTime] = useState(settings.weekend_time || '08:30')
  useEffect(() => {
    setWeekdayTime(settings.weekday_time || '07:40')
    setWeekendTime(settings.weekend_time || '08:30')
  }, [settings.weekday_time, settings.weekend_time])

  // Course form state
  const [editingId, setEditingId] = useState<number | null>(null)
  const [courseMember, setCourseMember] = useState(defaultChild)
  const [weekday, setWeekday] = useState<number>(1)
  const [category, setCategory] = useState<'school' | 'extracurricular'>('school')
  const [courseName, setCourseName] = useState('')
  const [timeSlot, setTimeSlot] = useState('')
  const [reminderNote, setReminderNote] = useState('')
  const [location, setLocation] = useState('')

  useEffect(() => {
    if (!courseMember && defaultChild) setCourseMember(defaultChild)
  }, [courseMember, defaultChild])

  // Break form state
  const [breakTitle, setBreakTitle] = useState('')
  const [breakStart, setBreakStart] = useState('')
  const [breakEnd, setBreakEnd] = useState('')
  const [breakPauseSchool, setBreakPauseSchool] = useState(true)
  const [breakPauseExtra, setBreakPauseExtra] = useState(false)

  // Single-day override form state
  const [ovDate, setOvDate] = useState(timetable.tomorrow.date)
  const [ovKind, setOvKind] = useState<CourseDayOverride['kind']>('note')
  const [ovNote, setOvNote] = useState('')
  const [ovUseWeekday, setOvUseWeekday] = useState<number>(1)

  // Local browser audio preview & manual speaker test state
  const [previewingKey, setPreviewingKey] = useState<string | null>(null)
  const [previewPhase, setPreviewPhase] = useState<'idle' | 'loading' | 'playing'>('idle')
  const [announcingKey, setAnnouncingKey] = useState<string | null>(null)
  const [audioNotice, setAudioNotice] = useState('')
  const [audioError, setAudioError] = useState('')
  const previewAbortRef = useRef<AbortController | null>(null)

  function stopPreview() {
    previewAbortRef.current?.abort()
    previewAbortRef.current = null
    setPreviewingKey(null)
    setPreviewPhase('idle')
  }

  useEffect(() => () => stopPreview(), [])

  async function handlePreview(key: string, targetDate: string) {
    if (previewingKey === key) {
      stopPreview()
      return
    }
    stopPreview()
    setAudioError('')
    setAudioNotice('')
    setPreviewingKey(key)
    setPreviewPhase('loading')
    const controller = new AbortController()
    const { signal } = controller
    previewAbortRef.current = controller
    const timer = window.setTimeout(() => {
      stopPreview()
      setAudioError('试听准备超时，请重试。')
    }, 30000)
    signal.addEventListener('abort', () => clearTimeout(timer))
    try {
      // Create and resume AudioContext synchronously inside the click gesture (works under strict CSP without blob: URLs).
      const context = new AudioContext()
      signal.addEventListener('abort', () => void context.close())
      await context.resume()
      const res = await fetch('/api/household/timetable/preview-audio', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: targetDate }),
        cache: 'no-store',
        redirect: 'error',
        signal,
      })
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}))
        throw new Error(typeof errData?.error === 'string' ? errData.error : '试听合成失败，请稍后重试。')
      }
      const buffer = await context.decodeAudioData(await res.arrayBuffer())
      if (signal.aborted) return
      clearTimeout(timer)
      const source = context.createBufferSource()
      source.buffer = buffer
      source.connect(context.destination)
      source.onended = () => { if (!signal.aborted) stopPreview() }
      source.start()
      setPreviewPhase('playing')
    } catch (err) {
      if (!signal.aborted) {
        stopPreview()
        setAudioError(err instanceof Error ? err.message : '试听失败，请检查浏览器的音频权限或稍后重试。')
      }
    }
  }

  async function handleAnnounce(key: string, targetDate: string) {
    if (announcingKey) return
    setAudioError('')
    setAudioNotice('')
    setAnnouncingKey(key)
    try {
      const res = await householdApi.announceTimetable(targetDate)
      const targetLabel = res.output === 'mac' ? 'Mac 音频输出' : '客厅音箱'
      setAudioNotice(`已发送到${targetLabel}测试播报（不影响明早定时播报）。`)
    } catch (err) {
      setAudioError(err instanceof Error ? err.message : '发送音箱播报失败，请检查音箱状态。')
    } finally {
      setAnnouncingKey(null)
    }
  }

  const memberNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const m of members) map.set(m.id, m.name)
    return map
  }, [members])

  function memberName(id: string) {
    return id ? memberNameById.get(id) ?? id : '全家'
  }

  const coursesByDay = useMemo(() => {
    const grouped = new Map<number, CourseEntry[]>()
    for (const [d] of WEEKDAYS) grouped.set(d, [])
    for (const c of timetable.courses) {
      const arr = grouped.get(c.weekday)
      if (arr) arr.push(c)
    }
    return grouped
  }, [timetable.courses])

  function startEdit(course: CourseEntry) {
    setEditingId(course.id)
    setCourseMember(course.member_id)
    setWeekday(course.weekday)
    setCategory(course.category)
    setCourseName(course.name)
    setTimeSlot(course.time_slot)
    setReminderNote(course.reminder_note)
    setLocation(course.location)
  }

  function clearEdit() {
    setEditingId(null)
    setCourseName('')
    setTimeSlot('')
    setReminderNote('')
    setLocation('')
  }

  return (
    <div className="flex flex-col gap-4">
      {/* 1. Settings & Today/Tomorrow Broadcast Preview */}
      <section className="card panel" aria-label="每日课表播报设置与预览">
        <div className="tt-top-bar">
          <div>
            <h2 className="flex items-center gap-2">
              <BellRing size={20} />
              每日客厅音箱播报
            </h2>
            <p className="tt-subcopy">
              仅通过客厅音箱播报（避开夜间免打扰，访客模式自动静默）；法定节假日与寒暑假自动停校内课，兴趣班默认照常。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className={'hh-guest-pill' + (settings.enabled ? '' : ' on')}
              disabled={busy}
              onClick={() => void run(() => householdApi.updateTimetableSettings({ enabled: !settings.enabled }))}
            >
              {settings.enabled ? '每日播报：开启' : '每日播报：已关闭'}
            </button>
            <button
              type="button"
              className="btn secondary small"
              disabled={busy || !settings.enabled}
              onClick={() => void run(() => householdApi.updateTimetableSettings({ paused: !settings.paused }))}
            >
              {settings.paused ? <PlayCircle size={15} /> : <PauseCircle size={15} />}
              {settings.paused ? '恢复播报' : '一键暂停'}
            </button>
          </div>
        </div>

        <form
          className="hh-form mt-3"
          onSubmit={(e) => {
            e.preventDefault()
            void run(() =>
              householdApi.updateTimetableSettings({
                weekday_time: weekdayTime,
                weekend_time: weekendTime,
              })
            )
          }}
        >
          <label className="tt-time-field">
            <span>工作日 / 调休日</span>
            <input
              aria-label="工作日播报时间"
              type="time"
              value={weekdayTime}
              onChange={(e) => setWeekdayTime(e.target.value)}
            />
          </label>
          <label className="tt-time-field">
            <span>周末 / 假期兴趣班</span>
            <input
              aria-label="周末播报时间"
              type="time"
              value={weekendTime}
              onChange={(e) => setWeekendTime(e.target.value)}
            />
          </label>
          <button className="btn secondary small" type="submit" disabled={busy}>
            保存播报时间
          </button>
          {settings.last_announced_date && (
            <span className="tt-last-note">最近已播报：{settings.last_announced_date}</span>
          )}
        </form>

        <div className="tt-preview-grid">
          <PreviewCard
            label="今日播报预览"
            dateKey="today"
            plan={timetable.today}
            previewingKey={previewingKey}
            previewPhase={previewPhase}
            announcingKey={announcingKey}
            onPreview={(k, d) => void handlePreview(k, d)}
            onAnnounce={(k, d) => void handleAnnounce(k, d)}
          />
          <PreviewCard
            label="明日播报预览"
            dateKey="tomorrow"
            plan={timetable.tomorrow}
            previewingKey={previewingKey}
            previewPhase={previewPhase}
            announcingKey={announcingKey}
            onPreview={(k, d) => void handlePreview(k, d)}
            onAnnounce={(k, d) => void handleAnnounce(k, d)}
          />
        </div>
        {audioNotice && <p className="hint mt-3" role="status">{audioNotice}</p>}
        {audioError && <p className="warnline mt-3" role="alert">{audioError}</p>}
      </section>

      {/* 2. Weekly Timetable Grid + Add/Edit Form */}
      <section className="card panel" aria-label="周一至周日课程表">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2 className="flex items-center gap-2">
            <CalendarDays size={20} />
            校内课程与兴趣班
          </h2>
          <span className="tt-subcopy">
            也可以直接在微信把课程表拍照发给助手一键识别录入，或语音说“周三体育课带跳绳”。
          </span>
        </div>

        <form
          className="hh-form"
          onSubmit={(e) => {
            e.preventDefault()
            if (!courseName.trim()) return
            void run(async () => {
              await householdApi.saveCourse({
                course_id: editingId ?? undefined,
                member: courseMember || undefined,
                weekday,
                category,
                name: courseName.trim(),
                time_slot: timeSlot.trim(),
                reminder_note: reminderNote.trim(),
                location: location.trim(),
              })
              clearEdit()
            })
          }}
        >
          {members.length > 0 && (
            <select
              aria-label="上课成员"
              value={courseMember}
              onChange={(e) => setCourseMember(e.target.value)}
            >
              {members.map((m) => (
                <option key={m.id} value={m.id}>{m.name}</option>
              ))}
            </select>
          )}
          <select
            aria-label="上课星期"
            value={weekday}
            onChange={(e) => setWeekday(Number(e.target.value))}
          >
            {WEEKDAYS.map(([val, label]) => (
              <option key={val} value={val}>{label}</option>
            ))}
          </select>
          <select
            aria-label="课程类型"
            value={category}
            onChange={(e) => setCategory(e.target.value as 'school' | 'extracurricular')}
          >
            <option value="school">校内课</option>
            <option value="extracurricular">兴趣班</option>
          </select>
          <input
            aria-label="课程名称"
            className="grow"
            value={courseName}
            onChange={(e) => setCourseName(e.target.value)}
            placeholder="课程名，如 体育、美术、钢琴课…"
          />
          <input
            aria-label="上课时段"
            value={timeSlot}
            onChange={(e) => setTimeSlot(e.target.value)}
            placeholder="时段/节次（可选，如 16:30-17:30）"
            style={{ width: 170 }}
          />
          <input
            aria-label="随课提醒"
            className="grow"
            value={reminderNote}
            onChange={(e) => setReminderNote(e.target.value)}
            placeholder="随课物品/穿搭提醒（如 穿运动鞋带跳绳）"
          />
          <input
            aria-label="上课地点"
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            placeholder="地点（可选）"
            style={{ width: 130 }}
          />
          <button className="btn primary small" type="submit" disabled={busy || !courseName.trim()}>
            <Plus size={16} />
            {editingId ? '保存修改' : '添加课程'}
          </button>
          {editingId && (
            <button className="btn secondary small" type="button" onClick={clearEdit}>
              取消编辑
            </button>
          )}
        </form>

        <div className="tt-week-grid">
          {WEEKDAYS.map(([wd, label]) => {
            const entries = coursesByDay.get(wd) ?? []
            const isWeekend = wd >= 6
            return (
              <div className={'tt-day-card' + (isWeekend ? ' weekend' : '')} key={wd}>
                <div className="tt-day-head">
                  <strong>{label}</strong>
                  <span className="tt-day-count">{entries.length} 门</span>
                </div>
                {entries.length === 0 ? (
                  <p className="tt-day-empty">{isWeekend ? '暂无兴趣班' : '暂无课程'}</p>
                ) : (
                  <div className="flex flex-col gap-2">
                    {entries.map((c) => (
                      <div className="tt-course-item" key={c.id}>
                        <div className="tt-course-top">
                          <span className={`hh-tag ${c.category === 'school' ? 'ok' : 'warn'}`}>
                            {c.category === 'school' ? '校内' : '兴趣班'}
                          </span>
                          <strong className="tt-course-name">{c.name}</strong>
                          {c.time_slot && <span className="tt-course-time">{c.time_slot}</span>}
                        </div>
                        {(c.reminder_note || c.location || members.length > 1) && (
                          <div className="tt-course-meta">
                            {c.reminder_note && (
                              <span className="tt-reminder-pill">
                                <Sparkles size={12} />
                                {c.reminder_note}
                              </span>
                            )}
                            {c.location && <span>地点：{c.location}</span>}
                            {members.length > 1 && (
                              <span>{memberNameById.get(c.member_id) ?? c.member_id}</span>
                            )}
                          </div>
                        )}
                        <div className="tt-course-actions">
                          <button
                            type="button"
                            className="icon"
                            aria-label={`编辑课程 ${c.weekday_zh}${c.name}`}
                            disabled={busy}
                            onClick={() => startEdit(c)}
                          >
                            <Pencil size={14} />
                          </button>
                          <button
                            type="button"
                            className="icon"
                            aria-label={`删除课程 ${c.weekday_zh}${c.name}`}
                            disabled={busy}
                            onClick={() => void run(() => householdApi.deleteCourse(c.id))}
                          >
                            <Trash2 size={14} />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      </section>

      {/* 3. Vacation Breaks & Single-Day Overrides */}
      <div className="tt-two-col">
        <section className="card panel" aria-label="寒暑假与停课区间">
          <h2 className="flex items-center gap-2 mb-3">
            <CalendarOff size={20} />
            寒暑假 / 停课区间
          </h2>
          <form
            className="hh-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (!breakTitle.trim() || !breakStart || !breakEnd) return
              void run(async () => {
                await householdApi.addCourseBreak({
                  title: breakTitle.trim(),
                  start_date: breakStart,
                  end_date: breakEnd,
                  pause_school: breakPauseSchool,
                  pause_extracurricular: breakPauseExtra,
                })
                setBreakTitle('')
                setBreakStart('')
                setBreakEnd('')
                setBreakPauseSchool(true)
                setBreakPauseExtra(false)
              })
            }}
          >
            <input
              aria-label="假期名称"
              className="grow"
              value={breakTitle}
              onChange={(e) => setBreakTitle(e.target.value)}
              placeholder="如 2027寒假、暑假"
            />
            <input
              aria-label="假期开始日期"
              type="date"
              value={breakStart}
              onChange={(e) => setBreakStart(e.target.value)}
            />
            <input
              aria-label="假期结束日期"
              type="date"
              value={breakEnd}
              onChange={(e) => setBreakEnd(e.target.value)}
            />
            <label className="tt-check">
              <input
                type="checkbox"
                checked={breakPauseSchool}
                onChange={(e) => setBreakPauseSchool(e.target.checked)}
              />
              停校内课
            </label>
            <label className="tt-check">
              <input
                type="checkbox"
                checked={breakPauseExtra}
                onChange={(e) => setBreakPauseExtra(e.target.checked)}
              />
              同时停兴趣班
            </label>
            <button
              className="btn primary small"
              type="submit"
              disabled={busy || !breakTitle.trim() || !breakStart || !breakEnd}
            >
              <Plus size={16} />添加假期
            </button>
          </form>

          {timetable.breaks.length === 0 ? (
            <p className="hh-empty">尚未设置寒暑假区间；国家法定节假日已内置离线自动识别。</p>
          ) : (
            <div>
              {timetable.breaks.map((b) => (
                <div className="hh-row" key={b.id}>
                  <div className="hh-row-main">
                    <strong>{b.title}</strong>
                    <span className="hh-tag ml-1">{memberName(b.member_id)}</span>
                    <div className="hh-meta">
                      <span>{b.end_date ? `${b.start_date} 至 ${b.end_date}` : `${b.start_date} 起，复课日期待通知`}</span>
                      {b.source === 'school_notice' && <span className="hh-tag">学校通知同步</span>}
                      {b.pause_school && <span className="hh-tag quiet">停校内课</span>}
                      <span className={`hh-tag ${b.pause_extracurricular ? 'warn' : 'ok'}`}>
                        {b.pause_extracurricular ? '同停兴趣班' : '兴趣班照常'}
                      </span>
                    </div>
                    {!b.end_date && (
                      <>
                        <p className="tt-subcopy">校内课将持续暂停。收到复课通知后，请选择恢复上课的第一天。</p>
                        <ResumeCourseForm
                          item={b}
                          member={memberName(b.member_id)}
                          busy={busy}
                          save={date => void run(() => householdApi.resumeCourseBreak(b.id, date))}
                        />
                      </>
                    )}
                  </div>
                  <button
                    type="button"
                    className="icon"
                    aria-label={`删除假期 ${b.title} · ${memberName(b.member_id)}`}
                    disabled={busy}
                    onClick={() => removeItem(b.source, `${memberName(b.member_id)} · ${b.start_date} 起 · ${b.title}`,
                      () => householdApi.deleteCourseBreak(b.id))}
                  >
                    <Trash2 size={15} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="card panel" aria-label="单日特殊提醒与调休覆盖">
          <h2 className="flex items-center gap-2 mb-3">
            <Sparkles size={20} />
            单日特别提醒 / 调休覆盖
          </h2>
          <form
            className="hh-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (!ovDate) return
              if (ovKind === 'note' && !ovNote.trim()) return
              void run(async () => {
                await householdApi.addCourseOverride({
                  target_date: ovDate,
                  kind: ovKind,
                  extra_note: ovNote.trim(),
                  use_weekday: ovKind === 'use_weekday' ? ovUseWeekday : null,
                })
                setOvNote('')
              })
            }}
          >
            <input
              aria-label="特别提醒日期"
              type="date"
              value={ovDate}
              onChange={(e) => setOvDate(e.target.value)}
            />
            <select
              aria-label="单日安排类型"
              value={ovKind}
              onChange={(e) => setOvKind(e.target.value as CourseDayOverride['kind'])}
            >
              {Object.entries(OVERRIDE_KIND_LABELS).map(([k, v]) => (
                <option key={k} value={k}>{v}</option>
              ))}
            </select>
            {ovKind === 'use_weekday' && (
              <select
                aria-label="调休按星期几课表"
                value={ovUseWeekday}
                onChange={(e) => setOvUseWeekday(Number(e.target.value))}
              >
                {WEEKDAYS.slice(0, 5).map(([val, label]) => (
                  <option key={val} value={val}>按{label}课表</option>
                ))}
              </select>
            )}
            <input
              aria-label="单日提醒内容"
              className="grow"
              value={ovNote}
              onChange={(e) => setOvNote(e.target.value)}
              placeholder={ovKind === 'note' ? '如 今天穿校服带水彩笔、秋游带午餐' : '可选附带叮嘱'}
            />
            <button
              className="btn primary small"
              type="submit"
              disabled={busy || !ovDate || (ovKind === 'note' && !ovNote.trim())}
            >
              <Plus size={16} />添加安排
            </button>
          </form>

          {timetable.overrides.length === 0 ? (
            <p className="hh-empty">暂无单日特殊叮嘱或调休覆盖；法定调休上课日默认会主动提醒今天调休上课。</p>
          ) : (
            <div>
              {timetable.overrides.map((ov) => (
                <div className="hh-row" key={ov.id}>
                  <div className="hh-row-main">
                    <strong>{ov.target_date}</strong>{' '}
                    <span className="hh-tag">{memberName(ov.member_id)}</span>{' '}
                    <span className="hh-tag">{OVERRIDE_KIND_LABELS[ov.kind] || ov.kind}</span>
                    {ov.source === 'school_notice' && <span className="hh-tag ml-1">学校通知同步</span>}
                    {ov.use_weekday_zh && (
                      <span className="hh-tag ok ml-1">按{ov.use_weekday_zh}课表</span>
                    )}
                    {ov.extra_note && <div className="hh-meta">{ov.extra_note}</div>}
                  </div>
                  <button
                    type="button"
                    className="icon"
                    aria-label={`删除单日安排 ${ov.target_date} · ${memberName(ov.member_id)}`}
                    disabled={busy}
                    onClick={() => removeItem(ov.source, `${memberName(ov.member_id)} · ${ov.target_date} · ${ov.extra_note || OVERRIDE_KIND_LABELS[ov.kind]}`,
                      () => householdApi.deleteCourseOverride(ov.id))}
                  >
                    <Trash2 size={15} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
