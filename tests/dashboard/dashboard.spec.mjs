import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'

// Throwaway values, mirrored in serve.py. The upstream is tests/mock_upstream.py.
const ROOT_KEY = 'sk-root-dashboard-e2e-throwaway'
const OWNER = 'owner@example.com'

let pageErrors

test.beforeEach(({ page }) => {
  pageErrors = []
  page.on('pageerror', (error) => pageErrors.push(error.message))
  page.on('console', (message) => {
    if (message.type() === 'error') pageErrors.push(message.text())
  })
})

test.afterEach(() => {
  expect(pageErrors).toEqual([])
})

// Move focus with Tab (or Shift+Tab) only, and require a visible focus ring.
async function tabTo(page, target, key = 'Tab') {
  await expect(target).toBeVisible()
  for (let presses = 0; presses < 250; presses += 1) {
    if (await target.evaluate((node) => node === document.activeElement)) {
      await expect(target).not.toHaveCSS('outline-style', 'none')
      return
    }
    await page.keyboard.press(key)
  }
  throw new Error(`keyboard focus never reached ${target}`)
}

async function typeInto(page, target, text) {
  await tabTo(page, target)
  await page.keyboard.press('ControlOrMeta+a')
  await page.keyboard.type(text)
}

async function expectAccessible(page) {
  const { violations } = await new AxeBuilder({ page }).analyze()
  expect(violations.map((item) => `${item.id}: ${item.nodes.map((node) => node.target).join(' ')}`)).toEqual([])
}

const field = (scope, label) => scope.getByLabel(label, { exact: true })
const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const heading = (page, name) => page.getByRole('heading', { level: 1, name, exact: true })

test('keyboard only: bootstrap, credential, workspace, key, first request, trace and spend', async ({ page }) => {
  await page.goto('/dashboard')

  await test.step('skip link reaches the sign-in content', async () => {
    await expect(button(page, 'Create owner session')).toBeVisible()
    await page.keyboard.press('Tab')
    await expect(page.getByRole('link', { name: 'Skip to main content' })).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(page.getByRole('main')).toBeFocused()
    await expectAccessible(page)
  })

  await test.step('bootstrap with the root key', async () => {
    await typeInto(page, field(page, 'Owner email'), OWNER)
    await typeInto(page, field(page, 'Master key'), ROOT_KEY)
    await page.keyboard.press('Enter')
    await expect(heading(page, 'Quickstart')).toBeVisible()
    await expect(page.getByRole('main')).toBeFocused()
    const stored = await page.evaluate(() => JSON.stringify([{ ...sessionStorage }, { ...localStorage }]))
    expect(stored).not.toContain(ROOT_KEY)
  })

  await test.step('skip link keeps the current page', async () => {
    const skip = page.getByRole('link', { name: 'Skip to main content' })
    await skip.focus()
    await page.keyboard.press('Enter')
    await expect(page.getByRole('main')).toBeFocused()
    await expect(heading(page, 'Quickstart')).toBeVisible()
  })

  await test.step('save a provider credential', async () => {
    await typeInto(page, field(page, 'Value'), 'sk-mock-upstream-key')
    await tabTo(page, button(page, 'Save credential'))
    await page.keyboard.press('Enter')
    await expect(page.getByRole('row', { name: /OPENAI_API_KEY openai key store/ })).toBeVisible()
    await expect(button(page, 'Save credential')).toBeFocused()
    await expect(page.locator('body')).not.toContainText('sk-mock-upstream-key')
  })

  await test.step('create a workspace', async () => {
    await typeInto(page, field(page, 'Workspace slug'), 'e2e-team')
    await typeInto(page, field(page, 'Workspace name'), 'E2E team')
    await page.keyboard.press('Enter')
    await expect(field(page, 'Key name')).toBeVisible()
  })

  await test.step('create a key, shown once in a dialog', async () => {
    await typeInto(page, field(page, 'Key name'), 'first-key')
    await tabTo(page, button(page, 'Create key'))
    await page.keyboard.press('Enter')
    const dialog = page.getByRole('dialog', { name: 'API key created' })
    const secret = field(dialog, 'Secret value (shown once)')
    await expect(secret).toBeFocused()
    await expect(secret).toHaveValue(/^sk-og-/)
    await expectAccessible(page)
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
    await expect(button(page, 'Create key')).toBeFocused()
  })

  await test.step('send the first request', async () => {
    await typeInto(page, field(page, 'Model'), 'gpt-4o-mini')
    await typeInto(page, field(page, 'Prompt'), 'Say hello')
    await tabTo(page, button(page, 'Send test request'))
    await page.keyboard.press('Enter')
    await expect(page.getByText('Hello, streaming world!')).toBeVisible()
    await expectAccessible(page)
  })

  await test.step('open the trace and its cost', async () => {
    await tabTo(page, page.getByRole('link', { name: 'Open full trace' }))
    await page.keyboard.press('Enter')
    await expect(heading(page, 'Traces')).toBeVisible()
    const detail = page.getByRole('region', { name: 'Request detail' })
    await expect(detail).toContainText('gpt-4o-mini')
    await expect(detail).toContainText('HTTP 200')
    await expect(detail).toContainText(/Cost\s*\$0\.\d*[1-9]/)
    const open = page.getByRole('region', { name: 'Search traces' }).getByRole('button', { name: /^req-dash-/ })
    await tabTo(page, open, 'Shift+Tab')
    await page.keyboard.press('Enter')
    await expect(detail).toContainText('Attempts')
    await expectAccessible(page)
  })

  await test.step('see the settled spend', async () => {
    await tabTo(page, page.getByRole('link', { name: 'Spend & budgets' }), 'Shift+Tab')
    await page.keyboard.press('Enter')
    const summary = page.getByRole('region', { name: 'Spend summary' })
    await expect(summary.getByRole('row', { name: /gpt-4o-mini.*\$0\.\d*[1-9].*priced/ })).toBeVisible()
    await expect(page.getByRole('main')).toBeFocused()
    await expectAccessible(page)
  })
})

