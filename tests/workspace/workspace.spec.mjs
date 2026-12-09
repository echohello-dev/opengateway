import { expect, test } from '@playwright/test'

test('workspace rail keeps the heading and inspector in sync', async ({ page }) => {
  await page.goto('/')

  const rail = page.getByRole('navigation', { name: 'Workspace' })
  const inspector = page.getByRole('complementary')
  const screens = [
    ['Routing', 'Routing', 'Route context'],
    ['Request logs', 'Request logs', 'Selected request'],
    ['Providers', 'Providers', 'Provider status'],
    ['API keys', 'API keys', 'Budget summary'],
    ['Settings', 'Settings', 'Workspace context'],
    ['Overview', 'Overview', 'Gateway health']
  ]

  for (const [link, heading, context] of screens) {
    const destination = rail.getByRole('link', { name: link, exact: true })
    await destination.click()
    await expect(destination).toHaveAttribute('aria-current', 'page')
    await expect(page.getByRole('heading', { level: 1, name: heading })).toBeVisible()
    await expect(inspector.getByRole('heading', { name: context })).toBeVisible()
  }
})

test('request trace exposes fallback order and opens the matching route and logs', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('link', { name: /Open trace.*Support summaries/ }).click()
  await expect(page.getByRole('heading', { name: 'Request trace' })).toBeVisible()

  const attempts = page.getByRole('listitem').filter({ hasText: /Rate limit exceeded|Response returned/ })
  await expect(attempts).toHaveText([/OpenAI.*429/s, /Google.*200/s])
  await expect(page.getByRole('navigation', { name: 'Shortcuts' })
    .getByRole('link', { name: 'Requests' })).toHaveAttribute('aria-current', 'page')

  const inspector = page.getByRole('complementary')
  await inspector.getByRole('link', { name: 'View route' }).click()
  await expect(inspector.getByRole('heading', { name: 'Support summaries' })).toBeVisible()
  await inspector.getByRole('link', { name: 'Request logs' }).click()
  await expect(page.getByRole('combobox', { name: 'Route' })).toHaveValue('support')
})

test('request filters persist in history and show the empty state', async ({ page }) => {
  await page.goto('/#requests')
  const route = page.getByRole('combobox', { name: 'Route' })
  const status = page.getByRole('combobox', { name: 'Status' })
  const rows = page.getByRole('table').getByRole('row')

  await expect(rows).toHaveCount(9)
  await status.selectOption('429')
  await expect(rows).toHaveCount(2)
  await expect(rows.last()).toContainText('Support summaries')
  await expect(rows.last()).toContainText('429')

  await route.selectOption('search')
  await expect(page.getByText('No requests match these filters.')).toBeVisible()
  await expect(page.getByRole('link', { name: 'Open full trace' })).toHaveCount(0)

  await page.goBack()
  await expect(route).toHaveValue('')
  await expect(status).toHaveValue('429')
  await expect(rows.last()).toContainText('429')
})

test('fallback trace fits a 320 px viewport', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 })
  await page.goto('/#trace/req_7f3a09')
  await expect(page.getByRole('heading', { name: 'Request trace' })).toBeVisible()
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
})

test('dark mode loads the Solar glyphs and supports keyboard skip navigation', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible()
  await expect(page.locator('body')).toHaveCSS('color-scheme', 'dark')
  const icons = page.locator('.rail-icon use')
  await expect(icons).toHaveCount(6)
  await expect.poll(() => icons.evaluateAll(nodes => nodes.every(node => node.getBBox().width > 0))).toBe(true)

  await page.keyboard.press('Tab')
  await expect(page.getByRole('link', { name: 'Skip to content' })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('main')).toBeFocused()
})
