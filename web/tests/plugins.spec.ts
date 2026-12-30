import { expect, test, type Page } from '@playwright/test'
import { readFileSync } from 'node:fs'

const fixture = 'http://127.0.0.1:18436'
const api = fixture + '/api/plugins/home_assistant/'
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })

test('插件 • 默认关闭、连接检查、助手授权、容器和插件分别停用', async ({ page }, info) => {
  const events: string[] = []
  let running = false
  page.on('request', req => {
    if (req.url().startsWith(fixture + '/api/plugins')) events.push(req.url().split('/').at(-1)!)
  })
  // Use real fixture settings and mounts. Only the external HA and engine responses are simulated.
  await page.route(api + '*', async route => {
    const action = route.request().url().split('/').at(-1)
    if (action === 'check') return route.fulfill({ json: { code: 'unauthorized', message: '令牌无效或已撤销' } })
    if (action === 'discover') return route.fulfill({ json: {
      code: 'ready', message: 'Home Assistant 已就绪。',
      inventory: { devices: 4, entities: 31, disabled: 2, automations: 3, domains: { automation: 3 }, platforms: { sample: 30, demo: 1 } },
    } })
    if (['inspect', 'start', 'stop', 'restart'].includes(action || '')) {
      if (['stop', 'restart'].includes(action!)) expect(route.request().postDataJSON().confirm).toBe(true)
      if (action !== 'inspect') running = action !== 'stop'
      return route.fulfill({ json: { container: running ? 'running' : 'exited' } })
    }
    await route.continue()
  })
  await page.goto(fixture)
  await expect(page.locator('.device')).toBeVisible()
  expect(events).toEqual([])
  await page.getByRole('link', { name: '插件', exact: true }).click()
  const enable = button(page, '启用插件')
  await expect(enable).toBeVisible()
  await expect(page.getByLabel('连接设置')).toHaveCount(0)
  expect(events).toEqual(['plugins'])
  await page.screenshot({path: info.outputPath('off.png')})
  await enable.click()
  await page.getByLabel('Home Assistant 地址').fill('https://ha.example')
  const token = page.getByLabel('长期访问令牌', { exact: false })
  await token.fill('fake-value-test')
  await button(page, '保存设置').click()
  await expect(token).toHaveValue('')
  await expect(page.locator('body')).not.toContainText('fake-value-test')
  expect(events).toEqual(['plugins', 'enable', 'configure'])
  await button(page, '检查连接').click()
  await expect(page.getByText('令牌无效或已撤销')).toBeVisible()
  await button(page, '发现设备').click()
  await expect(page.getByText('Home Assistant 已就绪。')).toBeVisible()
  await expect(page.locator('.ha-inventory')).toContainText('31已启用实体')
  await page.getByText('按实体类型查看').click()
  await expect(page.getByText('automation 3')).toBeVisible()
  const mike = page.getByRole('group', { name: '麦克' })
  await mike.getByRole('button', {name: '授权'}).click()
  await button(page,'确认授权').click()
  await expect(mike).toContainText('已写入挂载配置')
  await expect(mike).toContainText('工具未连接')
  await expect(page.getByRole('group', { name: '小舟助手' })).toContainText('未授权')
  await page.screenshot({path: info.outputPath('connected.png'), fullPage: true})
  await button(page, '刷新授权').click()
  await expect(mike).toContainText('工具未连接')
  for (const width of [320, 375, 761, 980, 1024, 1181, 1440]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'overflow at ' + width).toBe(true)
    if (width === 375) await page.screenshot({path: info.outputPath('narrow.png'), fullPage: true})
  }
  await button(page, '本机托管').click()
  await expect(button(page,'保存设置')).toBeDisabled()
  await button(page,'撤销授权').click()
  await expect(mike).toContainText('未授权')
  await page.getByLabel('本机端口').fill('28123')
  await button(page, '保存设置').click()
  await expect(button(page, '启动容器')).toBeVisible()
  await expect(button(page, '发现设备')).toBeDisabled()
  expect(events).not.toContain('start')
  await button(page, '启动容器').click()
  await button(page, '确认启动').click()
  await expect(page.getByText(/运行中 · http/)).toBeVisible()
  await token.fill('new-fake-token')
  await button(page, '保存设置').click()
  await button(page, '刷新状态').click()
  await button(page, '发现设备').click()
  await expect(page.locator('.ha-inventory')).toBeVisible()
  await page.screenshot({path: info.outputPath('managed.png'), fullPage: true})
  await button(page, '重启容器').click()
  await expect(page.getByRole('dialog')).toContainText('4 台关联设备')
  await button(page, '取消').click()
  expect(events).not.toContain('restart')
  await button(page, '停用插件').click()
  await page.getByRole('dialog').getByRole('button', {name: '停用插件'}).click()
  await expect(enable).toBeVisible()
  expect(running).toBe(true)
  await button(page, '停止容器').click()
  await button(page, '确认停止').click()
  await expect(page.getByText(/已停止 · http/)).toBeVisible()
  expect(running).toBe(false)
})

