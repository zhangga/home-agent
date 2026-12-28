import { expect, test } from '@playwright/test'

test('voice • fresh install shows listening active and auto capture off before enrollment', async ({ page }) => {
  await page.routeWebSocket('**/api/live', (socket) => {
    socket.send(JSON.stringify({
      type: 'state', mode: 'normal', mic: { online: true, levels: [], loss: 0 },
      model: 'test', models: [], uptime: 1, speakerModel: 'eres2netv2',
      autoCapture: false,
      roster: { members: [], calibrated: false, required: false }, individualMembers: [],
    }))
  })
  await page.goto('/')
  await expect(page.locator('.recording')).toHaveText('正在监听')
  await expect(page.getByText('未登记', { exact: true })).toBeVisible()
  await expect(page.locator('.service-row').filter({ hasText: '免唤醒自动收录' })).toContainText('已关闭')
  await page.getByRole('link', { name: '声纹设置' }).click()
  await expect(page.getByText(/免唤醒自动收录当前已关闭/)).toBeVisible()
  await expect(page.getByRole('button', { name: '登记声纹', exact: true })).toBeEnabled()
})

test('desktop • pause and resume, switch, isolated test and cross-tab exclusion', async ({
  page,
  context,
}) => {
  const errors: string[] = []
  page.on('pageerror', (err) => errors.push(err.message))
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.goto('/')
  await expect(button('暂停监听')).toBeVisible()
  await button('暂停监听').click()
  await button('恢复监听').click()
  await page.getByRole('link', { name: '语音识别' }).click()
  await expect(button('未就绪')).toBeDisabled()
  await button('切换').click()
  await button('确认切换').click()
  await expect(page.locator('.model-row').filter({ hasText: 'SeACo-Paraformer' })).toContainText('使用中')
  await button('转写测试').click()
  await button('开始测试').click()
  await expect(page.locator('.transcripts')).toContainText('改成四点')
  const other = await context.newPage()
  await other.goto('/')
  await expect(other.locator('.banner')).toContainText('另一个窗口')
  await expect(other.getByText('改成四点', { exact: false })).toHaveCount(0)
  await button('结束测试').click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(other.locator('.banner')).toHaveCount(0)
  await other.close()
  expect(errors).toEqual([])
})

test('voice • retry a failed load without changing the voice profiles', async ({ page }) => {
  const commands: unknown[] = []
  await page.routeWebSocket('**/api/live', (socket) => {
    const state = (failed: boolean) => socket.send(JSON.stringify({
      type: 'state', mode: 'normal', mic: { online: true }, speakerModel: 'eres2netv2',
      speakerNeedsRetry: failed, speakerError: failed ? '声纹模型加载失败' : null,
      roster: { members: [], calibrated: false, required: false }, individualMembers: [],
    }))
    socket.onMessage((data) => {
      const { id, action, payload } = JSON.parse(String(data))
      commands.push({ action, payload })
      socket.send(JSON.stringify({ type: 'ack', ok: true, id }))
      state(false)
    })
    state(true)
  })
  await page.goto('/#family')
  const enroll = page.getByRole('button', { name: '登记声纹', exact: true })
  await expect(page.getByText('ERes2NetV2 加强版')).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('声纹模型加载失败')
  await expect(enroll).toBeDisabled()
  await page.getByRole('button', { name: '重新加载' }).click()
  await expect(enroll).toBeEnabled()
  expect(commands).toEqual([{ action: 'speaker.retry', payload: {} }])
})

test('trial • one person can test their voice without saving a profile', async ({ page }) => {
  await page.goto('/#family')
  const btn = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  await btn('登记声纹').click()
  await btn('临时试读').click()
  await btn('移除成员 B').click()
  await expect(dialog.getByRole('textbox')).toHaveCount(1)
  await btn('整组登记').click()
  await expect(dialog.getByRole('textbox')).toHaveCount(2)
  await btn('临时试读').click()
  await btn('移除成员 B').click()
  await page.getByLabel('成员 A 显示名').fill('小树')
  await btn('下一步，确认朗读').click()
  await btn('本人同意，继续').click()
  for (let i = 1; i <= 3; i++) {
    await expect(page.getByText('校准句 ' + i + ' / 3')).toBeVisible()
    await btn('开始校准').click()
  }
  await expect(dialog).toContainText('结束后清空试读结果')
  await btn('选择 小树').click()
  await dialog.getByRole('button', { name: '测试认人', exact: true }).click()
  await expect(dialog.getByRole('status')).toContainText('本轮匹配 1/1 句 · 匹配率 100%')
  await expect(dialog).toContainText('相似度')
  await expect(dialog).not.toContainText('分差')
  await expect(btn('确认保存')).toHaveCount(0)
  await btn('结束').click()
  await expect(dialog).toHaveCount(0)
  await expect(page.locator('.member-row')).toHaveCount(0)
})

