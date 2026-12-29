import { expect, test, type Page } from '@playwright/test'

// Use the disposable fixture only, even if the Playwright base URL is overridden.
const desktop = 'http://127.0.0.1:18436'
const phone = 'https://127.0.0.1:18437/'
const mobile = {
  viewport: { width: 390, height: 844 },
  isMobile: true,
  hasTouch: true,
  ignoreHTTPSErrors: true,
}
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const family = (page: Page) => page.getByRole('heading', { name: '声纹设置', exact: true })
const status = async (page: Page) => (await page.request.get(desktop + '/api/phone')).json()

async function invite(mac: Page) {
  await mac.goto(desktop)
  await button(mac, '手机访问').click()
  await button(mac, '开启配对').click()
  await expect(mac.getByRole('img', { name: '手机配对二维码' })).toBeVisible()
  const invitation = await status(mac)
  expect(invitation.status).toBe('pairing')
  expect(invitation.url).toBe(phone)
  expect(/^\d{6}$/.test(invitation.code)).toBe(true)
  expect(Boolean(invitation.token)).toBe(true)
  return invitation
}

test.afterEach(async ({ page }) => {
  await page.request.post(desktop + '/api/phone/stop', { headers: { Origin: desktop }, data: {} })
})

test('Wi-Fi • scan, isolated voice trial and revocation from the Mac', async ({ browser, page }) => {
  const { token } = await invite(page)
  const original = await page.locator('.recording').innerText()
  const device = await browser.newContext(mobile)
  const guest = await browser.newContext(mobile)
  try {
    const app = await device.newPage()
    // Simulate opening the camera link without putting the invitation in the test title or logs.
    await app.evaluate((url) => location.replace(url), phone + '#pair=' + token)
    await expect(family(app)).toBeVisible()
    expect(await app.evaluate(() => location.hash === '#family' && !location.search)).toBe(true)
    await expect(app.getByRole('link', { name: '语音与播报' })).toHaveCount(0)
    await expect(app.getByRole('link', { name: '插件' })).toHaveCount(0)
    await app.evaluate(() => { location.hash = 'plugins' })
    await expect(app.locator('.device')).toBeVisible()
    await expect(app.getByRole('region', { name: 'Home Assistant 插件' })).toHaveCount(0)
    await expect(app.getByRole('link', { name: '成员档案与实例' })).toHaveCount(0)
    await app.getByRole('link', { name: '家庭记忆' }).tap()
    await expect(app.getByRole('heading', { name: '家庭记忆与协同' })).toBeVisible()
    await expect(app.getByRole('tab', { name: '共享资料' })).toHaveCount(0)
    await app.evaluate(() => { location.hash = 'qa-model' })
    await expect(app.locator('.device')).toBeVisible()
    await expect(app.getByRole('heading', { name: '语音与播报' })).toHaveCount(0)
    await expect(app.getByRole('switch', { name: '常驻唤醒' })).toHaveCount(0)
    await app.getByRole('link', { name: '声纹设置' }).tap()
    await expect(family(app)).toBeVisible()
    await expect(button(page, '关闭手机访问')).toBeVisible()
    await expect(page.getByRole('img', { name: '手机配对二维码' })).toHaveCount(0)

    const other = await guest.newPage()
    await other.goto(phone + '#family')
    await expect(other.getByRole('heading', { name: '连接到 Mac' })).toBeVisible()
    await expect(family(other)).toHaveCount(0)
    await expect(other.getByRole('navigation')).toHaveCount(0)
    await expect(other.locator('.member-row, .device, .service-card')).toHaveCount(0)

    await app.getByRole('button', { name: /^(整组登记|登记声纹)$/ }).tap()
    await button(app, '临时试读').tap()
    await expect(app.getByRole('dialog')).toContainText('ERes2NetV2 加强版')
    await button(app, '下一步，确认朗读').tap()
    await expect(button(app, '本人同意，继续')).toBeVisible()
    await expect(page.locator('.banner')).toContainText('操作声纹')
    for (let person = 0; person < 2; person++) {
      await button(app, '本人同意，继续').tap()
      for (let index = 1; index <= 3; index++) {
        await expect(app.getByText('校准句 ' + index + ' / 3')).toBeVisible()
        await button(app, '开始校准').tap()
      }
    }
    await button(app, '不计分').tap()
    await app.getByRole('dialog').getByRole('button', { name: '测试认人', exact: true }).tap()
    await expect(app.getByRole('dialog')).toContainText('相似度')
    await expect(app.getByRole('dialog').getByRole('status')).toContainText('不计分')
    await expect(app.getByRole('dialog')).toContainText('认对 0/0 句')
    await expect(app.getByRole('dialog').getByText('确认保存')).toHaveCount(0)
    await button(page, '关闭手机访问').click()
    await expect.poll(async () => (await status(page)).status).toBe('off')
    await expect(page.locator('.banner')).toHaveCount(0)
    await expect(page.locator('.recording')).toHaveText(original)
    await expect(app.getByRole('dialog')).toHaveCount(0, { timeout: 12000 })
    await expect(family(app)).toHaveCount(0)
  } finally {
    await Promise.all([device.close(), guest.close()])
  }
})

test('Wi-Fi • manual pairing rejects a wrong code, survives reload and supports sign-out', async ({
  browser,
  page,
}) => {
  const { code } = await invite(page)
  const device = await browser.newContext(mobile)
  try {
    const app = await device.newPage()
    await app.goto(phone)
    const input = app.getByLabel('6 位配对码')
    await input.fill(code === '000000' ? '111111' : '000000')
    await button(app, '连接').tap()
    await expect(app.getByRole('alert')).toBeVisible()
    await expect(family(app)).toHaveCount(0)
    expect((await status(page)).status).toBe('pairing')

    await input.fill(code)
    await button(app, '连接').tap()
    await expect(button(app, '已连接')).toBeVisible()
    await expect(button(page, '关闭手机访问')).toBeVisible()
    await app.reload()
    await button(app, '已连接').tap()
    await button(app, '断开连接').tap()
    await expect.poll(async () => (await status(page)).status).toBe('off')
    await expect(button(page, '开启配对')).toBeVisible()
    await expect(button(app, '已连接')).toHaveCount(0)
  } finally {
    await device.close()
  }
})
