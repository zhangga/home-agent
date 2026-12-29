import { expect, test, type Page } from '@playwright/test'

const settings = '/#qa-model'
const api = '/api/tts'
const preview = api + '/preview'
const panel = (page: Page) => page.getByRole('region', { name: '播报声音' })
const voice = (page: Page, label: string) => panel(page).getByRole('button', { name: new RegExp('^' + label) })
const speed = (page: Page) => panel(page).getByRole('slider', { name: '播报语速' })
const button = (page: Page, name: string) => panel(page).getByRole('button', { name, exact: true })
const save = (page: Page) => button(page, '保存声音')

test('播报音量 • 自动保存、语音同步、轻声时段和提示音互不覆盖', async ({ page }) => {
  const endpoint = api + '/output'
  const headers = { Origin: 'http://127.0.0.1:18436' }
  const initial = {
    output_volume: .85, night_whisper_enabled: true, night_whisper_start: '21:00',
    night_whisper_end: '07:30', night_whisper_scale: .55, notice_chime_enabled: true,
  }
  await page.request.put(endpoint, { data: initial, headers })
  try {
    await page.goto(settings)
    const group = panel(page).getByRole('group', { name: '播报音量与提示音' })
    const level = group.getByRole('slider', { name: '播报音量' })
    const night = group.getByRole('switch', { name: '夜间轻声' })
    const cue = group.getByRole('switch', { name: '播报提示音' })
    await expect(level).toHaveValue('85')
    await level.fill('60')
    await expect.poll(async () => (await (await page.request.get(endpoint)).json()).output_volume).toBe(.6)
    await night.click()
    await expect(night).toHaveAttribute('aria-checked', 'false')
    await expect(group).toContainText('自动保存')
    await cue.click()
    await expect(cue).toHaveAttribute('aria-checked', 'false')
    await page.reload()
    await expect(level).toHaveValue('60')
    await expect(night).toHaveAttribute('aria-checked', 'false')
    await expect(cue).toHaveAttribute('aria-checked', 'false')
    await night.click()
    await group.getByText('调整时段和比例').click()
    await group.getByLabel('轻声开始时间').fill('20:30')
    await group.getByLabel('轻声结束时间').fill('08:00')
    await group.getByLabel('轻声比例').fill('45')
    // Simulate an adjustment in the room while editing the night schedule.
    await page.request.put(endpoint, { data: { output_volume: .72 }, headers })
    await expect(level).toHaveValue('72')
    await button(page, '保存轻声设置').click()
    await expect(group).toContainText('20:30 – 08:00 · 平时的 45%')
    await expect(level).toHaveValue('72')
    const chime = page.waitForResponse(r => r.url().endsWith('/api/tts/chime'))
    await button(page, '本机试听提示音').click()
    expect((await chime).headers()['content-type']).toBe('audio/wav')
    await button(page, '恢复默认音量').click()
    await expect(level).toHaveValue('85')
    await expect(save(page)).toBeDisabled()
    for (const width of [320, 375, 540, 800, 1024, 1440]) {
      await page.setViewportSize({ width, height: 900 })
      expect(await group.evaluate(el => [...el.querySelectorAll('input, button, div, form')]
        .every(item => item.scrollWidth <= item.clientWidth + 1 && item.getBoundingClientRect().right <= innerWidth)), String(width)).toBe(true)
    }
  } finally {
    await page.request.put(endpoint, { data: initial, headers })
  }
})

test('播报音量 • 写入失败会回到已保存音量并可重试', async ({ page }) => {
  await page.goto(settings)
  const level = panel(page).getByRole('slider', { name: '播报音量' })
  await expect(level).toHaveValue('85')
  await page.route(api + '/output', route => route.request().method() === 'PUT'
    ? route.fulfill({ status: 503, json: { error: '暂时无法保存音量' } }) : route.continue())
  await level.fill('40')
  await expect(panel(page).getByRole('alert')).toContainText('暂时无法保存音量')
  await expect(level).toHaveValue('85')
  await page.unroute(api + '/output')
  await level.press('ArrowRight')
  await expect(level).toHaveValue('86')
  await button(page, '恢复默认音量').click()
  await expect(level).toHaveValue('85')
})

