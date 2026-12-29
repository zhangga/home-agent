export type HouseholdState = {
  guest_mode: boolean
  quiet_hours_start: string
  quiet_hours_end: string
  in_quiet_hours: boolean
  now: string
}

export type HouseholdMember = {
  id: string
  name: string
  aliases: string[]
  role: 'parent' | 'adult' | 'child'
  instance_id: string | null
  voice_id: string | null
  notes: string
  created_at: string
  updated_at: string
}

export type ItemLocation = {
  id: number
  item_name: string
  aliases: string[]
  location: string
  note: string
  updated_by: string
  source: string
  updated_at: string
}

export type ScheduleItem = {
  id: number
  title: string
  kind: 'event' | 'reminder' | 'todo'
  due_at: string | null
  recurrence: 'none' | 'daily' | 'weekly' | 'monthly' | 'weekdays' | 'weekends' | 'custom'
  recurrence_rule: string
  target_member_id: string | null
  channel: 'none' | 'auto' | 'weixin' | 'room'
  status: 'active' | 'done' | 'cancelled'
  next_notify_at: string | null
  last_notified_at: string | null
  notes: string
  created_by: string
  source: string
  created_at: string
  updated_at: string
}

export type SharedListItem = {
  id: number
  list_name: string
  content: string
  quantity: string
  checked: boolean
  added_by: string
  checked_by: string
  source?: string
  created_at: string
  updated_at: string
}

export type FamilyNote = {
  id: string
  revision: string
  category: 'general' | 'study' | 'dictation'
  title: string
  content: string
  note_date: string
  added_by: string
  source: string
  created_at: string
}

export type RelayMessage = {
  id: string
  sender_id: string
  sender_name: string
  recipient_id: string | null
  recipient_name: string
  message: string
  channel: 'weixin' | 'room'
  fallback_to_room: boolean
  status: string
  send_after: string
  detail: string
  created_at: string
  updated_at: string
}

export type AgentRuntime = {
  runtime: string
  model: string
  runtimeSource?: 'live' | 'config' | 'unknown'
}

export type OvsaInstance = AgentRuntime & {
  id: string
  displayName: string
  channel: string
}

export type TimetableSettings = {
  enabled: boolean
  paused: boolean
  weekday_time: string
  weekend_time: string
  default_member_id: string
  last_announced_date: string
  last_announced_text: string
}

export type CourseEntry = {
  id: number
  member_id: string
  weekday: number
  weekday_zh: string
  category: 'school' | 'extracurricular'
  name: string
  time_slot: string
  sort_order: number
  reminder_note: string
  location: string
  enabled: boolean
  created_at: string
  updated_at: string
}

export type CourseBreak = {
  id: number
  member_id: string
  source?: string
  title: string
  start_date: string
  end_date: string
  pause_school: boolean
  pause_extracurricular: boolean
  created_at: string
  updated_at: string
}

export type CourseDayOverride = {
  id: number
  member_id: string
  source?: string
  target_date: string
  kind: 'note' | 'skip_all' | 'skip_school' | 'skip_extracurricular' | 'use_weekday'
  extra_note: string
  use_weekday: number | null
  use_weekday_zh: string
  created_at: string
  updated_at: string
}

export type DailyCoursePlan = {
  date: string
  calendar: {
    date: string
    weekday: number
    weekday_zh: string
    kind: 'workday' | 'weekend' | 'statutory_holiday' | 'adjusted_workday'
    holiday_name: string
    is_school_day: boolean
  }
  broadcast_time: string
  should_announce: boolean
  blocked_reason: string
  announcement_text: string
}

export type TimetableSnapshot = {
  settings: TimetableSettings
  courses: CourseEntry[]
  breaks: CourseBreak[]
  overrides: CourseDayOverride[]
  today: DailyCoursePlan
  tomorrow: DailyCoursePlan
}

