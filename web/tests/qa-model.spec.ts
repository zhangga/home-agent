import { expect, test, type Page } from '@playwright/test'

const desktop = 'http://127.0.0.1:18436/'
const settings = desktop + '#qa-model'
const wakeUrl = desktop + 'api/wake'
const wakeSwitch = (page: Page) => page.getByRole('switch', { name: '常驻唤醒' })

const ready = {
  enabled: true,
  state: 'ready',
  detail: '已连接 XVF3800 与标准麦克实例',
  names: ['麦克'],
  followupSeconds: 12,
  agent: {
    instance: 'homeagent',
    runtime: 'codex',
    model: 'example-codex-model',
    runtimeSource: 'live',
    ready: true,
    session: {
      auto_reset: { enabled: true, reset_hour: 4, idle_reset_minutes: 30, max_turns: 20, max_tokens: 80000 },
      turns_since_reset: 6,
      last_input_tokens: 34200,
      current_epoch: 2,
      last_reset_at: '2026-12-27T04:00:05+08:00',
      last_reset_reason: 'daily',
      reset_count: 1,
    },
  },
  activeTimers: 1,
  history: [
    { time: '12:01:23', speaker: '爸爸', text: '明天天气怎么样', status: '重新唤醒，已中断', ms: null, qaMs: null },
    { time: '12:01:10', speaker: '爸爸', text: '把鸡蛋加到买菜清单里', status: '已回答（爸爸）', ms: 3560, qaMs: 1990 },
    { time: '12:00:49', speaker: '妈妈', text: '孩子医保卡在哪儿', status: '已回答（妈妈）', ms: 4040, qaMs: 2890 },
  ],
}
const off = {
  enabled: false,
  state: 'off',
  detail: '已关闭唤醒',
  names: ['麦克'],
  followupSeconds: 12,
  agent: ready.agent,
  activeTimers: 0,
  history: [],
}

test.beforeEach(async ({ page }) => {
  await page.route(wakeUrl, (route) => route.fulfill({ json: ready }))
})

test('尚未注册麦克时，示例要求明确选择运行时和模型并先预览', async ({ page }) => {
  await page.route('**/api/household', route => route.fulfill({ json: { instances: [] } }))
  await page.goto(settings)
  const card = page.getByRole('region', { name: '标准 SuperAgent 实例' })
  await expect(card).toContainText('尚未检测到')
  await expect(card).toContainText('--runtime agy')
  await expect(card).toContainText('setup-mike --runtime codex --model "模型ID" --dry-run')
  await expect(card).toContainText('ovsa start homeagent')
  await expect(card).not.toContainText('example-fast-low')
})

test('语音与播报 • 展示标准麦克实例状态、无旧模型选择框且多端宽度无溢出', async ({ page }) => {
  await page.goto(desktop)
  await page.getByRole('link', { name: '语音与播报' }).click()
  await expect(page).toHaveURL(settings)
  await expect(page.getByRole('heading', { name: '语音与播报', level: 1 })).toBeVisible()
  await expect(page.getByText('API 直连')).toHaveCount(0)

  const wake = page.getByRole('region', { name: '常驻唤醒' })
  await expect(wake).toContainText('麦克 · 标准 SuperAgent')
  await expect(wake).toContainText('标准实例 · codex · example-codex-model')
  await expect(wake).toContainText('已就绪')
  await expect(wake).toContainText('计时器与闹钟共 1 个')
  await expect(wake).toContainText('也可以先叫“麦克”，听到“我在”后，6 秒内开口提问。')
  await expect(wake).toContainText('12 秒内全家人可直接接力追问')

  const instanceCard = page.getByRole('region', { name: '标准 SuperAgent 实例' })
  await expect(instanceCard).toContainText('麦克（homeagent）')
  await expect(instanceCard).toContainText('codex')
  await expect(instanceCard).toContainText('example-codex-model')
  await expect(instanceCard).not.toContainText('agy:example-fast-low')
  await expect(instanceCard).toContainText('home-voice')
  await expect(instanceCard).toContainText('本轮会话 6 轮')
  await expect(instanceCard).toContainText('约 34.2k tokens')
  await expect(instanceCard).toContainText('每日 04:00')

  let resetCalls = 0
  await page.route(desktop + 'api/wake/reset-session', async (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['content-type']).toBe('application/json')
    resetCalls++
    await route.fulfill({
      json: {
        ok: true,
        thread_id: 'thread-new-1',
        text: '已开启新会话：thread-new-1',
        session: {
          auto_reset: { enabled: true, reset_hour: 4, idle_reset_minutes: 30, max_turns: 20, max_tokens: 80000 },
          turns_since_reset: 0,
          last_input_tokens: null,
          current_epoch: 3,
          last_reset_at: '2026-12-27T12:10:00+08:00',
          last_reset_reason: 'manual',
          reset_count: 2,
        },
      },
    })
  })
  await instanceCard.getByRole('button', { name: '重置会话' }).click()
  await expect(instanceCard).toContainText('已静默开启新会话')
  await expect(instanceCard).toContainText('本轮会话 0 轮')
  expect(resetCalls).toBe(1)

  // Auto-reset switch defaults ON and can be toggled OFF / ON via PUT /api/wake/auto-reset
  const autoResetWrites: boolean[] = []
  let autoResetEnabled = true
  const currentSession = () => ({
    auto_reset: { enabled: autoResetEnabled, reset_hour: 4, idle_reset_minutes: 30, max_turns: 20, max_tokens: 80000 },
    turns_since_reset: 0,
    last_input_tokens: null,
    current_epoch: 3,
    last_reset_at: '2026-12-27T12:10:00+08:00',
    last_reset_reason: 'manual',
    reset_count: 2,
  })
  await page.route(wakeUrl, (route) => route.fulfill({
    json: { ...ready, agent: { ...ready.agent, session: currentSession() } },
  }))
  await page.route(desktop + 'api/wake/auto-reset', async (route) => {
    expect(route.request().method()).toBe('PUT')
    expect(route.request().headers()['content-type']).toBe('application/json')
    const body = route.request().postDataJSON()
    autoResetEnabled = body.enabled
    autoResetWrites.push(autoResetEnabled)
    await route.fulfill({
      json: {
        ok: true,
        enabled: autoResetEnabled,
        session: currentSession(),
      },
    })
  })
  const autoResetSwitch = instanceCard.getByRole('switch', { name: '自动重置客厅会话' })
  await expect(autoResetSwitch).toBeChecked()
  await autoResetSwitch.click()
  await expect(autoResetSwitch).not.toBeChecked()
  await expect(instanceCard).toContainText('已关闭自动重置')
  await autoResetSwitch.click()
  await expect(autoResetSwitch).toBeChecked()
  expect(autoResetWrites).toEqual([false, true])

  for (const width of [320, 375, 430, 761, 820, 1024, 1440]) {
    await page.setViewportSize({ width, height: 860 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)
    expect(overflow, '窗口宽度 ' + width).toBe(false)
  }
})

