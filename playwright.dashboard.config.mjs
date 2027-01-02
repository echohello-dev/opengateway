import { defineConfig } from '@playwright/test'

const baseURL = 'http://127.0.0.1:4175'

export default defineConfig({
  testDir: './tests/dashboard',
  // The tests share one gateway and its SQLite state, in file order.
  workers: 1,
  fullyParallel: false,
  use: {
    baseURL,
    viewport: { width: 1440, height: 900 }
  },
  webServer: {
    command: 'uv run --python 3.12 python tests/dashboard/serve.py',
    url: `${baseURL}/dashboard`,
    reuseExistingServer: false,
    gracefulShutdown: { signal: 'SIGTERM', timeout: 10_000 },
    timeout: 180_000
  }
})
