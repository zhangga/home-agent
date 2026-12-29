import { expect, test, type Page } from '@playwright/test'

async function intake(page: Page, entries: object[]) {
  const response = await page.request.post('/api/household/intake', {
    headers: { Origin: new URL(page.url()).origin },
    data: { action: 'save', confirmed: true, entries },
  })
  expect(response.ok()).toBeTruthy()
  return response.json()
}

test('按站显示取件码、自动隐藏、按核对时的编号取件', async ({ page }) => {
  await page.goto('/#memory')
  const first = { kind: 'pickup', station: '测试东门驿站', code: 'X-00-0716' }
  await intake(page, [first, { ...first, code: '0916', deadline: '2020-01-12' },
    { ...first, station: '测试西门驿站', code: 'X-03-5521', deadline: '2030-06-13T16:00' }])
  await page.reload()
  await page.getByRole('tab', { name: '快递取件' }).click()
  const panel = page.getByRole('region', { name: '快递取件' })
  const east = panel.getByRole('article', { name: first.station })
  const west = panel.getByRole('article', { name: '测试西门驿站' })
  await expect(east).toContainText('已过取件期限')
  await expect(west).toContainText('2030-06-13 16:00')
  await expect(panel).not.toContainText(first.code)
  const snap = await page.request.get('/api/household')
  expect(await snap.text()).not.toContain(first.code)
  const show = east.getByRole('button', { name: '显示取件码' })
  await show.click()
  await expect(east).toContainText(first.code)
  await expect(panel).not.toContainText('X-03-5521')
  // A global fake clock would also fire the WebSocket heartbeat timeout.
  await expect(east).not.toContainText(first.code, { timeout: 36000 })
  await show.click()
  await expect(east).toContainText(first.code)
  for (const width of [320, 768, 1280]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
  }
  await page.getByRole('tab', { name: '物品位置' }).click()
  await page.getByRole('tab', { name: '快递取件' }).click()
  await expect(east).not.toContainText(first.code)
  await east.getByRole('button', { name: '本站已取完' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('共 2 件')
  await intake(page, [{ ...first, code: '09-021' }])
  await dialog.getByRole('button', { name: '确认已取' }).click()
  await expect(panel).toContainText('已取 2 件快递')
  await expect(east).toContainText('1 件')
  await show.click()
  await expect(east).toContainText('09-021')
  await east.getByRole('button', { name: '已取', exact: true }).click()
  await dialog.getByRole('button', { name: '确认已取' }).click()
  await expect(east).toHaveCount(0)
  const remove = west.getByRole('button', { name: /删除第/ })
  await remove.click()
  await dialog.getByRole('button', { name: '取消' }).click()
  await expect(west).toBeVisible()
  await remove.click()
  await dialog.getByRole('button', { name: '确认删除' }).click()
  await expect(west).toHaveCount(0)
})

test('录入同站同码不会重复，已取后新包裹需要再确认', async ({ page }) => {
  await page.goto('/#memory')
  await page.getByRole('tab', { name: '快递取件' }).click()
  const panel = page.getByRole('region', { name: '快递取件' })
  const station = '测试楼下快递柜'
  const locker = panel.getByRole('article', { name: station })
  async function add() {
    await panel.getByLabel('取件点', { exact: true }).fill(station)
    await panel.getByLabel('取件码', { exact: true }).fill('009733')
    await panel.getByLabel('截止日期（可选）').fill('2030-08-05')
    await panel.getByLabel('截止时间（可选）').fill('19:00')
    await panel.getByRole('button', { name: '登记快递' }).click()
  }
  await add()
  await expect(locker).toContainText('2030-08-05 19:00')
  await add()
  await expect(panel).toContainText('这件快递已在待取清单中')
  await locker.getByRole('button', { name: '已取', exact: true }).click()
  await page.getByRole('button', { name: '确认已取' }).click()
  await expect(locker).toHaveCount(0)
  await add()
  await expect(page.getByRole('dialog')).toContainText('过去 7 天')
  await page.getByRole('button', { name: '登记新包裹' }).click()
  await expect(locker).toContainText('2030-08-05 19:00')
  await locker.getByRole('button', { name: /删除第/ }).click()
  await page.getByRole('button', { name: '确认删除' }).click()
  await expect(locker).toHaveCount(0)
})

test('同一药盒保留不同包装日期，可按规格检索并移除单批', async ({ page }) => {
  await page.goto('/#memory')
  const medicine = { kind: 'medicine', item_name: '示例包装', specification: '10g×3袋', expires_on: '2028-03', location: '家庭药箱' }
  await intake(page, [medicine, { ...medicine, expires_on: '2029-04-05' }, medicine])
  await page.reload()
  await page.getByRole('tab', { name: '物品位置' }).click()
  await page.getByLabel('搜索物品').fill('10g×3袋')
  const row = page.locator('.hh-row').filter({ hasText: '示例包装' })
  await expect(row).toContainText('家庭药箱')
  await expect(row).toContainText('包装有效期 2028-03')
  await expect(row).toContainText('包装有效期 2029-04-05')
  await expect(row.getByRole('button', { name: /删除药盒批次/ })).toHaveCount(2)
  await page.setViewportSize({ width: 320, height: 850 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
  for (const expiry of ['2028-03', '2029-04-05']) {
    await row.getByRole('button', { name: '删除药盒批次 示例包装 ' + expiry }).click()
    await page.getByRole('dialog').getByRole('button', { name: '确认删除' }).click()
    await expect(page.getByText('包装有效期 ' + expiry)).toHaveCount(0)
  }
  await expect(row).toHaveCount(0)
})