test('插件 • 理想 i6 显式绑定、车况快照、失联提示和独立授权', async ({ page }, info) => {
  const file = process.env.HOME_AGENT_TEST_I6
  const target = file ? JSON.parse(readFileSync(file, 'utf8')).config
    : { mode: 'existing', url: 'https://ha.invalid', token: 'synthetic' }
  if (file && !/^http:\/\/127\.0\.0\.1:\d+$/.test(target.url)) throw new Error('Fixture must be local')
  async function post(action: string, data = {}) {
    const res = await page.request.post(api + action, { data, headers: { origin: fixture } })
    expect(res.ok()).toBe(true)
  }
  await post('enable')
  await post('configure', target)
  const actions: string[] = []
  const endpoint = fixture + '/api/plugins/home_car/'
  page.on('request', req => {
    if (req.url().startsWith(endpoint)) actions.push(req.url().slice(endpoint.length))
  })
  await page.goto(fixture + '/#plugins')
  const panel = page.getByRole('region', { name: '理想 i6 车况' })
  const grants = panel.getByRole('region', { name: '查车授权' })
  const bind = button(page, '绑定车辆')
  await expect(button(page, '启用查车')).toBeVisible()
  expect(actions).toEqual([])
  await button(page, '启用查车').click()
  await button(page, '发现车辆').click()
  await expect(bind).toBeDisabled()
  if (file) await expect(panel).toContainText('请核对 HA 设备页地址')
  await panel.getByRole('radio').check()
  await expect(bind).toBeDisabled()
  await panel.getByRole('checkbox').check()
  await bind.click()
  await expect(grants).toBeVisible()
  expect(actions).toEqual(['enable', 'discover', 'bind'])
  const mike = grants.getByRole('group', { name: '麦克' })
  await mike.getByRole('button', { name: '授权', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('car_status')
  await button(page, '确认授权查车').click()
  await expect(mike).toContainText('已写入挂载配置')
  await expect(button(page, '单独授权')).toBeEnabled()
  await expect(page.getByRole('region', {name: '助手授权'}).getByRole('group', { name: '麦克' })).toContainText('未授权')
  const check = button(page, '查询车况')
  await check.click()
  const snapshot = panel.getByRole('region', { name: '车况快照' })
  for (const text of ['63%', '380km', '335km', '充电中', '42 分钟', '22.5°C', '上报时间未知']) {
    await expect(snapshot).toContainText(text)
  }
  const climate = snapshot.locator('details').filter({ hasText: '空调与温度' })
  const reading = (name: string) => climate.locator('.car-reading').filter({ hasText: name })
  const hasSwitch = !file || process.env.HOME_AGENT_TEST_I6_READBACK === '1'
  await expect(reading('空调开关')).toContainText(hasSwitch ? '关闭' : '未提供')
  await expect(reading('空调设定温度')).toContainText('21.5°C')
  await expect(reading('车内温度')).toContainText('22.5°C')
  await expect(reading('车内温度').locator('.car-time')).toContainText('上报于')
  if (file) {
    if (hasSwitch) await expect(reading('空调开关')).toContainText('2025-05-04 10:10:10')
    await expect(reading('空调设定温度')).toContainText('2025-05-02 08:01:02')
  }
  await expect(climate.getByRole('button')).toHaveCount(0)
  await snapshot.getByText('车门、门锁与车窗').click()
  await expect(snapshot.locator('.car-reading').filter({ hasText: '主驾门锁' })).toContainText('未锁')
  await expect(snapshot.locator('.car-reading').filter({ hasText: '右后车窗' })).toContainText('17%')
  await expect(panel).not.toContainText('NEVER-LEAK')
  await expect(panel).not.toContainText('entity_id')
  for (const width of [320, 390, 760, 861, 1100, 1440]) {
    await page.setViewportSize({ width, height: 950 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'overflow at ' + width).toBe(true)
    if ([390, 1440].includes(width)) await panel.screenshot({path: info.outputPath('i6-' + width + '.png')})
  }
  await page.route(endpoint + 'check', route => route.fulfill({status: 400, json: {error: '测试连接已断开'}}))
  await check.click()
  await expect(panel.getByRole('alert')).toHaveText('测试连接已断开')
  await expect(snapshot).toHaveCount(0)
  await mike.getByRole('button', { name: '撤销授权' }).click()
  await expect(mike).toContainText('未授权')
  await button(page, '停用查车').click()
  await button(page, '确认停用查车').click()
  await expect(button(page, '启用查车')).toBeVisible()
  await expect(button(page, '检查连接')).toBeEnabled()
  await post('disable')
  expect(actions).toEqual(['enable', 'discover', 'bind', 'grant', 'check', 'check', 'revoke', 'disable'])
})

test('前排空调 • 客厅和个人助手多选授权、单个撤销和全部撤销只改变控制权限', async ({ page }, info) => {
  test.skip(!!process.env.HOME_AGENT_TEST_I6, 'Only the local fake HA may use this test')
  const car = fixture + '/api/plugins/home_car/'
  const post = async (url: string, data = {}) => {
    const res = await page.request.post(url, { data, headers: { origin: fixture } })
    expect(res.ok()).toBe(true)
    return res.json()
  }
  await post(api + 'enable')
  await post(api + 'configure', { mode: 'existing', url: 'https://ha.invalid', token: 'fake-reader' })
  await post(car + 'enable')
  const { vehicles } = await post(car + 'discover')
  await post(car + 'bind', { vehicle: vehicles[0].id, controlDisabled: true })
  for (const instance of ['alice', 'homeagent']) await post(car + 'grant', { instance })
  const actions: string[] = []
  page.on('request', req => {
    if (req.url().startsWith(car)) actions.push(req.url().slice(car.length))
  })
  await page.goto(fixture + '/#plugins')
  const panel = page.getByRole('region', { name: '前排空调控制授权' })
  await expect(panel).toContainText('默认关闭')
  const grant = button(page, '单独授权')
  await grant.click()
  const dialog = page.getByRole('dialog')
  const submit = button(page, '确认授权控制')
  const token = dialog.getByLabel('HA 独立控制令牌')
  await expect(dialog).toContainText('两步确认')
  const choices = dialog.locator('fieldset input[type="checkbox"]')
  await expect(choices).toHaveCount(2)
  await expect(dialog).toContainText('麦克')
  await expect(dialog).toContainText('小舟助手')
  await expect(submit).toBeDisabled()
  await token.fill('temporary-value')
  await button(page, '取消').click()
  await grant.click()
  await expect(token).toHaveValue('')
  await dialog.getByLabel('小舟助手 · alice').check()
  await dialog.getByLabel('麦克 · homeagent').check()
  await token.fill('fake-writer')
  await expect(submit).toBeDisabled()
  await dialog.getByLabel(/我已核对车辆和所选助手/).check()
  await expect(submit).toBeEnabled()
  for (const width of [320, 390, 1100]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  }
  await dialog.screenshot({ path: info.outputPath('climate-access.png') })
  expect(actions).toEqual([])
  await submit.click()
  await expect(panel).toContainText('已授权「小舟助手、麦克」')
  await expect(page.locator('body')).not.toContainText('fake-writer')
  const status = await page.request.get(fixture + '/api/plugins')
  expect(await status.text()).not.toContain('fake-writer')
  // Revoke only 麦克, keeping 小舟助手 authorized.
  await panel.locator('li', { hasText: '麦克' }).getByRole('button', { name: '撤销此助手' }).click()
  await expect(panel).toContainText('已授权「小舟助手」')
  await expect(panel.locator('li')).toHaveCount(0)
  // Revoke remaining climate control.
  await button(page, '撤销空调控制').click()
  await expect(panel).toContainText('默认关闭')
  await expect(button(page, '查询车况')).toBeVisible()
  await expect(grant).toBeEnabled()
  expect(actions).toEqual(['enable-climate', 'disable-climate', 'disable-climate'])
  await post(api + 'disable')
})