test('播报音量 • 连续按键保留最后一次调节，断线恢复后清除同步提示', async ({ page }) => {
  const endpoint = api + '/output'
  const level = panel(page).getByRole('slider', { name: '播报音量' })
  const alert = panel(page).getByRole('alert')
  await page.goto(settings)
  await expect(level).toHaveValue('85')
  let offline = true
  let release!: () => void
  const blocked = new Promise<void>(resolve => { release = resolve })
  await page.route(endpoint, async route => {
    if (offline) return route.fulfill({ status: 503, json: {} })
    if (route.request().method() === 'PUT') await blocked
    await route.continue()
  })
  await expect(alert).toContainText('暂时无法同步音量设置')
  offline = false
  await expect(alert).toHaveCount(0)
  try {
    await level.focus()
    for (let i = 0; i < 4; i++) await page.keyboard.press('ArrowRight')
    await expect(level).toHaveValue('89')
    await expect(level).toBeFocused()
  } finally {
    release()
  }
  await expect.poll(async () => (await (await page.request.get(endpoint)).json()).output_volume).toBe(.89)
  await button(page, '恢复默认音量').click()
  await expect(level).toHaveValue('85')
})

test('播报声音 • 默认 A，试听不保存，调速后下一次读取生效，恢复默认', async ({ page }) => {
  await page.goto(settings)
  await expect(voice(page, 'A')).toHaveAttribute('aria-pressed', 'true')
  await expect(speed(page)).toHaveValue('1.2')
  await expect(save(page)).toBeDisabled()
  await voice(page, 'B').click()
  await expect(speed(page)).toHaveValue('1.18')
  await speed(page).fill('1.08')
  const playing = page.waitForRequest(r => r.url().endsWith(preview) && r.method() === 'POST')
  await button(page, '试听').click()
  expect((await playing).postDataJSON()).toEqual({ voice: 'zm_010', speed: 1.08 })
  await expect(button(page, '停止试听')).toBeVisible()
  await button(page, '停止试听').click()
  await expect(button(page, '试听')).toBeVisible()
  expect(await (await page.request.get(api)).json()).toMatchObject({ voice: 'zf_001', speed: 1.2 })
  await save(page).click()
  await expect(panel(page)).toContainText('已保存 · 当前 B · 1.08×')
  await page.reload()
  await expect(voice(page, 'B')).toHaveAttribute('aria-pressed', 'true')
  await expect(speed(page)).toHaveValue('1.08')
  await button(page, '恢复默认').click()
  await expect(voice(page, 'A')).toHaveAttribute('aria-pressed', 'true')
  await expect(speed(page)).toHaveValue('1.2')
  await save(page).click()
  await expect(panel(page)).toContainText('已保存 · 当前 A · 1.20×')
})

test('播报声音 • 切换音色中断旧试听，保存和合成报错均可重试', async ({ page }) => {
  await page.goto(settings)
  await button(page, '试听').click()
  await expect(button(page, '停止试听')).toBeVisible()
  await voice(page, 'C').click()
  await expect(speed(page)).toHaveValue('1.25')
  await expect(button(page, '试听')).toBeVisible()
  await page.route(preview, r => r.fulfill({ status: 503, json: { error: '试听暂不可用' } }), { times: 1 })
  await button(page, '试听').click()
  await expect(panel(page).getByRole('alert')).toContainText('试听暂不可用')
  await button(page, '试听').click()
  await expect(button(page, '停止试听')).toBeVisible()
  await speed(page).press('ArrowRight')
  await expect(button(page, '试听')).toBeVisible()
  await expect(speed(page)).toHaveValue('1.26')
  await page.route(api, r => r.fulfill({ status: 503, json: { error: '保存失败' } }), { times: 1 })
  await save(page).click()
  await expect(panel(page).getByRole('alert')).toContainText('保存失败')
  await expect(save(page)).toBeEnabled()
  await expect(panel(page)).toContainText('当前 A · 1.20×')
  await expect(voice(page, 'C')).toHaveAttribute('aria-pressed', 'true')
})

test('播报声音 • 窄屏可用，缺少模型时不会播放系统音色冒充样本', async ({ page }) => {
  await page.goto(settings)
  await expect(button(page, '试听')).toBeEnabled()
  for (const width of [320, 375, 530, 761, 921, 1440]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await panel(page).evaluate(el => [...el.querySelectorAll('button, .tts-controls, .tts-voices, .tts-speed')]
      .every(item => item.scrollWidth <= item.clientWidth + 1 && item.getBoundingClientRect().right <= innerWidth)), String(width)).toBe(true)
  }
  await page.route(api, async r => {
    const data = await (await r.fetch()).json()
    await r.fulfill({ json: { ...data, installed: false } })
  })
  await page.reload()
  await expect(panel(page)).toContainText('当前使用系统语音')
  await expect(button(page, '试听')).toHaveCount(0)
  await expect(page.getByRole('heading', { name: '标准麦克实例（ovsa）' })).toBeVisible()
})

