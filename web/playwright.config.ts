import { defineConfig } from '@playwright/test'
export default defineConfig({
  testDir: './tests',
  workers: 1,
  timeout: 50000,
  use: { channel: 'chrome', baseURL: 'http://127.0.0.1:18436', locale: 'zh-CN' },
  webServer: {
    command: 'PYTHONPATH=../src:../tests ../.venv/bin/python -B tests/server.py',
    url: 'http://127.0.0.1:18436/api/health',
    reuseExistingServer: false,
  },
})
