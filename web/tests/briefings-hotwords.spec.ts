import { expect, test } from '@playwright/test'

test('briefings tab configures city, morning preview, bedtime push and responsive layout', async ({ page }) => {
  await page.goto('/#memory')
  await expect(page.getByRole('heading', { name: '家庭记忆与协同' })).toBeVisible()

  // Seed one shopping list item so morning & bedtime previews have guaranteed incremental content offline
  await page.getByLabel('物品名称').fill('苹果')
  await page.getByRole('button', { name: '添加' }).click()
  await expect(page.getByText('苹果', { exact: true })).toBeVisible()

  // Switch to 早晚简报 tab
  await page.getByRole('tab', { name: /早晚简报/ }).click()
  await expect(page.getByRole('heading', { name: '早晚简报与天气设置' })).toBeVisible()

  // Update city
  const cityInput = page.getByLabel('天气城市')
  await cityInput.fill('杭州')
  await page.getByRole('button', { name: '保存城市' }).click()
  await expect(page.getByText('当前城市：杭州')).toBeVisible()

  // Enable morning list summary so morning speech text is non-empty even offline
  await page.getByLabel('买菜/共享清单摘要').check()
  await expect(page.getByText(/买菜清单还有苹果/)).toBeVisible()

  // Browser Web Audio preview works under strict CSP (no alerts)
  await page.getByRole('button', { name: '本机试听晨报' }).click()
  await expect(page.getByRole('button', { name: '停止试听晨报' })).toBeVisible()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button', { name: '停止试听晨报' }).click()

  // Update bedtime time & verify manual WeChat push
  await page.getByLabel('睡前推送时间').fill('21:15')
  await page.getByRole('button', { name: '保存时间' }).click()
  await expect(page.getByLabel('睡前推送时间')).toHaveValue('21:15')
  await expect(page.locator('.bf-pre')).toContainText('苹果')

  await page.getByRole('button', { name: '立即发一次到微信' }).click()
  await expect(page.getByText(/已提交睡前汇总至/)).toBeVisible()

  // Responsive layout check across 320px..1440px
  for (const width of [320, 375, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 860 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    expect(overflow, '早晚简报页宽度 ' + width + ' 出现横向溢出').toBe(false)
  }

  // Restore defaults & cleanup
  await cityInput.fill('北京')
  await page.getByRole('button', { name: '保存城市' }).click()
  await page.getByLabel('买菜/共享清单摘要').uncheck()
  await page.getByRole('tab', { name: /共享清单/ }).click()
  await page.getByLabel('删除 苹果').click()
})

test('speech page edits local hotwords and syncs member aliases cleanly', async ({ page }) => {
  await page.goto('/#speech')
  const panel = page.getByRole('region', { name: '家庭本地热词表' })
  await expect(panel).toBeVisible()

  const editor = panel.getByLabel('本地热词编辑框')
  await editor.fill('# 自定义地名\n东门\n取快递\n')
  await panel.getByRole('button', { name: '保存热词' }).click()
  await expect(panel.getByText(/已保存 2 个有效热词/)).toBeVisible()
  await expect(panel.getByLabel('已生效热词列表')).toContainText('东门')
  await expect(panel.getByLabel('已生效热词列表')).toContainText('取快递')

  // One-click sync from household members (小舟/爸爸/小米/宝宝)
  await panel.getByRole('button', { name: /同步成员称呼/ }).click()
  await expect(panel.getByText(/已从成员档案同步/)).toBeVisible()
  await expect(panel.getByLabel('已生效热词列表')).toContainText('小舟')
  await expect(panel.getByLabel('已生效热词列表')).toContainText('小米')

  // Reload persists edited & synced hotwords
  await page.reload()
  await expect(panel.getByLabel('已生效热词列表')).toContainText('小舟')
  await expect(panel.getByLabel('已生效热词列表')).toContainText('东门')

  // Responsive layout check
  for (const width of [320, 375, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 860 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    expect(overflow, '语音识别页热词宽度 ' + width + ' 出现横向溢出').toBe(false)
  }
})