test('播报声音 • 可切换为 Mac 系统语音（含台湾普通话和粤语），关闭 Kokoro 并支持试听与持久化', async ({ page }) => {
  await page.goto(settings)
  await button(page, 'Mac 系统语音').click()
  await expect(panel(page)).toContainText('立即关闭 Kokoro 合成进程')
  await expect(panel(page)).toContainText('普通话')
  await expect(panel(page)).toContainText('台湾普通话')
  await expect(panel(page)).toContainText('粤语')

  await voice(page, 'Sinji').click()
  await expect(speed(page)).toHaveValue('1')
  await speed(page).fill('1.15')
  const playing = page.waitForRequest(r => r.url().endsWith(preview) && r.method() === 'POST')
  await button(page, '试听').click()
  expect((await playing).postDataJSON()).toEqual({
    engine: 'system',
    voice: 'com.apple.voice.compact.zh-HK.Sinji',
    speed: 1.15,
  })
  await expect(button(page, '停止试听')).toBeVisible()
  await button(page, '停止试听').click()

  await save(page).click()
  await expect(panel(page)).toContainText('已保存 · 当前 Mac 系统语音 · Sinji · 1.15×')
  await expect(panel(page)).toContainText('Kokoro 已关闭')

  await page.reload()
  await expect(button(page, 'Mac 系统语音')).toHaveAttribute('aria-pressed', 'true')
  await expect(voice(page, 'Sinji')).toHaveAttribute('aria-pressed', 'true')
  await expect(speed(page)).toHaveValue('1.15')

  for (const width of [320, 375, 761, 1440]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await panel(page).evaluate(el => [...el.querySelectorAll('button, .tts-controls, .tts-voices, .tts-speed')]
      .every(item => item.scrollWidth <= item.clientWidth + 1 && item.getBoundingClientRect().right <= innerWidth)), String(width)).toBe(true)
  }

  // Switch back to Kokoro A so later tests see the default state.
  await button(page, 'Kokoro 本地合成').click()
  await save(page).click()
  await expect(panel(page)).toContainText('已保存 · 当前 A · 1.20×')
})

test('测试音频通道 • 可临时切换 Mac 收音和播报输出，显示耳机提示并可一键恢复客厅设备', async ({ page }) => {
  await page.goto(settings)
  const audioPanel = page.getByRole('region', { name: '测试音频通道' })
  const inputGroup = audioPanel.getByRole('group', { name: '收音来源' })
  const outputGroup = audioPanel.getByRole('group', { name: '播报输出' })

  await expect(audioPanel).toContainText('仅本次运行有效')
  await expect(inputGroup.getByRole('button', { name: '客厅麦克风' })).toHaveAttribute('aria-pressed', 'true')
  await expect(outputGroup.getByRole('button', { name: '客厅音箱' })).toHaveAttribute('aria-pressed', 'true')

  await inputGroup.getByRole('button', { name: 'Mac 本机' }).click()
  await expect(inputGroup.getByRole('button', { name: 'Mac 本机' })).toHaveAttribute('aria-pressed', 'true')
  const micSelect = audioPanel.getByLabel('Mac 麦克风')
  await expect(micSelect).toBeVisible()
  await micSelect.selectOption('MacBook Pro麦克风')
  await expect(audioPanel).toContainText('MacBook Pro麦克风')

  await outputGroup.getByRole('button', { name: 'Mac 本机' }).click()
  await expect(outputGroup.getByRole('button', { name: 'Mac 本机' })).toHaveAttribute('aria-pressed', 'true')
  await expect(audioPanel).toContainText('Mac 外放无硬件回声消除，建议戴耳机。')

  for (const width of [320, 375, 761, 1440]) {
    await page.setViewportSize({ width, height: 850 })
    expect(await audioPanel.evaluate(el => [...el.querySelectorAll('button, select, .audio-lane')]
      .every(item => item.scrollWidth <= item.clientWidth + 1 && item.getBoundingClientRect().right <= innerWidth)), String(width)).toBe(true)
  }

  await audioPanel.getByRole('button', { name: '恢复客厅设备' }).click()
  await expect(inputGroup.getByRole('button', { name: '客厅麦克风' })).toHaveAttribute('aria-pressed', 'true')
  await expect(outputGroup.getByRole('button', { name: '客厅音箱' })).toHaveAttribute('aria-pressed', 'true')
})
