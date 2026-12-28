import { expect, test } from '@playwright/test'
import type { AutoCaptureSnapshot, HouseholdSnapshot } from '../src/household-api'

const liveConfig: AutoCaptureSnapshot['config'] = {
  enabled: true, idle_flush_s: 90, max_interval_s: 300, min_utterances: 3,
  runtime: 'codex', model: 'example-codex-model', runtimeSource: 'live', supported: true,
}

test('自动收录跟随麦克热切换，只有实时模型受支持时才能整理', async ({ page }) => {
  let config = liveConfig
  await page.route('**/api/auto-capture', route => {
    expect(route.request().method()).toBe('GET')
    return route.fulfill({ json: { enabled: true, config, buffered: 3, records: [] } })
  })
  await page.clock.install()
  await page.goto('/#auto-capture')
  const control = page.getByRole('region', { name: '免唤醒自动收录控制' })
  const flush = control.getByRole('button', { name: '立即整理' })
  await expect(control).toContainText('麦克当前使用 codex · example-codex-model')
  await expect(flush).toBeEnabled()

  config = { ...config, runtime: 'agy', model: 'example-agy-medium' }
  await page.clock.fastForward(5100)
  await expect(control).toContainText('麦克当前使用 agy · example-agy-medium')
  await expect(control).not.toContainText('example-codex-model')

  config = { ...config, runtimeSource: 'config', supported: false }
  await page.clock.fastForward(5100)
  await expect(control).toContainText('仅显示配置值')
  await expect(control).not.toContainText('麦克当前使用')
  await expect(control).toContainText('暂不整理')
  await expect(flush).toBeDisabled()

  config = { ...config, runtimeSource: 'live', runtime: 'other', model: 'example' }
  await page.clock.fastForward(5100)
  await expect(control).toContainText('暂不支持')
  await expect(flush).toBeDisabled()

  config = { ...config, runtimeSource: 'unknown', runtime: '', model: '' }
  await page.clock.fastForward(5100)
  await expect(control).toContainText('无法确认麦克的实时模型')
  await expect(control).not.toContainText('example')
  await expect(control.getByRole('switch')).toBeChecked()
  await expect(control.getByRole('switch')).toBeEnabled()
})

test('auto-capture • toggle syncs between home, speech, and #auto-capture panel', async ({ page }) => {
  await page.goto('/')
  const row = page.locator('.service-row').filter({ hasText: '免唤醒自动收录' })
  await expect(row).toContainText('已关闭')

  // Click service row on home page -> navigates straight to #auto-capture tab
  await row.click()
  const control = page.getByRole('region', { name: '免唤醒自动收录控制' })
  await expect(control).toBeVisible()
  const sw = control.getByRole('switch', { name: '开启免唤醒自动收录' })
  await expect(sw).toHaveAttribute('aria-checked', 'false')

  // Enable auto-capture -> live status updates across pages
  await sw.click()
  await expect(sw).toHaveAttribute('aria-checked', 'true')
  await expect(control).toContainText('已开启')

  await page.getByRole('link', { name: '总览' }).click()
  await expect(row).toContainText('已开启')
  await expect(row).toContainText('跟随麦克的模型')

  await page.getByRole('link', { name: '语音识别' }).click()
  const speechSwitch = page.getByRole('switch', { name: '免唤醒自动收录' })
  await expect(speechSwitch).toHaveAttribute('aria-checked', 'true')

  // Toggle back off cleanly from speech page
  await speechSwitch.click()
  await expect(speechSwitch).toHaveAttribute('aria-checked', 'false')
  await page.getByRole('link', { name: '总览' }).click()
  await expect(row).toContainText('已关闭')
})

