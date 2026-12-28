import { expect, test } from '@playwright/test'

test('room relays distinguish playback receipts from older submissions', async ({ page }) => {
  const relays = [
    ['queued_room', '已加入客厅播报队列'],
    ['playing_room', '正在播放'],
    ['played_room', '客厅音箱播放完成'],
    ['delivered_room', '已提交客厅音箱播报'],
    ['failed', '当前处于客厅免打扰时段'],
  ].map(([status, detail], i) => ({
    id: String(i), sender_name: '爸爸', recipient_name: '客厅', channel: 'room',
    message: '大家吃饭啦', created_at: '2026-12-28T18:00:00+08:00', status, detail,
  }))
  await page.route('**/api/household', async route => {
    const snapshot = await (await route.fetch()).json()
    await route.fulfill({ json: { ...snapshot, relays } })
  })
  await page.goto('/#memory')
  await page.getByRole('tab', { name: /传话记录/ }).click()
  await expect(page.locator('.hh-row .hh-tag')).toHaveText([
    '等待客厅播放', '客厅播放中', '播放完成', '已提交，播放未确认', '未送达',
  ])
  await expect(page.getByText('当前处于客厅免打扰时段')).toBeVisible()
})

test('household dashboard manages guest mode, shared lists, arbitrary items, schedules and members', async ({ page }) => {
  await page.goto('/#memory')
  await expect(page.getByRole('heading', { name: '家庭记忆与协同' })).toBeVisible()

  // 1. Toggle guest mode
  const guestBtn = page.getByRole('button', { name: /访客模式/ })
  await expect(guestBtn).toContainText('关闭')
  await guestBtn.click()
  await expect(guestBtn).toContainText('已开启')
  await guestBtn.click()
  await expect(guestBtn).toContainText('关闭')

  // 2. Shared lists: add, check, and clear checked
  await page.getByLabel('物品名称').fill('牛奶')
  await page.getByLabel('数量').fill('2盒')
  await page.getByRole('button', { name: '添加' }).click()
  await expect(page.getByText('牛奶', { exact: true })).toBeVisible()
  await expect(page.getByText('2盒', { exact: true })).toBeVisible()
  await page.getByLabel('勾选完成 牛奶').click()
  await page.getByRole('button', { name: /清空已完成/ }).click()
  await expect(page.getByText('牛奶', { exact: true })).toHaveCount(0)

  // 3. Arbitrary item locations: add & delete
  await page.getByRole('tab', { name: /物品位置/ }).click()
  await page.getByLabel('任意物品名称').fill('孩子医保卡')
  await page.getByLabel('存放位置').fill('主卧床头柜')
  await page.getByRole('button', { name: '保存位置' }).click()
  await expect(page.getByText('孩子医保卡')).toBeVisible()
  await expect(page.getByText('→ 主卧床头柜')).toBeVisible()
  await page.getByLabel('删除物品 孩子医保卡').click()
  await expect(page.getByText('孩子医保卡')).toHaveCount(0)

  // 4. Recurring schedule: add & mark done
  await page.getByRole('tab', { name: /日程与提醒/ }).click()
  await page.getByLabel('事项标题').fill('每周三交作业')
  await page.getByLabel('重复周期').selectOption('weekly')
  await page.getByRole('button', { name: '添加' }).click()
  await expect(page.getByText('每周三交作业')).toBeVisible()
  await expect(page.locator('.hh-tag', { hasText: '每周' })).toBeVisible()
  await page.getByRole('button', { name: '完成' }).first().click()
  await expect(page.getByText('每周三交作业')).toHaveCount(0)

  // 5. Members & roles
  await page.getByRole('tab', { name: /成员与实例/ }).click()
  await expect(page.getByText('小舟', { exact: true })).toBeVisible()
  await expect(page.getByText('小米', { exact: true })).toBeVisible()

  // 6. Timetable & extracurricular daily reminders
  await page.getByRole('tab', { name: /课程表/ }).click()
  await expect(page.getByRole('heading', { name: '每日客厅音箱播报' })).toBeVisible()
  await expect(page.getByLabel('工作日播报时间')).toHaveValue('07:40')
  await expect(page.getByLabel('周末播报时间')).toHaveValue('08:30')

  // Add a Wednesday school course with reminder and a Saturday extracurricular class
  await page.getByLabel('上课星期').selectOption('3')
  await page.getByLabel('课程类型').selectOption('school')
  await page.getByLabel('课程名称').fill('体育')
  await page.getByLabel('随课提醒').fill('穿运动鞋带跳绳')
  await page.getByRole('button', { name: '添加课程' }).click()
  await expect(page.getByText('体育', { exact: true })).toBeVisible()
  await expect(page.getByText('穿运动鞋带跳绳')).toBeVisible()

  await page.getByLabel('上课星期').selectOption('6')
  await page.getByLabel('课程类型').selectOption('extracurricular')
  await page.getByLabel('课程名称').fill('围棋')
  await page.getByLabel('上课时段').fill('09:30-11:00')
  await page.getByLabel('上课地点').fill('少年宫')
  await page.getByRole('button', { name: '添加课程' }).click()
  await expect(page.getByText('围棋', { exact: true })).toBeVisible()

  // Add winter break (default: school paused, extracurricular continues)
  await page.getByLabel('假期名称').fill('2027寒假')
  await page.getByLabel('假期开始日期').fill('2027-01-20')
  await page.getByLabel('假期结束日期').fill('2027-02-20')
  await page.getByRole('button', { name: '添加假期' }).click()
  await expect(page.getByText('2027寒假')).toBeVisible()
  await expect(page.getByText('兴趣班照常')).toBeVisible()

  // Add single-day special note (shows up on tomorrow preview -> enables browser preview test!)
  await page.getByLabel('单日提醒内容').fill('明天穿校服带水彩笔')
  await page.getByRole('button', { name: '添加安排' }).click()
  await expect(page.getByText('明天穿校服带水彩笔').first()).toBeVisible()

  // Verify browser AudioContext preview works under strict CSP (no blob: CSP error)
  const previewBtn = page.getByRole('button', { name: '本机试听明日播报预览' })
  await expect(previewBtn).toBeVisible()
  await previewBtn.click()
  await expect(page.getByRole('button', { name: '停止试听明日播报预览' })).toBeVisible()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button', { name: '停止试听明日播报预览' }).click()

  // One-click pause & resume
  await page.getByRole('button', { name: '一键暂停' }).click()
  await expect(page.getByRole('button', { name: '恢复播报' })).toBeVisible()
  await page.getByRole('button', { name: '恢复播报' }).click()
  await expect(page.getByRole('button', { name: '一键暂停' })).toBeVisible()

  // Responsive layout check on timetable tab
  for (const width of [320, 375, 761, 1024, 1440]) {
    await page.setViewportSize({ width, height: 860 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    expect(overflow, '课程表页宽度 ' + width + ' 出现横向溢出').toBe(false)
  }

  // Cleanup created test rows
  await page.getByLabel('删除课程 周三体育').click()
  await page.getByLabel('删除课程 周六围棋').click()
  await page.getByLabel('删除假期 2027寒假').click()
})
