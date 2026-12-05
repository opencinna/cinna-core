import assert from "node:assert/strict"
import path from "node:path"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { chromium, expect } from "@playwright/test"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react-swc"
import { createServer } from "vite"

// T11: the marketplace connection check (S5–S8). Every API call is
// intercepted; the check endpoint answers from the per-test `checks` queue.

const frontendRoot = fileURLToPath(new URL("..", import.meta.url))
let server
let browser
let baseUrl
let harnessHtml

before(async () => {
  server = await createServer({
    configFile: false,
    root: frontendRoot,
    resolve: { alias: { "@": path.join(frontendRoot, "src") } },
    plugins: [react(), tailwindcss()],
    server: { host: "127.0.0.1", port: 0 },
    logLevel: "error",
  })
  await server.listen()
  baseUrl = `http://127.0.0.1:${server.httpServer.address().port}`
  harnessHtml = await server.transformIndexHtml(
    "/",
    '<html><body><div id="root"></div><script type="module" src="/tests/fixtures/marketplaceConnectionHarness.tsx"></script></body></html>',
  )
  browser = await chromium.launch({ headless: true })
})

after(async () => {
  await browser?.close()
  await server?.close()
})

const BRANCH_PROBLEM = {
  ok: false,
  problems: [
    {
      code: "branch_not_found",
      message: "Branch 'does-not-exist' does not exist in the repository.",
      fix: { field: "git_branch", value: "master", label: "Use 'master'" },
    },
  ],
  default_branch: "master",
  branches: ["dev", "master"],
}
const OK = { ok: true, problems: [], default_branch: "master", branches: [] }
const NEW_KEY = {
  id: "key-new",
  name: "marketplace: team-plugins",
  public_key: "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQDtest marketplace",
  fingerprint: "SHA256:abcdefghijklmnopqrstuvwxyz",
}

async function openPage(t, { show = "add", checks = [] } = {}) {
  const page = await browser.newPage()
  page.setDefaultTimeout(10000)
  t.after(() => page.close())
  const errors = []
  page.on("pageerror", (error) => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route(`${baseUrl}/?show=${show}`, (route) =>
    route.fulfill({ contentType: "text/html", body: harnessHtml }),
  )
  const calls = { check: [], create: [], update: [], generate: [] }
  let keys = []
  await page.route("**/api/**", async (route) => {
    const request = route.request()
    const pathname = new URL(request.url()).pathname
    const method = request.method()
    let json
    if (pathname === "/api/v1/ssh-keys/" && method === "GET") {
      json = { data: keys, count: keys.length }
    } else if (pathname === "/api/v1/ssh-keys/generate" && method === "POST") {
      calls.generate.push(request.postDataJSON())
      keys = [NEW_KEY]
      json = NEW_KEY
    } else if (pathname === "/api/v1/llm-plugins/marketplaces/check") {
      calls.check.push(request.postDataJSON())
      json = checks.shift() ?? OK
    } else if (
      pathname === "/api/v1/llm-plugins/marketplaces" &&
      method === "POST"
    ) {
      calls.create.push(request.postDataJSON())
      json = { id: "mp-new" }
    } else if (
      pathname === "/api/v1/llm-plugins/marketplaces/mp-1" &&
      method === "PUT"
    ) {
      calls.update.push(request.postDataJSON())
      json = { id: "mp-1" }
    } else {
      errors.push(`Unexpected API request: ${method} ${pathname}`)
      await route.abort()
      return
    }
    await route.fulfill({ json })
  })
  await page.goto(`${baseUrl}/?show=${show}`)
  return { page, calls }
}

async function fillAddForm(page, { branch } = {}) {
  await page.getByRole("button", { name: "Add marketplace" }).click()
  const dialog = page.getByRole("dialog")
  await dialog
    .getByLabel("Repository URL")
    .fill("https://github.com/acme/team-plugins.git")
  await dialog.getByRole("radio", { name: /Allow all plugins/ }).click()
  if (branch !== undefined) {
    await dialog.getByRole("button", { name: "Advanced" }).click()
    await dialog.getByRole("textbox", { name: "Branch" }).fill(branch)
  }
  return dialog
}

test("a fix sets the field and re-checks; a passing check adds with the branch", async (t) => {
  const { page, calls } = await openPage(t, { checks: [BRANCH_PROBLEM, OK] })
  const dialog = await fillAddForm(page, { branch: "does-not-exist" })
  await dialog.getByRole("button", { name: "Check connection" }).click()
  await expect(dialog.getByText("1 connection problem")).toBeVisible()
  assert.deepEqual(calls.check[0], {
    url: "https://github.com/acme/team-plugins.git",
    git_branch: "does-not-exist",
    ssh_key_id: null,
    type: "claude",
  })

  // Branches listed: the branch picker stands in for the fix button.
  await expect(
    dialog.getByRole("button", { name: "Use 'master'" }),
  ).toHaveCount(0)
  await dialog.getByRole("combobox", { name: "Pick a branch" }).click()
  await page.getByRole("option", { name: "master (default)" }).click()
  await expect.poll(() => calls.check.length).toBe(2)
  assert.equal(calls.check[1].git_branch, "master")
  await expect(dialog.getByRole("textbox", { name: "Branch" })).toHaveValue(
    "master",
  )
  await expect(dialog.getByText("1 connection problem")).toHaveCount(0)
  await expect(dialog.getByRole("status")).toHaveText(
    "Connection OK: branch master, .claude-plugin/marketplace.json found",
  )
  await expect(
    page.locator('[data-sonner-toast][data-type="success"]'),
  ).toHaveCount(0)

  // The current values passed: Add creates without another check.
  await dialog.getByRole("button", { name: "Add marketplace" }).click()
  await expect.poll(() => calls.create.length).toBe(1)
  assert.equal(calls.check.length, 2)
  assert.equal(calls.create[0].git_branch, "master")
  await expect(page.getByRole("dialog")).toHaveCount(0)
})

test("an edit hides the result; Add with problems needs Add anyway", async (t) => {
  const { page, calls } = await openPage(t, {
    checks: [BRANCH_PROBLEM, BRANCH_PROBLEM],
  })
  const dialog = await fillAddForm(page, { branch: "does-not-exist" })

  // Unchecked values: Add checks first and does not create on problems.
  await dialog.getByRole("button", { name: "Add marketplace" }).click()
  await expect(dialog.getByText("1 connection problem")).toBeVisible()
  assert.equal(calls.check.length, 1)
  assert.equal(calls.create.length, 0)

  // Any edit hides the block (the result belongs to the checked values).
  await dialog.getByRole("textbox", { name: "Branch" }).fill("does-not-exist-2")
  await expect(dialog.getByText("1 connection problem")).toHaveCount(0)
  await dialog.getByRole("textbox", { name: "Branch" }).fill("does-not-exist")
  await dialog.getByRole("button", { name: "Check connection" }).click()
  await expect(dialog.getByText("1 connection problem")).toBeVisible()

  // Problems on screen: Add asks first; Keep editing creates nothing.
  await dialog.getByRole("button", { name: "Add marketplace" }).click()
  const confirm = page.getByRole("alertdialog")
  await expect(confirm).toContainText("Add with 1 connection problem?")
  await confirm.getByRole("button", { name: "Keep editing" }).click()
  assert.equal(calls.create.length, 0)

  await dialog.getByRole("button", { name: "Add marketplace" }).click()
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: "Add anyway" })
    .click()
  await expect.poll(() => calls.create.length).toBe(1)
  assert.equal(calls.create[0].git_branch, "does-not-exist")
})