test('every page renders its rows and stays accessible', async ({ page }) => {
  await page.goto('/dashboard')
  await field(page, 'Owner email').fill(OWNER)
  await field(page, 'Master key').fill(ROOT_KEY)
  await button(page, 'Create owner session').click()
  await expect(heading(page, 'Quickstart')).toBeVisible()

  const open = async (name) => {
    await page.getByRole('navigation', { name: 'Primary' }).getByRole('link', { name, exact: true }).click()
    await expect(heading(page, name)).toBeVisible()
    await expect(page.getByRole('main')).not.toContainText('Loading')
  }

  await test.step('create a second workspace and key from their own pages', async () => {
    await open('Workspaces & members')
    const create = page.getByRole('region', { name: 'Create workspace' })
    await field(create, 'Slug (immutable)').fill('second')
    await field(create, 'Name').fill('Second')
    await button(create, 'Create workspace').click()
    await expect(page.getByRole('region', { name: 'Workspaces' }).getByRole('row', { name: /second/ })).toBeVisible()

    await open('API keys')
    const form = page.getByRole('region', { name: 'Create key' })
    await field(form, 'Workspace').selectOption({ label: 'Second (second)' })
    await field(form, 'Name').fill('second-key')
    await button(form, 'Create key').click()
    await page.getByRole('dialog').getByRole('button', { name: 'Done' }).click()
    const row = page.getByRole('row', { name: /second-key/ })
    await row.getByRole('button', { name: 'Edit' }).press('Enter')
    await expect(field(page.locator('#key-edit-form'), 'Name')).toBeFocused()
  })

  await test.step('changing the workspace selector keeps focus on it', async () => {
    const selector = page.getByRole('combobox', { name: 'Workspace selector' })
    await selector.focus()
    await selector.selectOption({ label: 'Second (second)' })
    await expect(page.getByRole('row', { name: /second-key/ })).toBeVisible()
    await expect(page.getByRole('row', { name: /first-key/ })).toHaveCount(0)
    await expect(selector).toBeFocused()
    await selector.selectOption({ label: 'All workspaces' })
  })

  for (const name of [
    'Quickstart',
    'Providers',
    'Models & routing',
    'API keys',
    'Workspaces & members',
    'Spend & budgets',
    'Alerts & delivery',
    'Traces',
    'Audit log',
    'Admin keys'
  ]) {
    await test.step(name, async () => {
      await open(name)
      await expectAccessible(page)
    })
  }
})