export type BriefingSettings = {
  city: string
  morning_enabled: boolean
  morning_include_weather: boolean
  morning_include_courses: boolean
  morning_include_schedules: boolean
  morning_include_lists: boolean
  morning_every_day: boolean
  morning_last_sent_date: string
  morning_last_sent_text: string
  bedtime_enabled: boolean
  bedtime_time: string
  bedtime_include_courses: boolean
  bedtime_include_schedules: boolean
  bedtime_include_lists: boolean
  bedtime_include_weather: boolean
  bedtime_only_incremental: boolean
  bedtime_target_members: string[]
  bedtime_last_sent_date: string
  bedtime_last_sent_text: string
}

export type DayWeatherInfo = {
  date: string
  city: string
  weather_code: number
  condition: string
  temp_min: number
  temp_max: number
  precip_prob: number
  wind_max_kmh: number | null
  wind_max_level: number | null
  current_wind_kmh: number | null
  current_wind_level: number | null
  current_temp: number | null
  will_rain: boolean
  will_snow: boolean
  clothing_tip: string
  extra_tips: string[]
  spoken_summary: string
  compact_summary: string
  is_notable: boolean
  notable_note: string
}

export type MorningBriefingPlan = {
  date: string
  calendar: DailyCoursePlan['calendar']
  settings: BriefingSettings
  broadcast_time: string
  should_announce: boolean
  blocked_reason: string
  spoken_text: string
  weixin_text: string
  weather: DayWeatherInfo | null
  has_courses: boolean
  has_schedules: boolean
  has_lists: boolean
  list_count: number
}

export type BedtimeSummaryPlan = {
  date: string
  calendar: DailyCoursePlan['calendar']
  settings: BriefingSettings
  send_time: string
  has_incremental: boolean
  should_send: boolean
  blocked_reason: string
  weixin_text: string
  spoken_text: string
  weather: DayWeatherInfo | null
  weather_alert: string
  has_courses: boolean
  has_schedules: boolean
  has_lists: boolean
  list_count: number
  recipients: { id: string; name: string; instance_id: string | null; role: string }[]
}

export type BriefingsSnapshot = {
  settings: BriefingSettings
  morning_today: MorningBriefingPlan
  morning_tomorrow: MorningBriefingPlan
  bedtime_tonight: BedtimeSummaryPlan
}

export type AutoCaptureRecord = {
  id: string
  batch_id: string
  kind: 'list_item' | 'item_location' | 'schedule' | 'soft_memory'
  status: 'applied' | 'pending' | 'unconfirmed' | 'reverted' | 'dismissed'
  title: string
  summary: string
  reason: string
  speaker: string
  target_table: string
  target_id: string
  payload: Record<string, unknown>
  previous: Record<string, unknown>
  created_at: string
  updated_at: string
}

export type AutoCaptureSnapshot = {
  enabled: boolean
  config: Required<AgentRuntime> & {
    enabled: boolean
    idle_flush_s: number
    max_interval_s: number
    min_utterances: number
    supported: boolean
  }
  guestMode: boolean
  paused: boolean
  buffered: number
  flushing: boolean
  batchesRun: number
  utterancesProcessed: number
  lastFlushAt: string | null
  lastFlushSummary: string
  lastError: string
  ovConnected: boolean | null
  pendingCount: number
  todayAppliedCount: number
  activeAppliedCount: number
  unconfirmedCount?: number
  records: AutoCaptureRecord[]
}

export type Pickup = {
  id: number
  code?: string
  created_at: string
  deadline: string
  overdue: boolean
}

export type Pickups = {
  count: number
  groups: { station: string; pickups: Pickup[] }[]
}

export type MedicineBatch = {
  batch_id: number
  item_id: number
  item_name: string
  location: string
  specification: string
  expires_on: string
}

export type HouseholdSnapshot = {
  state: HouseholdState
  members: HouseholdMember[]
  items: ItemLocation[]
  medicine_batches: MedicineBatch[]
  pickups: Pickups
  schedules: ScheduleItem[]
  lists: Record<string, SharedListItem[]>
  relays: RelayMessage[]
  instances: OvsaInstance[]
  auto_capture_summary?: {
    pending_count: number
    today_applied_count: number
    active_applied_count: number
  }
  timetable: TimetableSnapshot
  briefings: BriefingsSnapshot
}