test("New key prefills the name, selects the key, and a failed auth reads as not added yet", async (t) => {
  const authFailed = {
    ok: false,
    problems: [
      {
        code: "auth_failed",
        message: "The key could not read the repository.",
        fix: null,
      },
    ],
    default_branch: null,
    branches: [],
  }
  const { page, calls } = await openPage(t, { checks: [authFailed, OK] })
  const dialog = await fillAddForm(page)
  await dialog.getByRole("button", { name: "Advanced" }).click()
  await dialog.getByLabel("SSH key (for private repos)").click()
  await page.getByRole("option", { name: "New key…" }).click()

  const modal = page.getByRole("dialog", { name: "Generate SSH Key" })
  await expect(modal.getByLabel("Key Name")).toHaveValue(
    "marketplace: team-plugins",
  )
  await modal.getByRole("button", { name: "Generate Key" }).click()
  await expect.poll(() => calls.generate.length).toBe(1)
  await expect(modal).toHaveCount(0)
  // No check after generating: the key cannot work yet.
  assert.equal(calls.check.length, 0)

  const form = page.getByRole("dialog", { name: "Add addon marketplace" })
  await expect(form.getByLabel("SSH key (for private repos)")).toContainText(
    "marketplace: team-plugins",
  )
  await expect(
    form.getByRole("button", { name: "Copy the public key" }),
  ).toBeVisible()
  await expect(
    form.getByRole("link", {
      name: "Add it as a deploy key on the repository",
    }),
  ).toHaveAttribute(
    "href",
    "https://github.com/acme/team-plugins/settings/keys/new",
  )

  await form.getByRole("button", { name: "Check connection" }).click()
  await expect(
    form.getByText("The key is probably not added to the repository yet."),
  ).toBeVisible()
  assert.equal(calls.check[0].ssh_key_id, "key-new")
  await form.getByRole("button", { name: "Re-check" }).click()
  await expect.poll(() => calls.check.length).toBe(2)
  assert.equal(calls.check[1].ssh_key_id, "key-new")
})

test("Check connection on a saved marketplace opens the dialog; a fix edits the draft and Save persists it", async (t) => {
  const { page, calls } = await openPage(t, {
    show: "card",
    checks: [{ ...BRANCH_PROBLEM, branches: [] }, OK],
  })
  await page.getByRole("button", { name: "Check connection" }).click()
  const dialog = page.getByRole("dialog", { name: "Connection" })
  await expect(dialog.getByText("1 connection problem")).toBeVisible()
  assert.deepEqual(calls.check[0], { id: "mp-1" })
  await expect(dialog.getByRole("button", { name: "Save" })).toBeDisabled()

  await dialog.getByRole("button", { name: "Use 'master'" }).click()
  await expect.poll(() => calls.check.length).toBe(2)
  assert.equal(calls.check[1].id, "mp-1")
  assert.equal(calls.check[1].git_branch, "master")
  assert.equal(calls.update.length, 0)

  await dialog.getByRole("button", { name: "Save" }).click()
  await expect.poll(() => calls.update.length).toBe(1)
  assert.deepEqual(calls.update[0], { git_branch: "master" })
  await expect(page.getByRole("dialog")).toHaveCount(0)
})
