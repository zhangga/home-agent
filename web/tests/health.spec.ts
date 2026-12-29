import { expect, test } from '@playwright/test'

const endpoint = '/api/health/room'
const headers = { Origin: 'http://127.0.0.1:18436' }

test('自检 • 独立选择微信接收人，刷新保留，暂停监听时不报错', async ({ page }) => {
  await page.goto('/')
  const open = page.getByRole('button', { name: /自检 ·/ })
  const dialog = page.getByRole('dialog')
  try {
    await expect(open).toContainText('6 项正常')
    await open.click()
    await expect(dialog).toContainText('暂无异常或漏响记录')
    await expect(dialog.locator('.health-checks span')).toHaveCount(6)
    await dialog.getByRole('button', { name: '立即自检' }).click()
    const choice = dialog.getByLabel('微信通知接收人')
    await expect(choice.locator('option')).toHaveText(['关闭通知', '小舟'])
    await choice.selectOption({ label: '小舟' })
    await dialog.getByRole('button', { name: '保存设置' }).click()
    await expect(dialog.getByRole('status')).toContainText('已保存')
    await page.reload()
    await open.click()
    await expect(choice).toHaveValue('dad')
    await choice.selectOption('')
    await dialog.getByRole('button', { name: '保存设置' }).click()
    await expect(dialog.getByRole('status')).toContainText('已关闭微信通知')
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await page.getByRole('button', { name: '暂停监听' }).click()
    await expect(open).toContainText('已暂停')
    await page.getByRole('button', { name: '恢复监听' }).click()
    await expect(open).toContainText('6 项正常')
  } finally {
    await page.request.post(endpoint, { data: { action: 'notifications', member_id: '' }, headers })
    const resume = page.getByRole('button', { name: '恢复监听' })
    if (await resume.isVisible()) await resume.click()
  }
})

test('自检 • 异常、恢复和漏响历史可读，小屏不溢出', async ({ page }) => {
  const body = await (await page.request.get(endpoint)).json()
  body.status = 'fault'
  body.checks[0].ok = body.checks[1].ok = false
  const now = Date.now() / 1000
  body.incidents = [
    { started_at: now - 350, faults: ['收音中断', '音箱未就绪'], alert: 'queued', repaired_at: now - 320 },
    { started_at: now - 3900, faults: ['语音连接无响应'], alert: 'queued', recovered_at: now - 3300, recovery: 'queued' },
  ]
  body.missed = [
    { kind: 'alarm', fire_at: now - 23, reason: 'output', result: 'pending' },
    { kind: 'timer', fire_at: now - 3600, reason: 'interrupted', result: 'weixin' },
  ]
  await page.route('**' + endpoint, route => route.fulfill({ json: body }))
  await page.goto('/')
  await page.getByRole('button', { name: /自检 · 2 项异常/ }).click()
  const ui = page.getByRole('dialog')
  await expect(ui).toContainText('收音中断、音箱未就绪')
  await expect(ui).toContainText('已恢复')
  await expect(ui).toContainText('恢复通知已提交微信')
  await expect(ui).toContainText('待补报')
  await expect(ui).toContainText('微信已提交')
  for (const width of [320, 375, 540, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 780 })
    expect(await ui.evaluate(el => [el, ...el.querySelectorAll('div, span, button, li, select')].filter(item =>
      item.scrollWidth > item.clientWidth + 1 || item.getBoundingClientRect().right > innerWidth
    ).map(item => [item.className, item.scrollWidth, item.clientWidth])), String(width)).toEqual([])
  }
})

test('自检 • 获取失败不沿用先前的正常结论，允许重新检查', async ({ page }) => {
  await page.goto('/')
  const open = page.getByRole('button', { name: /自检 ·/ })
  await expect(open).toContainText('6 项正常')
  await page.route('**' + endpoint, route => route.abort())
  await open.click()
  const ui = page.getByRole('dialog')
  await expect(ui).toContainText('未获取最新结果')
  await expect(ui.getByLabel('微信通知接收人')).toBeDisabled()
  await page.unroute('**' + endpoint)
  await ui.getByRole('button', { name: '立即自检' }).click()
  await expect(ui).toContainText('6 项正常')
})