async function call<T>(path: string, method: 'GET' | 'POST' | 'PUT' | 'DELETE' = 'GET', body?: unknown): Promise<T> {
  const hasBody = method === 'POST' || method === 'PUT'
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

export const householdApi = {
  snapshot: () => call<HouseholdSnapshot>('/api/household'),
  registerPickup: (entry: { station: string; code: string; deadline: string; new_delivery?: boolean }) =>
    call<{ entries: { status: 'new' | 'updated' | 'unchanged' | 'collected' }[] }>('/api/household/intake', 'POST', {
      action: 'save', confirmed: true, entries: [{ kind: 'pickup', ...entry }],
    }),
  revealPickups: (station: string) =>
    call<Pickups>('/api/household/pickups', 'POST', { action: 'list', station, include_codes: true }),
  closePickups: (action: 'collect' | 'delete', pickup_ids: number[]) =>
    call<{ count: number; remaining: number }>('/api/household/pickups', 'POST', { action, pickup_ids }),
  deleteMedicine: (batch_id: number) =>
    call<{ deleted: boolean }>('/api/household/medicines', 'POST', { action: 'delete', batch_id }),
  findNotes: ({ category, query, limit, offset }: {
    category: FamilyNote['category'] | ''
    query: string
    limit: number
    offset: number
  }) => {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (category) params.set('category', category)
    if (query) params.set('query', query)
    return call<{ notes: FamilyNote[]; has_more: boolean }>(`/api/household/notes?${params}`)
  },
  deleteNote: ({ id, revision }: Pick<FamilyNote, 'id' | 'revision'>) =>
    call<{ deleted: boolean }>(`/api/household/notes/${encodeURIComponent(id)}?revision=${encodeURIComponent(revision)}`, 'DELETE'),
  setGuestMode: (enabled: boolean) => call<HouseholdState>('/api/household/guest-mode', 'POST', { enabled }),
  upsertMember: (payload: {
    id: string
    name: string
    role: 'parent' | 'adult' | 'child'
    aliases: string[]
    instance_id: string | null
    voice_id: string | null
    notes: string
  }) => call<HouseholdMember>('/api/household/members', 'POST', payload),
  deleteMember: (id: string) => call<{ deleted: boolean }>(`/api/household/members/${encodeURIComponent(id)}`, 'DELETE'),
  setItem: (payload: { item_name: string; location: string; aliases?: string[]; note?: string }) =>
    call<ItemLocation>('/api/household/items', 'POST', payload),
  deleteItem: (itemName: string) =>
    call<{ deleted: boolean }>(`/api/household/items/${encodeURIComponent(itemName)}`, 'DELETE'),
  upsertSchedule: (payload: {
    title: string
    kind: 'event' | 'reminder' | 'todo'
    due_at?: string | null
    recurrence?: string
    recurrence_rule?: string
    target_member?: string | null
    channel?: string
    notes?: string
  }) => call<ScheduleItem>('/api/household/schedules', 'POST', payload),
  updateScheduleStatus: (id: number, status: 'done' | 'cancelled' | 'active' | 'delete') =>
    call<ScheduleItem>(`/api/household/schedules/${id}/status`, 'POST', { status }),
  updateScheduleChannel: (id: number, channel: 'auto' | 'room' | 'weixin' | 'none') =>
    call<ScheduleItem>(`/api/household/schedules/${id}/channel`, 'POST', { channel }),
  addListItems: (list_name: string, items: { content: string; quantity?: string }[]) =>
    call<{ items: SharedListItem[] }>('/api/household/lists', 'POST', { list_name, items }),
  updateListItems: (payload: {
    action: 'check' | 'uncheck' | 'delete' | 'clear_checked'
    list_name?: string
    item_ids?: number[]
  }) => call<{ affected: number }>('/api/household/lists/update', 'POST', payload),
  cancelRelay: (id: string) =>
    call<RelayMessage>(`/api/household/relays/${encodeURIComponent(id)}/cancel`, 'POST', {}),
  updateTimetableSettings: (payload: {
    enabled?: boolean
    paused?: boolean
    weekday_time?: string
    weekend_time?: string
    default_member?: string
  }) => call<TimetableSettings>('/api/household/timetable/settings', 'PUT', payload),
  saveCourse: (payload: {
    course_id?: number
    member?: string
    weekday: number
    category: 'school' | 'extracurricular'
    name: string
    time_slot?: string
    reminder_note?: string
    location?: string
    enabled?: boolean
  }) => call<{ courses: CourseEntry[] }>('/api/household/timetable/courses', 'POST', payload),
  deleteCourse: (id: number) =>
    call<{ deleted: boolean }>(`/api/household/timetable/courses/${id}`, 'DELETE'),
  addCourseBreak: (payload: {
    title: string
    start_date: string
    end_date: string
    member?: string
    pause_school?: boolean
    pause_extracurricular?: boolean
  }) => call<CourseBreak>('/api/household/timetable/breaks', 'POST', payload),
  resumeCourseBreak: (id: number, resume_date: string) =>
    call<CourseBreak>(`/api/household/timetable/breaks/${id}/resume`, 'POST', { resume_date }),
  deleteCourseBreak: (id: number) =>
    call<{ deleted: boolean }>(`/api/household/timetable/breaks/${id}`, 'DELETE'),
  addCourseOverride: (payload: {
    target_date: string
    kind: CourseDayOverride['kind']
    extra_note?: string
    use_weekday?: number | null
    member?: string
  }) => call<CourseDayOverride>('/api/household/timetable/overrides', 'POST', payload),
  deleteCourseOverride: (id: number) =>
    call<{ deleted: boolean }>(`/api/household/timetable/overrides/${id}`, 'DELETE'),
  announceTimetable: (date: string) =>
    call<{ ok: boolean; output: string; text: string }>('/api/household/timetable/announce', 'POST', { date }),
  updateBriefingSettings: (payload: Partial<{
    city: string
    morning_enabled: boolean
    morning_include_weather: boolean
    morning_include_courses: boolean
    morning_include_schedules: boolean
    morning_include_lists: boolean
    morning_every_day: boolean
    bedtime_enabled: boolean
    bedtime_time: string
    bedtime_include_courses: boolean
    bedtime_include_schedules: boolean
    bedtime_include_lists: boolean
    bedtime_include_weather: boolean
    bedtime_only_incremental: boolean
    bedtime_target_members: string[]
  }>) => call<BriefingSettings>('/api/household/briefings/settings', 'PUT', payload),
  announceMorningBriefing: (date: string) =>
    call<{ ok: boolean; output: string; text: string }>('/api/household/briefings/morning/announce', 'POST', { date }),
  sendBedtimeSummaryNow: (date?: string) =>
    call<{ ok: boolean; sent: number; recipients: string[]; text: string; has_incremental: boolean }>(
      '/api/household/briefings/bedtime/send',
      'POST',
      { date: date ?? 'tomorrow', force: true },
    ),
  getAutoCapture: () => call<AutoCaptureSnapshot>('/api/auto-capture'),
  setAutoCapture: (enabled: boolean) => call<AutoCaptureSnapshot>('/api/auto-capture', 'PUT', { enabled }),
  flushAutoCapture: () =>
    call<{ ok: boolean; processed: number; applied: number; pending: number; message: string }>(
      '/api/auto-capture/flush',
      'POST',
      {},
    ),
  approveAutoCapture: (id: string) =>
    call<AutoCaptureRecord>(`/api/auto-capture/records/${encodeURIComponent(id)}/approve`, 'POST', {}),
  dismissAutoCapture: (id: string) =>
    call<AutoCaptureRecord>(`/api/auto-capture/records/${encodeURIComponent(id)}/dismiss`, 'POST', {}),
  revertAutoCapture: (id: string) =>
    call<AutoCaptureRecord & { ov_deleted?: boolean }>(
      `/api/auto-capture/records/${encodeURIComponent(id)}/revert`,
      'POST',
      {},
    ),
  clearAutoCapture: (scope: 'today' | 'all', disable = false) =>
    call<{ scope: string; reverted: number; dismissed: number; ov_failed: number; enabled: boolean }>(
      '/api/auto-capture/clear',
      'POST',
      { scope, disable },
    ),
}