test('individual • save one person, test immediately, add another later and rerecord independently', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 780 })
  await page.goto('/#family')
  const btn = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  const member = (name: string) => page.locator('.member-row').filter({ hasText: name })
  async function enroll(name: string) {
    await expect(dialog).toContainText('自动校准')
    await btn('下一步，确认朗读').click()
    await expect(dialog).toContainText(name + '，准备好了吗')
    await btn('本人同意，继续').click()
    for (let i = 1; i <= 3; i++) {
      await expect(page.getByText('校准句 ' + i + ' / 3')).toBeVisible()
      await btn('开始校准').click()
    }
    await expect(dialog).toContainText('已完成本人的 3 句校准')
    await expect(dialog.getByRole('button', {name: '测试认人'})).toHaveCount(0)
    await expect(dialog).toContainText('不保存录音')
    await btn('确认保存').click()
    await expect(dialog).toHaveCount(0)
    await expect(member(name)).toBeVisible()
  }
  await btn('登记声纹').click()
  await expect(btn('逐人登记')).toHaveAttribute('aria-pressed', 'true')
  await expect(dialog).toContainText('ERes2NetV2 加强版')
  await expect(dialog.getByRole('textbox')).toHaveCount(1)
  await page.getByLabel('成员 A 显示名').fill('小文')
  await enroll('小文')
  await expect(page.getByRole('status')).toContainText('至少 2 人')
  await btn('测试认人').click()
  await expect(dialog).toContainText('只能验证声音是否像本人')
  await btn('选择 小文').click()
  await btn('开始测试').click()
  await expect(dialog.getByRole('status')).toContainText('本轮匹配 1/1 句 · 匹配率 100%')
  await expect(dialog).toContainText('相似度')
  await expect(dialog).not.toContainText('分差')
  await btn('结束').click()
  await expect(dialog).toHaveCount(0)
  await page.reload()
  await expect(member('小文')).toBeVisible()
  await btn('登记声纹').click()
  await page.getByLabel('成员 B 显示名').fill('小安')
  await enroll('小安')
  await expect(page.getByText('已校准', { exact: true })).toBeVisible()
  await expect(member('小安')).toContainText('已登记')
  await btn('测试认人').click()
  await expect(btn('选择 小安')).toBeVisible()
  await btn('结束').click()
  await expect(dialog).toHaveCount(0)
  await member('小文').getByRole('button', { name: '重录' }).click()
  await expect(dialog.getByRole('textbox')).toHaveCount(1)
  await expect(dialog).not.toContainText('小安')
  await enroll('小文')
  await expect(member('小安')).toBeVisible()
  // Clear the synthetic roster through the UI before the next group enrollment.
  for (const name of ['小文', '小安']) {
    await btn('撤销声纹 ' + name).click()
    await btn('确认撤销').click()
    await expect(dialog).toHaveCount(0)
    await expect(member(name)).toHaveCount(0)
  }
  await expect(page.locator('.member-row')).toHaveCount(0)
})