test('auto-capture • plan-A guardrails: pending overwrite, silent schedule reminder, revert, and clear', async ({ page }) => {
  let household: HouseholdSnapshot = {
    state: {
      guest_mode: false,
      quiet_hours_start: '22:00',
      quiet_hours_end: '07:00',
      in_quiet_hours: false,
      now: '2026-12-28T00:15:00+08:00',
    },
    members: [
      { id: 'dad', name: '小舟', aliases: ['爸爸'], role: 'parent', instance_id: 'alice', voice_id: 'A', notes: '', created_at: '2026-12-28T00:00:00+08:00', updated_at: '2026-12-28T00:00:00+08:00' },
    ],
    items: [
      { id: 1, item_name: '车钥匙', aliases: [], location: '玄关抽屉', note: '', updated_by: '小舟', source: 'voice', updated_at: '2026-12-27T20:00:00+08:00' },
    ],
    schedules: [
      {
        id: 10,
        title: '周六带小米看牙',
        kind: 'reminder',
        due_at: '2026-12-30T10:00:00+08:00',
        recurrence: 'none',
        recurrence_rule: '',
        target_member_id: null,
        channel: 'none',
        status: 'active',
        next_notify_at: null,
        last_notified_at: null,
        notes: '',
        created_by: '家人',
        source: 'auto_capture',
        created_at: '2026-12-28T00:10:00+08:00',
        updated_at: '2026-12-28T00:10:00+08:00',
      },
    ],
    lists: {
      买菜清单: [
        { id: 5, list_name: '买菜清单', content: '全脂牛奶', quantity: '2盒', checked: false, added_by: '家人', checked_by: '', source: 'auto_capture', created_at: '2026-12-28T00:10:00+08:00', updated_at: '2026-12-28T00:10:00+08:00' },
      ],
    },
    relays: [],
    instances: [],
    auto_capture_summary: { pending_count: 1, today_applied_count: 2, active_applied_count: 2 },
    timetable: {
      settings: { enabled: true, paused: false, weekday_time: '07:40', weekend_time: '08:30', default_member_id: '', last_announced_date: '', last_announced_text: '' },
      courses: [],
      breaks: [],
      overrides: [],
      today: {
        date: '2026-12-28',
        calendar: { date: '2026-12-28', weekday: 1, weekday_zh: '周一', kind: 'workday', holiday_name: '', is_school_day: true },
        broadcast_time: '07:40',
        should_announce: false,
        blocked_reason: '今日暂无需要播报的课程或提醒',
        announcement_text: '',
      },
      tomorrow: {
        date: '2026-12-29',
        calendar: { date: '2026-12-29', weekday: 2, weekday_zh: '周二', kind: 'workday', holiday_name: '', is_school_day: true },
        broadcast_time: '07:40',
        should_announce: false,
        blocked_reason: '今日暂无需要播报的课程或提醒',
        announcement_text: '',
      },
    },
    briefings: {} as HouseholdSnapshot['briefings'],
  }

  let autoSnap: AutoCaptureSnapshot = {
    enabled: true,
    config: liveConfig,
    guestMode: false,
    paused: false,
    buffered: 2,
    flushing: false,
    batchesRun: 1,
    utterancesProcessed: 4,
    lastFlushAt: '2026-12-28T00:10:00+08:00',
    lastFlushSummary: '整理 4 句，新增 2 条，待确认 1 条',
    lastError: '',
    ovConnected: true,
    pendingCount: 1,
    todayAppliedCount: 2,
    activeAppliedCount: 2,
    records: [
      {
        id: 'ac_pending_1',
        batch_id: 'b1',
        kind: 'item_location',
        status: 'pending',
        title: '车钥匙',
        summary: '建议将「车钥匙」位置从「玄关抽屉」改为「餐桌果盘旁」（待确认）',
        reason: '客厅提到车钥匙放餐桌了',
        speaker: '家人',
        target_table: 'item_locations',
        target_id: '1',
        payload: { item_name: '车钥匙', location: '餐桌果盘旁' },
        previous: { item_name: '车钥匙', location: '玄关抽屉', source: 'voice' },
        created_at: '2026-12-28T00:10:00+08:00',
        updated_at: '2026-12-28T00:10:00+08:00',
      },
      {
        id: 'ac_sched_1',
        batch_id: 'b1',
        kind: 'schedule',
        status: 'applied',
        title: '周六带小米看牙',
        summary: '记录日程「周六带小米看牙」（2026-12-30 10:00） · 默认静音',
        reason: '家人约定时间',
        speaker: '家人',
        target_table: 'schedules',
        target_id: '10',
        payload: { schedule_id: 10 },
        previous: {},
        created_at: '2026-12-28T00:10:00+08:00',
        updated_at: '2026-12-28T00:10:00+08:00',
      },
      {
        id: 'ac_soft_1',
        batch_id: 'b1',
        kind: 'soft_memory',
        status: 'applied',
        title: '小米对芒果过敏',
        summary: '小米吃芒果会过敏，买水果需避开芒果。',
        reason: '长期忌口',
        speaker: '小舟',
        target_table: 'openviking',
        target_id: 'viking://user/default/memories/preferences/auto-capture/ac_soft_1.md',
        payload: {},
        previous: {},
        created_at: '2026-12-28T00:10:00+08:00',
        updated_at: '2026-12-28T00:10:00+08:00',
      },
    ],
  }

  await page.route('**/api/household', (route) => route.fulfill({ json: household }))
  await page.route('**/api/household/schedules/10/channel', (route) => {
    household = {
      ...household,
      schedules: household.schedules.map((s) => (s.id === 10 ? { ...s, channel: 'auto', next_notify_at: s.due_at } : s)),
    }
    return route.fulfill({ json: household.schedules[0] })
  })
  await page.route('**/api/auto-capture', (route) => route.fulfill({ json: autoSnap }))
  await page.route('**/api/auto-capture/records/ac_pending_1/approve', (route) => {
    autoSnap = {
      ...autoSnap,
      pendingCount: 0,
      todayAppliedCount: 3,
      activeAppliedCount: 3,
      records: autoSnap.records.map((r) => (r.id === 'ac_pending_1' ? { ...r, status: 'applied' } : r)),
    }
    household = { ...household, auto_capture_summary: { pending_count: 0, today_applied_count: 3, active_applied_count: 3 } }
    return route.fulfill({ json: autoSnap.records[0] })
  })
  await page.route('**/api/auto-capture/records/ac_soft_1/revert', (route) => {
    autoSnap = {
      ...autoSnap,
      todayAppliedCount: 2,
      activeAppliedCount: 2,
      records: autoSnap.records.map((r) => (r.id === 'ac_soft_1' ? { ...r, status: 'reverted' } : r)),
    }
    return route.fulfill({ json: { ...autoSnap.records[2], ov_deleted: true } })
  })
  await page.route('**/api/auto-capture/clear', (route) => {
    autoSnap = {
      ...autoSnap,
      enabled: false,
      buffered: 0,
      pendingCount: 0,
      todayAppliedCount: 0,
      activeAppliedCount: 0,
      records: autoSnap.records.map((r) => (r.status === 'applied' ? { ...r, status: 'reverted' } : r)),
    }
    return route.fulfill({ json: { scope: 'today', reverted: 2, dismissed: 0, ov_failed: 0, enabled: false } })
  })

  await page.goto('/#auto-capture')
  const pendingCard = page.getByRole('region', { name: '待确认的物品位置变更' })
  await expect(pendingCard).toContainText('玄关抽屉')
  await expect(pendingCard).toContainText('餐桌果盘旁')

  // Approve pending overwrite
  await pendingCard.getByRole('button', { name: '采纳' }).click()
  await expect(pendingCard).toHaveCount(0)

  // Enable reminder on silent auto-captured schedule
  const history = page.getByRole('region', { name: '最近自动收录记录' })
  await expect(history).toContainText('小米对芒果过敏')
  await history.getByRole('button', { name: '开启提醒' }).click()
  await expect(history.getByRole('button', { name: '开启提醒' })).toHaveCount(0)

  // Revert soft memory
  await history.locator('.hh-row').filter({ hasText: '小米对芒果过敏' }).getByRole('button', { name: '撤销' }).click()
  await expect(history.locator('.hh-row').filter({ hasText: '小米对芒果过敏' })).toContainText('已撤销')

  // Responsive layout check across widths
  for (const width of [1440, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 800 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
  }

  // Emergency stop + clear today
  await page.getByRole('button', { name: '关闭并撤回今日' }).click()
  await expect(page.getByRole('switch', { name: '开启免唤醒自动收录' })).toHaveAttribute('aria-checked', 'false')
})
