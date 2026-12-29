import { expect, test, type Page } from '@playwright/test'

const desktop = 'http://127.0.0.1:18436'
const endpoint = desktop + '/api/timers'
const headers = { Origin: desktop }
const panel = (page: Page) => page.getByRole('region', { name: '计时器与闹钟' })
const toggle = (page: Page) => panel(page).getByRole('button', { name: '计时器与闹钟' })
const row = (page: Page, name: string) => panel(page).getByRole('group', { name, exact: true })
const read = async (page: Page) => (await page.request.get(endpoint)).json()
const write = async (page: Page, data: object) => {
  const response = await page.request.post(endpoint, { data, headers })
  expect(response.ok()).toBeTruthy()
  return response.json()
}

test.afterEach(async ({ page }) => {
  // Clean up timers in this suite's disposable server, including after a failed assertion.
  for (const { id } of (await read(page)).items) {
    await page.request.post(endpoint, { data: { action: 'cancel', id }, headers })
  }
  await write(page, { action: 'settings', alarm_volume: .85, alarm_gradual: true })
})

test('计时器 • 同时创建、单独调时、重载与取消，紧凑屏幕无水平溢出', async ({ page }) => {
  await page.goto(desktop)
  const ui = panel(page)
  await ui.getByRole('button', { name: '新建' }).click()
  await ui.getByLabel('分钟', { exact: true }).fill('20')
  await ui.getByLabel('名称', { exact: true }).fill('炖汤')
  await ui.getByRole('button', { name: '开始倒计时' }).click()
  const soup = row(page, '炖汤')
  await expect(soup.getByRole('timer')).toContainText(/^00:(19|20):/)
  const first = (await read(page)).items[0]
  await soup.getByRole('button', { name: '延后' }).click()
  await expect.poll(async () => Date.parse((await read(page)).items[0].fire_at)).toBe(Date.parse(first.fire_at) + 300000)
  await soup.getByLabel('调整时长').fill('2')
  await soup.getByRole('button', { name: '提前' }).click()
  await expect.poll(async () => Date.parse((await read(page)).items[0].fire_at)).toBe(Date.parse(first.fire_at) + 180000)
  await ui.getByRole('button', { name: '新建' }).click()
  await ui.getByRole('button', { name: '单次闹钟' }).click()
  const time = new Date(Date.now() + 3600000).toTimeString().slice(0, 5)
  await ui.getByLabel('闹钟时间').fill(time)
  await ui.getByLabel('名称', { exact: true }).fill('准备出门')
  await ui.getByRole('button', { name: '设置闹钟' }).click()
  const alarm = row(page, '准备出门')
  await expect(alarm).toContainText(time)
  await page.reload()
  await expect(ui).toContainText('另有 1 个')
  await ui.getByRole('button', { name: '新建' }).click()
  await expect(alarm).toBeVisible()
  for (const width of [320, 375, 540, 768, 920, 1024, 1440]) {
    await page.setViewportSize({ width, height: 920 })
    await expect.poll(() => ui.evaluate(el => [...el.querySelectorAll('input, button, form, div, fieldset')]
      .filter(item => item.scrollWidth > item.clientWidth + 1 || item.getBoundingClientRect().right > innerWidth)
      .map(item => [item.tagName, item.className, item.scrollWidth, item.clientWidth])), { message: String(width) }).toEqual([])
  }
  await soup.getByRole('button', { name: '取消', exact: true }).click()
  await expect(soup).toHaveCount(0)
  await expect(alarm).toBeVisible()
})

test('计时器 • 收起面板也能看到响铃，稍后到点可停止', async ({ page }) => {
  await page.goto(desktop)
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false')
  await write(page, { action: 'create', kind: 'timer', seconds: 1, label: '茶水' })
  const tea = row(page, '茶水')
  await expect(tea.getByRole('status')).toContainText('正在响铃')
  await tea.getByLabel('时长单位').selectOption('1')
  await tea.getByLabel('稍后时长').fill('3')
  await tea.getByRole('button', { name: '稍后再响' }).click()
  await expect(tea).toHaveCount(0)
  await expect(panel(page).getByRole('timer')).toBeVisible()
  await expect(tea.getByRole('button', { name: '停止' })).toBeVisible({ timeout: 8000 })
  await tea.getByRole('button', { name: '停止' }).click()
  await expect(panel(page)).toContainText('暂无计时任务')
  expect((await read(page)).items).toEqual([])
})

test('计时器 • 独立音量支持连续调节，渐强开关自动保存，写入失败回退', async ({ page }) => {
  await page.goto(desktop)
  await toggle(page).click()
  const ui = panel(page)
  const volume = ui.getByRole('slider', { name: '响铃音量' })
  const gradual = ui.getByRole('switch', { name: '渐强响铃' })
  await expect(volume).toHaveValue('85')
  await volume.fill('63')
  await expect.poll(async () => (await read(page)).alarm_volume).toBe(.63)
  await volume.focus()
  for (let n = 0; n < 4; n++) await page.keyboard.press('ArrowRight')
  await expect.poll(async () => (await read(page)).alarm_volume).toBe(.67)
  await expect(volume).toBeFocused()
  await gradual.click()
  await expect(gradual).toHaveAttribute('aria-checked', 'false')
  await page.reload()
  await toggle(page).click()
  await expect(gradual).toHaveAttribute('aria-checked', 'false')
  await expect(volume).toHaveValue('67')
  await page.route(endpoint, route => route.request().method() === 'POST'
    ? route.fulfill({ status: 503, json: { error: '暂时无法修改响铃设置。' } }) : route.continue())
  await volume.fill('55')
  await expect(ui.getByRole('alert')).toContainText('暂时无法修改响铃设置')
  await expect(volume).toHaveValue('67')
})

test('计时器 • 访客与断线保护，状态恢复后保留新建草稿', async ({ page }) => {
  const state = await write(page, { action: 'create', kind: 'timer', seconds: 1200, label: '面包' })
  let mode = 'guest'
  await page.route(endpoint, route => {
    if (mode === 'offline') return route.fulfill({ status: 503, json: {} })
    return route.fulfill({ json: { ...state, guest_mode: mode === 'guest' } })
  })
  await page.goto(desktop)
  const ui = panel(page)
  const create = ui.getByRole('button', { name: '新建' })
  await expect(ui).toContainText('访客模式下暂停响铃')
  await toggle(page).click()
  await expect(create).toBeDisabled()
  await expect(row(page, '面包').getByRole('button', { name: '取消' })).toBeEnabled()
  await expect(row(page, '面包').getByRole('button', { name: '延后' })).toBeDisabled()
  mode = 'normal'
  await create.click()
  const label = ui.getByLabel('名称', { exact: true })
  await label.fill('保留输入')
  mode = 'offline'
  await expect(ui.getByRole('alert')).toContainText('暂时无法同步')
  await expect(row(page, '面包')).toHaveCount(0)
  mode = 'normal'
  await ui.getByRole('button', { name: '重试' }).click()
  await expect(label).toHaveValue('保留输入')
  await expect(ui.getByRole('alert')).toHaveCount(0)
})