test('麦克切换运行时和模型后两处同步更新，断开时标出配置值或未知', async ({ page }) => {
  let agent = ready.agent
  let offline = false
  await page.route(wakeUrl, route => offline
    ? route.fulfill({ status: 503, json: { error: '不可用' } })
    : route.fulfill({ json: { ...ready, agent } }))
  await page.goto(settings)
  const wake = page.getByRole('region', { name: '常驻唤醒' })
  const card = page.getByRole('region', { name: '标准 SuperAgent 实例' })
  await expect(card).toContainText(agent.model)

  agent = { ...agent, runtime: 'agy', model: 'gemini-' + 'x'.repeat(80) }
  for (const region of [wake, card]) {
    await expect(region).toContainText(agent.model)
    await expect(region).toContainText('agy')
    await expect(region).not.toContainText('codex')
  }
  await page.setViewportSize({ width: 320, height: 860 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)).toBe(false)

  agent = { ...agent, ready: false, runtimeSource: 'config', model: 'example-fast-low' }
  await expect(wake).toContainText('配置值 · agy · example-fast-low')
  await expect(card).toContainText('配置模型')
  await expect(card).not.toContainText('当前模型')
  await expect(card.getByRole('button', { name: '重置会话' })).toBeDisabled()

  agent = { ...agent, runtimeSource: 'unknown', runtime: '', model: '' }
  for (const region of [wake, card]) {
    await expect(region).toContainText('未知')
    await expect(region).not.toContainText('agy')
  }

  agent = ready.agent
  await expect(card).toContainText(agent.model)
  offline = true
  await expect(wake).toContainText('状态未知')
  await expect(card).not.toContainText(agent.model)
  await expect(wake).not.toContainText(agent.model)
  offline = false
  await expect(wake).toContainText(agent.model)
  await expect(card).toContainText(agent.model)
})

test('常驻唤醒 • 独立开关与最近问答记录', async ({ page }) => {
  let enabled = false
  const writes: object[] = []
  await page.route(wakeUrl, async (route) => {
    const req = route.request()
    if (req.method() === 'PUT') {
      expect(req.headers()['content-type']).toBe('application/json')
      const update = req.postDataJSON()
      writes.push(update)
      enabled = update.enabled
    }
    await route.fulfill({ json: enabled ? ready : off })
  })
  await page.goto(settings)
  const toggle = wakeSwitch(page)
  await expect(toggle).toBeEnabled()
  await expect(toggle).not.toBeChecked()
  await expect(page.getByText(/还没有问答记录/)).toBeVisible()
  await toggle.click()
  await expect(toggle).toBeChecked()
  await expect(page.getByText('等待唤醒')).toBeVisible()
  const results = page.getByRole('row')
  await expect(results).toHaveCount(4)
  await expect(results.nth(2)).toContainText('爸爸')
  await expect(results.nth(2)).toContainText('把鸡蛋加到买菜清单里')
  await expect(results.nth(2)).toContainText('3.56 秒')
  await expect(results.nth(2)).toContainText('1.99 秒')
  await expect(results.nth(3)).toContainText('妈妈')
  await expect(results.nth(3)).toContainText('孩子医保卡在哪儿')
  await expect(results.nth(3).locator('.slow')).toHaveText('4.04 秒')
  await page.getByText('查看常用说法').click()
  await expect(page.getByText(/倒计时 8 分钟/)).toBeVisible()
  await expect(page.getByText(/5 秒内喊“取消”立即撤回/)).toBeVisible()
  await toggle.click()
  await expect(toggle).not.toBeChecked()
  expect(writes).toEqual([{ enabled: true }, { enabled: false }])
})

