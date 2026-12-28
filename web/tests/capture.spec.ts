import { expect, test } from '@playwright/test'
import type { CaptureStats, WakeTurnRecord } from '../src/api'

test('home hides capture card; speech page shows capture stats and recent wakes without separation UI', async ({ page }) => {
  let publish: (capture?: CaptureStats, recentWakes?: WakeTurnRecord[], autoCapture?: boolean) => void
  await page.routeWebSocket('**/api/live', (socket) => {
    publish = (capture, recentWakes = [], autoCapture = false) => socket.send(JSON.stringify({
      type: 'state', mode: 'normal', mic: { online: true, levels: [], loss: 0, channels: 2, rate: 16000 },
      model: 'test', models: [], uptime: 500, latency: 420,
      roster: { members: [], calibrated: true, required: true },
      autoCapture,
      capture,
      recentWakes,
    }))
    publish()
  })

  // 1) Home page never displays the capture/separation card regardless of separator state,
  //    while clearly showing the auto-capture status in the service status card.
  await page.goto('/')
  const panel = page.getByRole('region', { name: '收录统计' })
  await expect(page.locator('.recording')).toHaveText('正在监听')
  await expect(page.locator('.service-row').filter({ hasText: '免唤醒自动收录' })).toContainText('已关闭')
  for (const separator of ['missing', 'ready', 'error', 'disabled'] as const) {
    publish!({
      separator, separated: 0, processed: 12, wakes: 3, identified: 9, unidentified: 3,
      rejected: 3, reasons: { low_score: 3 }, recent: [],
    })
    await expect(panel).toHaveCount(0)
    await expect(page.getByText('双人分离')).toHaveCount(0)
  }

  // 2) Speech page displays the streamlined capture stats card and recent wake utterances.
  await page.getByRole('link', { name: '语音识别' }).click()
  await expect(panel).toHaveCount(1)
  await expect(panel).toContainText('免唤醒自动收录：已关闭')
  await expect(page.locator('.aside .stat').filter({ hasText: '免唤醒自动收录' })).toContainText('已关闭')
  await expect(panel).not.toContainText('双人分离')
  await expect(panel).not.toContainText('prepare-separation')

  const empty: CaptureStats = {
    separator: 'disabled', separated: 0, processed: 0, wakes: 0, identified: 0, unidentified: 0,
    rejected: 0, reasons: {}, recent: [],
  }
  publish!(empty, [])
  const button = panel.getByRole('button', { name: '查看明细' })
  await button.click()
  await expect(panel).toContainText('本次运行还没有唤醒记录')
  await expect(panel).toContainText('本次运行还没有未认出或异常记录')

  const stats: CaptureStats = {
    separator: 'disabled', separated: 0, processed: 64, wakes: 4, identified: 10, unidentified: 54,
    rejected: 54,
    reasons: { too_short: 3, ambiguous: 50, new_code: 1 },
    recent: [
      { at: '2026-12-26T21:50:22.101+08:00', reason: 'ambiguous', score: 0.5071, margin: 0 },
      { at: '2026-12-26T21:48:36.050+08:00', reason: 'too_short', score: null, margin: null },
      { at: '2026-12-25T10:47:05.101+08:00', reason: 'new_code', score: null, margin: null },
    ],
  }
  const wakes: WakeTurnRecord[] = [
    { time: '21:51:02', speaker: '小舟', text: '明天上午九点提醒我开会', status: '已回答（小舟）', ms: 2100, qaMs: 1200 },
    { time: '21:49:10', speaker: '家人', text: '买菜清单加一盒牛奶', status: '已回答（家人）', ms: 1850, qaMs: 980 },
  ]
  publish!(stats, wakes)

  await expect(panel).not.toContainText('双人分离')
  await expect(panel).toContainText('最近唤醒 21:51:02 · 小舟：「明天上午九点提醒我开会」')
  await expect(panel).toContainText('已转写 64 段')
  await expect(panel).toContainText('唤醒 4 次')
  await expect(panel).toContainText('声纹认出 10 段')
  await expect(panel).toContainText('未认出/异常 54 段')

  const wakeTable = panel.getByRole('table', { name: '最近唤醒记录' })
  await expect(wakeTable.locator('tbody tr').first().locator('td')).toHaveText([
    '21:51:02', '小舟', '明天上午九点提醒我开会', '已回答',
  ])
  await expect(wakeTable.locator('tbody tr').nth(1).locator('td')).toHaveText([
    '21:49:10', '家人', '买菜清单加一盒牛奶', '已回答',
  ])

  const history = panel.getByRole('table', { name: '最近未认出与异常片段' })
  await expect(panel.locator('dt').first()).toHaveText('声纹分差太小')
  await expect(panel.locator('dd').first()).toHaveText('50 段')
  await expect(history.locator('tbody tr').first().locator('td')).toHaveText([
    '12/26 21:50:22', '声纹分差太小', '0.5071', '0.0000',
  ])
  await expect(history.locator('tbody tr').nth(1).locator('td')).toHaveText([
    '12/26 21:48:36', '人声太短', '—', '—',
  ])
  await expect(history).toContainText('其他原因')
  await expect(panel).not.toContainText('new_code')

  for (const width of [1440, 1025, 768, 491, 390, 320]) {
    await page.setViewportSize({ width, height: 800 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    expect(await history.evaluate((el) => el.clientWidth <= el.parentElement!.clientWidth)).toBeTruthy()
    expect(await wakeTable.evaluate((el) => el.clientWidth <= el.parentElement!.clientWidth)).toBeTruthy()
  }

  await button.click()
  await expect(history).toHaveCount(0)
  await expect(wakeTable).toHaveCount(0)
})
