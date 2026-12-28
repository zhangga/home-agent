import { expect, test } from '@playwright/test'

test('配置说明 • 麦克实际运行的模型无需配置前缀，运行信息缺失时不推断 agy', async ({ page }) => {
  let agent = { runtime: 'agy', model: 'example-agy-medium', runtimeSource: 'live' }
  await page.route('**/api/household', route => route.fulfill({
    json: { instances: [{ id: 'homeagent', displayName: '麦克', channel: 'home-voice', ...agent }] },
  }))
  await page.goto('/#guide')
  const box = page.getByLabel('本机当前实例模型速览')
  await expect(box).toContainText(agent.model)
  await expect(box).not.toContainText('缺少 agy: 前缀')
  agent = { runtime: 'agy', model: 'agy', runtimeSource: 'config' }
  await box.getByRole('button', { name: '刷新' }).click()
  await expect(box).toContainText('agy')
  await expect(box).not.toContainText('缺少 agy: 前缀')
  agent = { runtime: 'agy', model: 'example-fast-low', runtimeSource: 'config' }
  await box.getByRole('button', { name: '刷新' }).click()
  await expect(box).toContainText('缺少 agy: 前缀')
  agent = { runtime: 'codex', model: 'current-model', runtimeSource: 'config' }
  await box.getByRole('button', { name: '刷新' }).click()
  await expect(box).toContainText('current-model')
  await expect(box).not.toContainText('前缀')
  agent = { runtime: '', model: '', runtimeSource: 'unknown' }
  await box.getByRole('button', { name: '刷新' }).click()
  await expect(box).toContainText('Runtime：未知')
  await expect(box).not.toContainText('agy')
})

test('配置说明 • 顶栏与各页入口可达、展示实时实例核对且多端无溢出无重叠', async ({ page }) => {
  await page.goto('/')

  // Top-bar link opens #guide
  await page.locator('header a.guide-entry').click()
  await expect(page).toHaveURL(/#guide$/)
  await expect(page.getByRole('heading', { name: '配置与使用说明', level: 1 })).toBeVisible()

  // All 4 key sections are visible
  await expect(page.getByRole('heading', { name: /模型和推理等级在哪设置/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /homeagent 本身需要配置模型吗/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /角色定位.*家庭成员档案/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: '常见问题速查' })).toBeVisible()

  const registration = page.getByRole('note', { name: '注册与更新麦克' })
  await expect(registration).toContainText('--runtime codex')
  await expect(registration).toContainText('--runtime agy')
  await expect(registration).toContainText('优先沿用麦克当前使用的运行时和模型')
  await expect(registration).toContainText('离线时沿用配置文件中的值')
  await expect(registration).toContainText('不会切换运行时或模型')
  const commands = page.getByLabel('常用终端命令')
  await expect(commands).toContainText('setup-mike --runtime codex --model "模型ID" --dry-run')
  await expect(commands).toContainText('setup-mike --dry-run')
  await expect(commands).not.toContainText('agy models')
  await expect(page.locator('#faq')).not.toContainText('agy models')

  // Live instance summary detects missing agy: prefix on fixture `alice` while keeping `homeagent` clean
  const liveBox = page.getByLabel('本机当前实例模型速览')
  await expect(liveBox).toContainText('小舟助手')
  await expect(liveBox).toContainText('缺少 agy: 前缀')
  await expect(liveBox).toContainText('麦克')
  await expect(liveBox).toContainText('agy:example-fast-low')

  // Contextual links from #qa-model and #members also jump cleanly to #guide
  await page.goto('/#qa-model')
  await page.getByRole('region', { name: '标准 SuperAgent 实例' }).getByRole('link', { name: '配置说明' }).click()
  await expect(page).toHaveURL(/#guide$/)

  await page.goto('/#members')
  await page.getByRole('link', { name: '填写说明' }).click()
  await expect(page).toHaveURL(/#guide$/)

  // Responsive layout check: zero horizontal overflow and zero header overlap
  for (const width of [320, 375, 430, 761, 820, 920, 1024, 1150, 1250, 1440]) {
    await page.setViewportSize({ width, height: 860 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    expect(overflow, '窗口宽度 ' + width + ' 出现横向溢出').toBe(false)
    if (width >= 761) {
      const overlap = await page.evaluate(() => {
        const logo = document.querySelector('header .logo')?.getBoundingClientRect()
        const nav = document.querySelector('header nav')?.getBoundingClientRect()
        const tools = document.querySelector('header .top-tools')?.getBoundingClientRect()
        return Boolean(
          (logo && nav && logo.right > nav.left + 1)
          || (nav && tools && nav.right > tools.left + 1)
        )
      })
      expect(overlap, '窗口宽度 ' + width + ' 顶栏元素重叠').toBe(false)
    }
  }
})