test('mobile • enrollment, per-speaker accuracy, rename and revoke', async ({ page, context }) => {
  const btn = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  const table = dialog.getByRole('table', { name: '本轮识别准确率' })
  const cells = (name: string) => table.getByRole('row').filter({ hasText: name }).locator('th, td')
  await page.setViewportSize({ width: 375, height: 780 })
  await page.goto('/#family')
  await btn('登记声纹').click()
  await expect(dialog).toContainText('ERes2NetV2 加强版')
  await btn('整组登记').click()
  await page.getByLabel('成员 A 显示名').fill('小舟')
  await page.getByLabel('成员 B 显示名').fill('阿禾')
  await btn('下一步，确认朗读').click()
  async function calibrate() {
    for (const name of ['小舟', '阿禾']) {
      await expect(dialog).toContainText(name + '，准备好了吗')
      await btn('本人同意，继续').click()
      for (let i = 1; i <= 3; i++) {
        await expect(page.getByText('校准句 ' + i + ' / 3')).toBeVisible()
        await btn('开始校准').click()
      }
    }
  }
  await calibrate()
  await expect(dialog).toContainText('小舟 · 通过 3/3 句')
  await expect(dialog).toContainText('阿禾 · 通过 3/3 句')
  // Testing immediately after calibration also works before the roster is saved.
  await btn('选择 阿禾').click()
  await dialog.getByRole('button', { name: '测试认人', exact: true }).click()
  await expect(cells('阿禾')).toHaveText([/阿禾/, '0/1', '1', '0', '0%'])
  await btn('确认保存').click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('小舟', { exact: true })).toBeVisible()
  await btn('测试认人').click()
  await expect(btn('开始测试')).toBeDisabled()
  await btn('选择 小舟').click()
  await btn('开始测试').click()
  await expect(dialog).toContainText('相似度')
  await expect(dialog).toContainText('分差')
  await expect(cells('小舟')).toHaveText([/小舟/, '1/1', '0', '0', '100%'])
  await expect(cells('阿禾')).toHaveText([/阿禾/, '0/0', '0', '0', '—'])

  // Same prediction (A) on the second probe, followed by an unknown and a correct B.
  await btn('选择 阿禾').click()
  await btn('再试一次').click()
  await expect(cells('阿禾')).toHaveText([/阿禾/, '0/1', '1', '0', '0%'])
  await btn('再试一次').click()
  await expect(cells('阿禾')).toHaveText([/阿禾/, '0/2', '1', '1', '0%'])
  await btn('再试一次').click()
  await expect(cells('阿禾')).toHaveText([/阿禾/, '1/3', '1', '1', '33.3%'])
  await expect(dialog).toContainText('认对 2/4 句')
  await expect(dialog).toContainText('50%')
  for (const width of [1180, 768, 430, 375, 320]) {
    await page.setViewportSize({ width, height: 780 })
    expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
  }
  await btn('不计分').click()
  await btn('再试一次').click()
  await expect(dialog).toContainText('未识别到已登记成员')
  await expect(cells('小舟')).toHaveText([/小舟/, '1/1', '0', '0', '100%'])
  await expect(cells('阿禾')).toHaveText([/阿禾/, '1/3', '1', '1', '33.3%'])
  await btn('结束').click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('table')).toHaveCount(0)

  await btn('测试认人').click()
  await btn('选择 阿禾').click()
  await btn('开始测试').click()
  await expect(cells('阿禾')).toHaveText([/阿禾/, '0/1', '1', '0', '0%'])
  await expect(cells('小舟').last()).toHaveText('—')
  await btn('结束').click()

  await expect(dialog).toHaveCount(0)
  await page.getByRole('button', { name: '重录', exact: true }).first().click()
  await expect(dialog).toContainText('只需本人到场')
  await expect(dialog.getByRole('textbox')).toHaveCount(1)
  await btn('关闭').click()

  const other = await context.newPage()
  await other.goto('/#family')
  await other.getByRole('button', { name: '撤销声纹 小舟' }).click()
  await expect(other.getByRole('dialog')).toContainText('撤销后需重新校准才能区分说话人')
  await btn('修改显示名 小舟').click()
  await page.getByLabel('显示名', { exact: true }).fill('小岚')
  await btn('保存').click()
  await expect(btn('修改显示名 小岚')).toBeVisible()
  await expect(other.getByRole('dialog')).toHaveCount(0)
  await other.close()
  await page.reload()
  await btn('撤销声纹 小岚').click()
  await btn('确认撤销').click()
  await expect(page.getByText('小岚', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('status')).toContainText('声纹尚未完成全员校准')
  await btn('登记声纹').click()
  await btn('整组登记').click()
  await expect(page.getByLabel('成员 B 显示名')).toHaveValue('阿禾')
  await btn('添加成员').click()
  await page.getByLabel('成员 C 显示名').fill('小川')
  await btn('移除成员 A').click()
  await expect(page.getByLabel('成员 C 显示名')).toHaveValue('小川')
  await expect(page.getByLabel('成员 A 显示名')).toHaveCount(0)
})
test('layouts from 320px to laptop widths', async ({ page }) => {
  await page.goto('/')
  for (const width of [320, 375, 430, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 830 })
    for (const name of ['总览', '家庭记忆', '声纹设置', '语音识别']) {
      await page.getByRole('link', { name }).click()
      await expect(page.getByRole('heading', { level: 1 })).toBeVisible()
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    }
  }
})
