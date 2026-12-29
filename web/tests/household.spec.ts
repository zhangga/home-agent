import { expect, test } from '@playwright/test'

test('共享资料按需加载，支持检索、分页和确认撤回', async ({ page }) => {
  const noteId = (n: number) => n.toString(16).padStart(32, '0')
  const notes = Array.from({ length: 21 }, (_, i) => ({
    id: noteId(i + 1), revision: (i + 1).toString(16).padStart(64, '0'),
    title: '听写练习 ' + (i + 1), category: 'dictation', source: 'weixin',
    added_by: '小舟', note_date: '2026-12-28', content: '河流与海洋，注意三点水。',
  }))
  notes.push({ ...notes[0], id: noteId(22), title: '家庭出行', category: 'general', content: '自备雨具。' })
  let reads = 0
  const removed: string[] = []
  await page.route('**/api/household/notes**', route => {
    const url = new URL(route.request().url())
    if (route.request().method() === 'DELETE') {
      removed.push(url.pathname.split('/').pop()!)
      return route.fulfill({ json: { deleted: true } })
    }
    reads++
    const params = url.searchParams
    const query = params.get('query') || ''
    const category = params.get('category')
    const start = Number(params.get('offset'))
    const end = start + Number(params.get('limit'))
    const results = notes.filter(n => !removed.includes(n.id)
      && (!category || category === n.category || (category === 'study' && n.category === 'dictation'))
      && (n.title + n.content).includes(query))
    return route.fulfill({ json: { notes: results.slice(start, end), has_more: results.length > end } })
  })
  await page.goto('/#memory')
  const tab = page.getByRole('tab', { name: '共享资料' })
  await expect(tab).toBeVisible()
  expect(reads).toBe(0)
  await tab.click()
  const panel = page.getByRole('region', { name: '共享资料' })
  await expect(panel).toContainText('家庭 OpenViking')
  await expect(panel.getByRole('article')).toHaveCount(20)
  await panel.getByRole('button', { name: '下一页' }).click()
  await expect(panel).toContainText('家庭出行')
  await panel.getByLabel('资料类别').selectOption('study')
  await expect(panel).toContainText('第 1 页')
  await panel.getByRole('button', { name: '下一页' }).click()
  await expect(panel.getByRole('article')).toHaveCount(1)
  await expect(panel).toContainText('微信')
  await expect(panel).toContainText('2026-12-28')
  for (const width of [320, 768, 1280]) {
    await page.setViewportSize({ width, height: 820 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
  }
  const remove = panel.getByRole('button', { name: '撤回 听写练习 21' })
  await remove.click()
  await page.getByRole('dialog').getByRole('button', { name: '取消' }).click()
  expect(removed).toEqual([])
  await remove.click()
  await page.getByRole('button', { name: '确认撤回' }).click()
  await expect(panel.getByRole('article')).toHaveCount(20)
  expect(removed).toEqual([noteId(21)])
  await panel.getByRole('searchbox').fill('练习 17')
  await panel.getByRole('button', { name: '搜索' }).click()
  await expect(panel.getByRole('article')).toHaveCount(1)
  await expect(panel).toContainText('听写练习 17')
})

test('撤回只针对确认框里的版本，冲突后须核对新内容', async ({ page }) => {
  const note = {
    id: 'a'.repeat(32), revision: 'b'.repeat(64), category: 'study', title: '听写练习',
    added_by: '小舟', source: 'weixin', note_date: '2026-12-28', content: '苹果',
  }
  const attempts: (string | null)[] = []
  let removed = false
  await page.route('**/api/household/notes**', route => {
    if (route.request().method() === 'DELETE') {
      const revision = new URL(route.request().url()).searchParams.get('revision')
      attempts.push(revision)
      if (revision !== note.revision) {
        return route.fulfill({ status: 409, json: { error: '资料已更正，请刷新后重新确认。' } })
      }
      removed = true
      return route.fulfill({ json: { deleted: true } })
    }
    return route.fulfill({ json: { notes: removed ? [] : [note], has_more: false } })
  })
  await page.goto('/#memory')
  await page.getByRole('tab', { name: '共享资料' }).click()
  const panel = page.getByRole('region', { name: '共享资料' })
  const remove = panel.getByRole('button', { name: '撤回 听写练习' })
  const dialog = page.getByRole('dialog')
  const confirm = dialog.getByRole('button', { name: '确认撤回' })
  await remove.click()
  await expect(dialog).toContainText('苹果')
  note.content = '橘子'
  note.revision = 'c'.repeat(64)
  await confirm.click()
  await expect(panel.getByRole('alert')).toContainText('请刷新后重新确认')
  expect(attempts).toEqual(['b'.repeat(64)])
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(panel).toContainText('橘子')
  await remove.click()
  await expect(dialog).toContainText('橘子')
  await confirm.click()
  await expect(panel.getByRole('status')).toContainText('已撤回')
  expect(attempts).toEqual(['b'.repeat(64), 'c'.repeat(64)])
})

test('家庭 OpenViking 暂不可用时提示错误，刷新可重试', async ({ page }) => {
  let online = false
  await page.route('**/api/household/notes**', route => online
    ? route.fulfill({ json: { notes: [], has_more: false } })
    : route.fulfill({ status: 503, json: { error: '暂时无法读取家庭 OpenViking 共享资料，请稍后刷新。' } }))
  await page.goto('/#memory')
  await page.getByRole('tab', { name: '共享资料' }).click()
  const panel = page.getByRole('region', { name: '共享资料' })
  await expect(panel.getByRole('alert')).toContainText('暂时无法读取家庭 OpenViking')
  await expect(panel).not.toContainText('还没有共享资料')
  online = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(panel).toContainText('还没有共享资料')
  await expect(panel.getByRole('alert')).toHaveCount(0)
})

test('学校通知标记同步来源，待通知的停课安排可指定复课日', async ({ page }) => {
  const source = 'school_notice'
  const schoolBreak = {
    id: 41, member_id: 'kid', title: '临时停课', start_date: '2027-02-27', end_date: '',
    pause_school: true, pause_extracurricular: false, source,
  }
  await page.route('**/api/household', async route => {
    const snapshot = await (await route.fetch()).json()
    snapshot.members = [
      { id: 'kid', name: '小米', role: 'child' },
      { id: 'kid2', name: '小雨', role: 'child' },
    ]
    snapshot.timetable.breaks = [schoolBreak, { ...schoolBreak, id: 42, member_id: 'kid2', end_date: '' }]
    snapshot.timetable.overrides = ['kid', 'kid2'].map((member_id, i) => ({
      id: 8 + i, member_id, target_date: '2027-03-01', kind: 'note', extra_note: '带美术纸', source,
    }))
    snapshot.schedules = [{
      id: 18, title: '美术作品展', kind: 'event', recurrence: 'none',
      due_at: '2027-03-01T15:30:00+08:00', channel: 'none', source,
    }, {
      id: 19, title: '春季复课', kind: 'event', recurrence: 'none',
      due_at: '2027-03-01T00:00:00+08:00', channel: 'none', source,
    }]
    await route.fulfill({ json: snapshot })
  })
  await page.route('**/api/household/timetable/breaks/41/resume', async route => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({ resume_date: '2027-03-01' })
    schoolBreak.end_date = '2027-02-28'
    await route.fulfill({ json: schoolBreak })
  })
  const deletions: string[] = []
  for (const path of ['timetable/breaks/41', 'timetable/overrides/8', 'schedules/19/status']) {
    await page.route('**/api/household/' + path, async route => {
      if (path.endsWith('/status')) expect(route.request().postDataJSON()).toEqual({ status: 'delete' })
      else expect(route.request().method()).toBe('DELETE')
      deletions.push(path)
      await route.fulfill({ json: { deleted: true } })
    })
  }
  async function confirmDeletion(button: string, path: string, member?: string) {
    const trigger = page.getByRole('button', { name: button })
    const dialog = page.getByRole('dialog')
    await trigger.click()
    await expect(dialog).toContainText('学校日程和关联的课表调整会一起删除')
    await expect(dialog).toContainText('摘要会保留')
    if (member) await expect(dialog).toContainText(member)
    await dialog.getByRole('button', { name: '取消' }).click()
    expect(deletions).not.toContain(path)
    await trigger.click()
    await dialog.getByRole('button', { name: '确认删除' }).click()
    await expect.poll(() => deletions).toContain(path)
    await expect(trigger).toBeEnabled()
  }
  await page.goto('/#memory')
  await page.getByRole('tab', { name: /课程表/ }).click()
  const panel = page.getByRole('region', { name: '寒暑假与停课区间' })
  await expect(panel).toContainText('复课日期待通知')
  await expect(panel).toContainText('兴趣班照常')
  await expect(page.getByText('学校通知同步')).toHaveCount(4)
  for (const name of ['小米', '小雨']) {
    await expect(panel.getByText(name, { exact: true })).toBeVisible()
    await expect(page.getByRole('region', { name: '单日特殊提醒与调休覆盖' }).getByText(name, { exact: true })).toBeVisible()
  }
  const resume = panel.getByRole('button', { name: '设置复课日期 · 小米' })
  const date = panel.getByLabel('临时停课复课日期 · 小米')
  await expect(resume).toBeDisabled()
  await date.fill('2027-02-27')
  await expect(resume).toBeDisabled()
  await date.fill('2027-03-01')
  await page.setViewportSize({ width: 320, height: 820 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
  await resume.click()
  await expect(panel).toContainText('2027-02-27 至 2027-02-28')
  await expect(resume).toHaveCount(0)
  await expect(panel.getByLabel('临时停课复课日期 · 小雨')).toBeVisible()
  await confirmDeletion('删除假期 临时停课 · 小米', 'timetable/breaks/41', '小米')
  await confirmDeletion('删除单日安排 2027-03-01 · 小米', 'timetable/overrides/8', '小米')
  await page.getByRole('tab', { name: /日程与提醒/ }).click()
  const schedule = page.locator('.hh-row').filter({ hasText: '美术作品展' })
  await expect(schedule).toContainText('学校通知同步')
  await expect(schedule).toContainText('不单独到点提醒')
  await expect(schedule).toContainText('2027-03-01 15:30')
  await expect(schedule.getByRole('button', { name: '开启提醒' })).toBeVisible()
  const allDay = page.locator('.hh-row').filter({ hasText: '春季复课' })
  await expect(allDay).toContainText('2027-03-01 全天')
  await expect(allDay.getByRole('button', { name: '开启提醒' })).toHaveCount(0)
  await confirmDeletion('删除事项 春季复课', 'schedules/19/status')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
  expect(await schedule.locator('.hh-row-main').evaluate(el => el.clientWidth)).toBeGreaterThan(120)
})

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
  await expect(page.getByText('穿运动鞋带跳绳', { exact: true })).toBeVisible()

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
  await expect(page.locator('.hh-row').filter({ hasText: '2027寒假' })).toContainText('全家')
  await expect(page.getByText('兴趣班照常')).toBeVisible()

  // Add single-day special note (shows up on tomorrow preview -> enables browser preview test!)
  await page.getByLabel('单日提醒内容').fill('明天穿校服带水彩笔')
  await page.getByRole('button', { name: '添加安排' }).click()
  await expect(page.getByText('明天穿校服带水彩笔').first()).toBeVisible()
  await expect(page.locator('.hh-row').filter({ hasText: '明天穿校服带水彩笔' })).toContainText('全家')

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