test('常驻唤醒 • 关闭时也能改名、添加和移除名字，例句跟随第一个名字', async ({ page }) => {
  let names = off.names
  const writes: object[] = []
  await page.route(wakeUrl, async (route) => {
    if (route.request().method() === 'PUT') {
      const update = route.request().postDataJSON()
      writes.push(update)
      names = update.names
    }
    await route.fulfill({ json: { ...off, names } })
  })
  await page.goto(settings)
  const edit = page.getByRole('button', { name: '编辑名字' })
  const dialog = page.getByRole('dialog')
  const first = dialog.getByRole('textbox', { name: '唤醒名字 1' })
  const submit = dialog.getByRole('button', { name: '保存名字' })
  await edit.click()
  await expect(first).toHaveValue('麦克')
  await first.fill('阿乐')
  await dialog.getByRole('button', { name: '添加名字' }).click()
  await dialog.getByRole('textbox', { name: '唤醒名字 2' }).fill('小星')
  await submit.click()
  await expect(dialog).not.toBeVisible()
  await expect(page.getByText('“阿乐，把鸡蛋加到买菜清单里”')).toBeVisible()
  await expect(page.getByText('小星', { exact: true })).toBeVisible()
  await page.reload()
  await edit.click()
  await dialog.getByRole('button', { name: '移除名字 1' }).click()
  await expect(first).toHaveValue('小星')
  await submit.click()
  await expect(page.getByText('“小星，把鸡蛋加到买菜清单里”')).toBeVisible()
  expect(writes).toEqual([{ names: ['阿乐', '小星'] }, { names: ['小星'] }])
})

test('常驻唤醒 • 不能保存重复名字，轮询和保存失败都不覆盖草稿', async ({ page }) => {
  await page.route(wakeUrl, (route) => route.request().method() === 'PUT'
    ? route.fulfill({ status: 503, json: { error: '未能保存名字' } })
    : route.fulfill({ json: ready }))
  await page.clock.install()
  await page.goto(settings)
  const edit = page.getByRole('button', { name: '编辑名字' })
  const dialog = page.getByRole('dialog')
  const second = dialog.getByRole('textbox', { name: '唤醒名字 2' })
  const submit = dialog.getByRole('button', { name: '保存名字' })
  await edit.click()
  await dialog.getByRole('button', { name: '添加名字' }).click()
  await second.fill('麦克')
  await expect(submit).toBeDisabled()
  await second.fill('麦克同学')
  await expect(submit).toBeDisabled()
  await expect(dialog.getByRole('alert')).toContainText('只需保留一条')
  await second.fill('小星')
  await page.clock.fastForward(2000)
  await submit.click()
  await expect(dialog.getByRole('alert')).toContainText('未能保存名字')
  await expect(second).toHaveValue('小星')
  await dialog.getByRole('button', { name: '取消' }).click()
  await edit.click()
  await expect(dialog.getByRole('textbox')).toHaveCount(1)
})

test('常驻唤醒 • 切换期间暂停轮询，离开页面后停止轮询', async ({ page }) => {
  let gets = 0
  let finish!: () => void
  const sending = new Promise<void>((resolve) => { finish = resolve })
  await page.route(wakeUrl, async (route) => {
    if (route.request().method() === 'PUT') {
      await sending
      await route.fulfill({ json: ready })
      return
    }
    gets++
    await route.fulfill({ json: gets === 1 ? off : { ...ready, state: 'speaking', detail: '回答正通过 Wi-Fi 发送到音箱' } })
  })
  await page.clock.install()
  await page.goto(settings)
  const toggle = wakeSwitch(page)
  await toggle.click()
  await expect(toggle).toBeDisabled()
  await page.clock.fastForward(2000)
  expect(gets).toBe(1)
  finish()
  await expect(page.getByText('正在播报')).toBeVisible()
  await page.getByRole('link', { name: '声纹设置' }).click()
  await expect(toggle).toHaveCount(0)
  const before = gets
  await page.clock.fastForward(4000)
  expect(gets).toBe(before)
})
