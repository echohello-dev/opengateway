import { defineConfig } from '@playwright/test'

const baseURL = 'http://127.0.0.1:4174'

export default defineConfig({
  testDir: './tests/workspace',
  use: {
    baseURL,
    viewport: { width: 1440, height: 900 }
  },
  webServer: {
    command: 'python3 -m http.server 4174 --bind 127.0.0.1 --directory workspace',
    url: baseURL,
    reuseExistingServer: false
  }
})
