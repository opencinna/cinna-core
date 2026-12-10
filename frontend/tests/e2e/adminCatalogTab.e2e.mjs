// Admin Catalog tab end-to-end (plan admin_catalog_tab_plan §2, V1-V11; round 2 adds V9-V11): runs
// against the real stack.
//
//   E2E_SHOTS=/tmp/admin-catalog-shots npm run test:admin-catalog:e2e
//
// E2E_BASE_URL (default http://localhost:5173) is the SPA, E2E_API_URL
// (default http://localhost:8000) the API. Superuser credentials come from the
// repo's .env (FIRST_SUPERUSER*).
//
// Data rules: MCP server and OAuth app get full create / edit / delete round
// trips under the name `e2e-catalog-<ts>`; `after` removes any leftover through
// the API so the dev data is left as found. The marketplace and auto-install
// add dialogs are opened and cancelled, and the marketplace delete of V4 is
// answered by a route mock, never sent. Screenshots (E2E_SHOTS) are taken by
// the first tests, before any create. No billed service is touched.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import path from "node:path"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { chromium } from "@playwright/test"

const here = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.join(here, "..", "..", "..")
const BASE = (process.env.E2E_BASE_URL || "http://localhost:5173").replace(
  /\/$/,
  "",
)
const API = (process.env.E2E_API_URL || "http://localhost:8000").replace(
  /\/$/,
  "",
)
const CATALOG = "/admin/server-configuration#catalog"
const CREDENTIALS = "/admin/server-configuration#credentials"
const CHANNELS = "/admin/server-configuration#channels"
const RUN = `e2e-catalog-${Date.now()}`

function readEnv(name) {
  if (process.env[name]) return process.env[name]
  const text = readFileSync(path.join(repoRoot, ".env"), "utf8")
  const line = text.split("\n").find((l) => l.startsWith(`${name}=`))
  if (!line) throw new Error(`${name} is not set in .env`)
  return line
    .slice(name.length + 1)
    .trim()
    .replace(/^["']|["']$/g, "")
}

let token
let browser

async function api(url, method = "GET") {
  const response = await fetch(`${API}/api/v1${url}`, {
    method,
    headers: { Authorization: `Bearer ${token}` },
  })
  const text = await response.text()
  if (!response.ok)
    throw new Error(`${method} ${url} → ${response.status} ${text}`)
  return text ? JSON.parse(text) : null
}

before(async () => {
  const login = await fetch(`${API}/api/v1/login/access-token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      username: readEnv("FIRST_SUPERUSER"),
      password: readEnv("FIRST_SUPERUSER_PASSWORD"),
    }),
  })
  assert.equal(login.status, 200, "superuser login")
  token = (await login.json()).access_token
  assert.ok(token, "an access token (MFA must be off for the superuser)")
  browser = await chromium.launch({ headless: true })
})

after(async () => {
  // Dev data is left as found: anything this run created and a failed test
  // did not delete goes through the API.
  try {
    const mcp = await api("/mcp-directory/entries")
    for (const e of mcp.data.filter((x) => x.title.startsWith(RUN)))
      await api(`/mcp-directory/entries/${e.id}`, "DELETE")
    const apps = await api("/admin/oauth-apps")
    for (const a of apps.data.filter((x) => x.name.startsWith(RUN)))
      await api(`/admin/oauth-apps/${a.id}`, "DELETE")
  } catch (error) {
    console.error("cleanup failed:", error)
  }
  await browser?.close()
})

async function signIn(page) {
  const injected = await page.evaluate(async (value) => {
    try {
      const session = await import(/* @vite-ignore */ "/src/lib/authSession.ts")
      session.setSession(value)
      return true
    } catch {
      return false
    }
  }, token)
  if (injected) return
  await page
    .getByPlaceholder("user@example.com")
    .fill(readEnv("FIRST_SUPERUSER"))
  await page
    .getByPlaceholder("Password", { exact: true })
    .fill(readEnv("FIRST_SUPERUSER_PASSWORD"))
  await page.getByRole("button", { name: "Log In" }).click()
  await page.waitForURL((url) => !url.pathname.startsWith("/login"))
}

/** A browser context signed in as the superuser; move with `open` afterwards. */
async function signedInPage(t) {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
  })
  let page
  t.after(async () => {
    if (process.env.E2E_SHOTS && page && !page.isClosed()) {
      const name = t.name.replace(/[^a-z0-9]+/gi, "-").slice(0, 60)
      await page
        .screenshot({ path: path.join(process.env.E2E_SHOTS, `${name}.png`) })
        .catch(() => undefined)
    }
    await context.close()
  })
  page = await context.newPage()
  page.setDefaultTimeout(20000)
  await page.goto(`${BASE}/login`)
  await signIn(page)
  return page
}

/** In-app navigation: TanStack Router follows `popstate`. */
async function open(page, route) {
  await page.evaluate((to) => {
    window.history.pushState({}, "", to)
    window.dispatchEvent(new PopStateEvent("popstate"))
  }, route)
}

async function capture(page, name, { widths = [1440], element } = {}) {
  if (!process.env.E2E_SHOTS) return
  const before = page.viewportSize()
  for (const width of widths) {
    await page.setViewportSize({ width, height: element ? 900 : 2000 })
    await page.waitForTimeout(500)
    const file = path.join(process.env.E2E_SHOTS, `${name}-${width}.png`)
    if (element) await page.locator(element).first().screenshot({ path: file })
    else await page.screenshot({ path: file })
  }
  await page.setViewportSize(before)
}

function cardTitled(page, title) {
  return page.locator('[data-slot="card"]', {
    has: page.locator('[data-slot="card-title"]', {
      hasText: new RegExp(`^${title}$`),
    }),
  })
}

async function assertTabActive(page, name) {
  const tab = page.getByRole("tab", { name, exact: true })
  await tab.waitFor()
  assert.equal(await tab.getAttribute("aria-selected"), "true", `${name} tab`)
}

async function assertAtTab(page, hash, tabName) {
  await page.waitForURL(
    (url) =>
      url.pathname === "/admin/server-configuration" && url.hash === `#${hash}`,
  )
  await assertTabActive(page, tabName)
}

const assertAtCatalog = (page) => assertAtTab(page, "catalog", "Catalog")

/** Compact lists page at 5 rows: click "Next page" until `locator` shows. */
async function revealRow(page, card, locator) {
  for (let i = 0; i < 20; i++) {
    if (await locator.first().isVisible()) return
    const next = card.getByRole("button", { name: "Next page" })
    if (!(await next.isVisible()) || (await next.isDisabled())) break
    await next.click()
    await page.waitForTimeout(150)
  }
  await locator.first().waitFor({ state: "visible" })
}

const CARDS = [
  "Addons policy",
  "Auto-install agents",
  "Addon Marketplaces",
  "MCP Directory",
  "Catalog entries",
]

test("V1 deep link: #catalog shows the Catalog tab with its five cards", async (t) => {
  const page = await signedInPage(t)
  await open(page, CATALOG)
  await assertTabActive(page, "Catalog")
  const tabs = await page.getByRole("tab").allTextContents()
  assert.deepEqual(tabs, [
    "Interface",
    "Access",
    "Catalog",
    "Credentials",
    "Channels",
    "Features",
  ])
  for (const title of CARDS)
    await cardTitled(page, title).first().waitFor({ state: "visible" })
  assert.equal(
    await cardTitled(page, "OAuth Applications").count(),
    0,
    "OAuth Applications moved to Credentials",
  )
  // Tables settle before the shot, so no skeleton rows are captured.
  await page.waitForTimeout(1500)
  await capture(page, "catalog-tab", { widths: [1440, 1024] })
})

test("V1 no hash: Interface is the active tab", async (t) => {
  const page = await signedInPage(t)
  await open(page, "/admin/server-configuration")
  await assertTabActive(page, "Interface")
})

test("V6 Access tab has no Addons policy or AI providers; Channels points at Catalog", async (t) => {
  const page = await signedInPage(t)
  await open(page, "/admin/server-configuration#access")
  await assertTabActive(page, "Access")
  const panel = page.getByRole("tabpanel")
  await panel.locator('[data-slot="card-title"]').first().waitFor()
  await page.waitForTimeout(1000)
  assert.equal(
    await panel
      .locator('[data-slot="card-title"]', { hasText: "Addons policy" })
      .count(),
    0,
    "no Addons policy on Access",
  )
  assert.equal(
    await panel.locator('[data-slot="card-title"]').count(),
    4,
    "four cards on Access",
  )
  await capture(page, "access-tab")

  await open(page, "/admin/server-configuration#channels")
  await assertTabActive(page, "Channels")
  const link = page.getByRole("link", { name: "Catalog › Auto-install agents" })
  await link.waitFor()
  await page
    .getByText(/Bundles the router may auto-install are set in/)
    .waitFor()
  assert.equal(await cardTitled(page, "Auto-install agents").count(), 0)

  await link.click()
  await assertAtCatalog(page)
  await cardTitled(page, "Auto-install agents").waitFor({ state: "visible" })
})

test("V9 Credentials tab: OAuth Applications and Company AI providers", async (t) => {
  const page = await signedInPage(t)
  await open(page, CREDENTIALS)
  await assertTabActive(page, "Credentials")
  const panel = page.getByRole("tabpanel")
  await cardTitled(page, "OAuth Applications").waitFor({ state: "visible" })
  await cardTitled(page, "Company AI providers").waitFor({ state: "visible" })
  await page.waitForTimeout(1500)
  assert.deepEqual(
    await panel.locator('[data-slot="card-title"]').allTextContents(),
    ["OAuth Applications", "Company AI providers"],
  )
  await capture(page, "credentials-tab", { widths: [1440, 1024] })
})

test("V10 Channels holds Mail Servers; #mail-servers lands on #channels", async (t) => {
  const page = await signedInPage(t)
  await open(page, CHANNELS)
  await assertTabActive(page, "Channels")
  const panel = page.getByRole("tabpanel")
  await cardTitled(page, "Mail Servers").waitFor({ state: "visible" })
  await page.waitForTimeout(1500)
  const titles = await panel
    .locator('[data-slot="card-title"]')
    .allTextContents()
  assert.ok(titles.includes("Channels"), `Channels card in ${titles}`)
  assert.ok(titles.includes("Mail Servers"), `Mail Servers card in ${titles}`)
  await capture(page, "channels-tab", { widths: [1440, 1024] })

  // The old alias: a fresh load of #mail-servers, rewritten with replace.
  await page.goto(`${BASE}/admin/server-configuration#mail-servers`)
  if (new URL(page.url()).pathname.startsWith("/login")) {
    await signIn(page)
    await open(page, "/admin/server-configuration#mail-servers")
  }
  await assertAtTab(page, "channels", "Channels")
  await cardTitled(page, "Mail Servers").waitFor({ state: "visible" })
  assert.equal(
    await page.getByRole("tab", { name: "Mail Servers" }).count(),
    0,
    "no Mail Servers tab",
  )
})

test("V11 compact lists are readable at 1440 and 1024; row menus work", async (t) => {
  const page = await signedInPage(t)
  const lists = [
    {
      route: CATALOG,
      card: "Addon Marketplaces",
      name: (c) => c.getByRole("link").first(),
      menu: (c) => c.getByRole("button", { name: "Open menu" }).first(),
      items: ["View Details", "Sync Now", "Delete"],
    },
    {
      route: CATALOG,
      card: "MCP Directory",
      name: (c) => c.locator('[id^="mcp-entry-title-"]').first(),
      menu: (c) =>
        c.getByRole("button", { name: /^Actions for the MCP server / }).first(),
      items: ["Edit", "Delete"],
    },
    {
      route: CREDENTIALS,
      card: "OAuth Applications",
      name: (c) => c.locator('[id^="oauth-app-title-"]').first(),
      menu: (c) =>
        c
          .getByRole("button", { name: /^Actions for the OAuth application / })
          .first(),
      items: ["Edit", "Delete"],
    },
  ]
  for (const width of [1440, 1024]) {
    await page.setViewportSize({ width, height: 1000 })
    for (const list of lists) {
      await open(page, list.route)
      const card = cardTitled(page, list.card)
      await card.waitFor({ state: "visible" })
      await page.waitForTimeout(1500)
      const label = `${list.card} @${width}`
      const name = list.name(card)
      if (!(await name.isVisible())) {
        console.log(`V11: ${label} has no rows, skipped`)
        continue
      }
      const cardBox = await card.boundingBox()
      const nameBox = await name.boundingBox()
      const menu = list.menu(card)
      await menu.waitFor({ state: "visible" })
      const menuBox = await menu.boundingBox()
      // Readable: a long name may ellipsize, but never to a stub, and a short
      // one must not be cut at all.
      const clipped = await name.evaluate(
        (el) => el.scrollWidth > el.clientWidth + 1,
      )
      assert.ok(
        nameBox.width >= 60 || !clipped,
        `${label}: name is ${nameBox.width}px wide and clipped`,
      )
      for (const [what, box] of [
        ["name", nameBox],
        ["menu", menuBox],
      ]) {
        assert.ok(
          box.x >= cardBox.x - 0.5 &&
            box.x + box.width <= cardBox.x + cardBox.width + 0.5,
          `${label}: ${what} inside the card`,
        )
      }
      assert.ok(
        menuBox.x >= nameBox.x + nameBox.width - 0.5,
        `${label}: menu right of the name`,
      )
      await menu.click()
      for (const item of list.items)
        await page
          .getByRole("menuitem", { name: item, exact: true })
          .waitFor({ state: "visible" })
      await page.keyboard.press("Escape")
      await page.getByRole("menuitem").first().waitFor({ state: "hidden" })
    }
  }

  // The MCP card with a filter applied, at 1024 (spec screenshot).
  await page.setViewportSize({ width: 1024, height: 1000 })
  await open(page, CATALOG)
  const mcp = cardTitled(page, "MCP Directory")
  await mcp.waitFor({ state: "visible" })
  await page.waitForTimeout(1500)
  await mcp.getByRole("button", { name: /Filters/ }).click()
  await page.getByRole("menuitemradio", { name: "Local process" }).click()
  await page.waitForTimeout(500)
  if (process.env.E2E_SHOTS)
    await mcp.screenshot({
      path: path.join(process.env.E2E_SHOTS, "mcp-card-filtered-1024.png"),
    })
})

test("V2 admin menu has the six remaining entries", async (t) => {
  const page = await signedInPage(t)
  await open(page, "/")
  await page.getByRole("button", { name: "Admin", exact: true }).click()
  const items = page.getByRole("menuitem")
  await items.first().waitFor()
  assert.deepEqual(await items.allTextContents(), [
    "Users",
    "User Groups",
    "Agent Environments",
    "Knowledge Sources",
    "AI Credentials",
    "Server Configuration",
  ])
  await capture(page, "admin-menu", { element: '[role="menu"]' })
})

test("V3 old admin routes redirect to #catalog (OAuth apps to #credentials)", async (t) => {
  const page = await signedInPage(t)
  for (const [route, hash, tab] of [
    ["/admin/marketplaces", "catalog", "Catalog"],
    ["/admin/mcp-directory", "catalog", "Catalog"],
    ["/admin/catalog", "catalog", "Catalog"],
    ["/admin/oauth-apps", "credentials", "Credentials"],
  ]) {
    await page.goto(`${BASE}${route}`)
    // The router redirects after `load`: wait until it has left the old route
    // before asking where it went.
    await page.waitForURL((url) => url.pathname !== route)
    if (new URL(page.url()).pathname.startsWith("/login")) {
      // A reload that did not keep the session: sign in, then load the old
      // route as an in-app navigation, which runs the same `beforeLoad`.
      await signIn(page)
      await open(page, route)
    }
    await assertAtTab(page, hash, tab)
    assert.equal(new URL(page.url()).pathname, "/admin/server-configuration")
  }
})

/** The header's Back button on a marketplace page: the one before the title. */
function marketplaceBack(page, name) {
  return page
    .locator(
      `xpath=//h1[normalize-space()=${JSON.stringify(name)}]/../preceding-sibling::button`,
    )
    .first()
}

test("V4 Catalog row -> marketplace detail -> Back lands on #catalog", async (t) => {
  const list = await api("/llm-plugins/marketplaces?include_public=true")
  const marketplace = list.data[0]
  if (!marketplace) return t.skip("no marketplace in the dev database")
  const page = await signedInPage(t)
  await open(page, CATALOG)
  await assertTabActive(page, "Catalog")
  const mCard = cardTitled(page, "Addon Marketplaces")
  const mLink = mCard.getByRole("link", { name: marketplace.name, exact: true })
  await revealRow(page, mCard, mLink)
  await mLink.click()
  await page.waitForURL(`**/admin/marketplace/${marketplace.id}`)
  await marketplaceBack(page, marketplace.name).click()
  await assertAtCatalog(page)
})

test("V4 marketplace delete (mocked) navigates to #catalog", async (t) => {
  const list = await api("/llm-plugins/marketplaces?include_public=true")
  const marketplace = list.data[0]
  if (!marketplace) return t.skip("no marketplace in the dev database")
  const page = await signedInPage(t)
  const deletes = []
  await page.route(
    `**/api/v1/llm-plugins/marketplaces/${marketplace.id}`,
    async (route) => {
      if (route.request().method() !== "DELETE") return route.fallback()
      deletes.push(route.request().url())
      await route.fulfill({
        status: 204,
        headers: {
          "access-control-allow-origin": BASE,
          "access-control-allow-credentials": "true",
        },
      })
    },
  )
  await open(page, `/admin/marketplace/${marketplace.id}`)
  await page.getByRole("heading", { name: marketplace.name }).waitFor()
  // The header's ⋯ is one of several menu triggers on the page; take the one
  // whose menu carries the delete item.
  const triggers = page.locator('button[aria-haspopup="menu"]')
  const count = await triggers.count()
  let opened = false
  for (let i = 0; i < count && !opened; i++) {
    await triggers.nth(i).click()
    try {
      await page
        .getByRole("menuitem", { name: "Delete Marketplace" })
        .waitFor({ timeout: 1500 })
      opened = true
    } catch {
      await page.keyboard.press("Escape")
    }
  }
  assert.ok(opened, "the header menu offers Delete Marketplace")
  await page.getByRole("menuitem", { name: "Delete Marketplace" }).click()
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: "Delete", exact: true })
    .click()
  await assertAtCatalog(page)
  assert.equal(deletes.length, 1, "the mocked DELETE was the only delete sent")
})

test("V4 plugin page Back with empty history falls back to #catalog", async (t) => {
  const list = await api("/llm-plugins/marketplaces?include_public=true")
  let pluginId
  for (const m of list.data) {
    const entries = await api(`/llm-plugins/marketplaces/${m.id}/entries`)
    if (entries.data[0]) {
      pluginId = entries.data[0].id
      break
    }
  }
  if (!pluginId) return t.skip("no plugin entry in any marketplace")
  const page = await signedInPage(t)
  await open(page, `/admin/marketplace/plugin/${pluginId}`)
  const back = page.getByRole("button", { name: "Back", exact: true })
  await back.waitFor()
  // A direct load has no recorded history.
  await page.evaluate(() => sessionStorage.removeItem("nav_history"))
  await back.click()
  await assertAtCatalog(page)
})

test("V5 marketplace add dialog opens and cancels", async (t) => {
  const page = await signedInPage(t)
  await open(page, CATALOG)
  const card = cardTitled(page, "Addon Marketplaces")
  await card.getByRole("button", { name: "Add marketplace" }).click()
  const dialog = page.getByRole("dialog")
  await dialog.getByText("Add addon marketplace").waitFor()
  await dialog.getByRole("button", { name: "Cancel" }).click()
  await dialog.waitFor({ state: "hidden" })
})

test("V5 auto-install add dialog opens and cancels", async (t) => {
  const page = await signedInPage(t)
  await open(page, CATALOG)
  const button = cardTitled(page, "Auto-install agents").getByRole("button", {
    name: "Add bundle",
  })
  await button.waitFor()
  await page.waitForTimeout(1000)
  if (await button.isDisabled())
    return t.skip("no bundle left to add (button disabled)")
  await button.click()
  const dialog = page.getByRole("dialog")
  await dialog.getByText("Add a bundle to auto-install").waitFor()
  await page.keyboard.press("Escape")
  await dialog.waitFor({ state: "hidden" })
})

test("V5 MCP directory: import dialog, then create, edit, delete a server", async (t) => {
  const title = `${RUN}-mcp`
  const edited = `${title}-edited`
  const page = await signedInPage(t)
  await open(page, CATALOG)
  const card = cardTitled(page, "MCP Directory")
  await card.waitFor()

  await card.getByRole("button", { name: "Import from opencinna" }).click()
  const importer = page.getByRole("dialog")
  await importer.getByText("Import from opencinna").first().waitFor()
  await importer.getByRole("button", { name: "Cancel" }).click()
  await importer.waitFor({ state: "hidden" })

  // Create: remote server, three steps.
  await card.getByRole("button", { name: "Add MCP server" }).click()
  const dialog = page.getByRole("dialog")
  await dialog.getByRole("radio").first().click()
  await dialog.locator("#add-mcp-url").fill(`https://${RUN}.example.com/mcp`)
  await dialog.getByRole("button", { name: "Next" }).click()
  await dialog.locator("#add-mcp-title").fill(title)
  await dialog.getByRole("button", { name: "Add server" }).click()
  await dialog.waitFor({ state: "hidden" })
  // The new row may sit on a later page: find it through the search.
  await card.getByPlaceholder("Search servers").fill(title)
  await card.getByRole("button", { name: title, exact: true }).waitFor()

  // Edit through the row.
  await card.getByRole("button", { name: title, exact: true }).click()
  const sheet = page.getByRole("dialog")
  await sheet.locator("#edit-mcp-title").fill(edited)
  await sheet.getByRole("button", { name: "Save", exact: true }).click()
  await sheet.waitFor({ state: "hidden" })
  await card.getByRole("button", { name: edited, exact: true }).waitFor()

  // Delete from the row menu.
  await card
    .getByRole("button", { name: `Actions for the MCP server ${edited}` })
    .click()
  await page.getByRole("menuitem", { name: "Delete" }).click()
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: "Delete server" })
    .click()
  await card
    .getByRole("button", { name: edited, exact: true })
    .waitFor({ state: "detached" })
  await card.getByText("No servers match.").waitFor()
})

test("V5 OAuth apps: create, edit, disable, delete an application", async (t) => {
  const name = `${RUN}-app`
  const edited = `${name}-edited`
  const page = await signedInPage(t)
  await open(page, CREDENTIALS)
  const card = cardTitled(page, "OAuth Applications")
  await card.waitFor()

  await card.getByRole("button", { name: "Add application" }).click()
  const dialog = page.getByRole("dialog")
  await dialog
    .locator("#add-oauth-app-authorization")
    .fill(`https://${RUN}.example.com/authorize`)
  await dialog
    .locator("#add-oauth-app-token")
    .fill(`https://${RUN}.example.com/token`)
  await dialog.getByRole("button", { name: "Next" }).click()
  await dialog.locator("#add-oauth-app-client-id").fill("e2e-client")
  await dialog.locator("#add-oauth-app-client-secret").fill("e2e-secret")
  await dialog.getByRole("button", { name: "Next" }).click()
  await dialog.locator("#add-oauth-app-name").fill(name)
  await dialog.getByRole("button", { name: "Add application" }).click()
  await dialog.waitFor({ state: "hidden" })
  await revealRow(page, card, card.getByRole("button", { name, exact: true }))

  await card.getByRole("button", { name, exact: true }).click()
  const sheet = page.getByRole("dialog")
  await sheet.locator("#edit-oauth-app-name").fill(edited)
  await sheet.getByRole("button", { name: "Save", exact: true }).click()
  await sheet.waitFor({ state: "hidden" })
  await revealRow(
    page,
    card,
    card.getByRole("button", { name: edited, exact: true }),
  )

  const actions = card.getByRole("button", {
    name: `Actions for the OAuth application ${edited}`,
  })
  await actions.click()
  await page.getByRole("menuitem", { name: "Disable" }).click()
  await actions.click()
  await page.getByRole("menuitem", { name: "Enable" }).waitFor()
  await page.getByRole("menuitem", { name: "Delete" }).click()
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: "Delete application" })
    .click()
  await card
    .getByRole("button", { name: edited, exact: true })
    .waitFor({ state: "detached" })
})

test("V7 empty OAuth app list in Add credential links to #credentials", async (t) => {
  const page = await signedInPage(t)
  await page.route(/\/api\/v1\/oauth-apps(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.fallback()
    const response = await route.fetch()
    await route.fulfill({ response, json: { data: [], count: 0 } })
  })
  await open(page, "/credentials")
  await page.getByRole("button", { name: "New Credential" }).first().click()
  const link = page.getByRole("link", {
    name: "Admin › Server Configuration › Credentials",
  })
  await link.waitFor()
  await link.click()
  await assertAtTab(page, "credentials", "Credentials")
})

test("P4 hash-aware back: an agent's tab survives a detail page", async (t) => {
  const agents = await api("/agents/?limit=1")
  const credentials = await api("/credentials/?limit=1")
  const agent = agents.data[0]
  const credential = credentials.data[0]
  if (!agent) return t.skip("no agent in the dev database")
  if (!credential) return t.skip("no credential to open as a detail page")
  const page = await signedInPage(t)
  await open(page, `/agent/${agent.id}#environments`)
  await assertTabActive(page, "Environments")
  await open(page, `/credential/${credential.id}`)
  const back = page.locator("button:has(svg.lucide-arrow-left)").first()
  await back.waitFor()
  await back.click()
  await page.waitForURL(
    (url) =>
      url.pathname === `/agent/${agent.id}` && url.hash === "#environments",
  )
  await assertTabActive(page, "Environments")
})

const CORS = {
  "access-control-allow-origin": new URL(BASE).origin,
  "access-control-allow-credentials": "true",
}

/**
 * A list of exactly one fake entry, answered in the browser: the "last entry"
 * state without touching the real list. Once deleted (also mocked) it is empty.
 */
async function stubOnlyEntry(page, listPath, entry, extra = {}) {
  let data = [entry]
  await page.route(
    (url) => url.pathname === `/api/v1${listPath}`,
    async (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      await route.fulfill({
        headers: CORS,
        json: { ...extra, data, count: data.length },
      })
    },
  )
  await page.route(
    (url) => url.pathname === `/api/v1${listPath}/${entry.id}`,
    async (route) => {
      if (route.request().method() !== "DELETE") return route.fallback()
      data = []
      await route.fulfill({ status: 204, headers: CORS })
    },
  )
}

const FAKE_ID = "00000000-0000-4000-8000-000000000001"
const FAKE_DATE = "2026-01-01T00:00:00Z"

const LAST_ENTRY_CASES = [
  {
    noun: "MCP server",
    route: CATALOG,
    card: "MCP Directory",
    listPath: "/mcp-directory/entries",
    entry: {
      id: FAKE_ID,
      name: "e2e/last",
      title: `${RUN}-last`,
      transport: "streamable-http",
      url: "https://last.example.com/mcp",
      auth: "none",
      verified: false,
      source: "manual",
      access: "default",
      created_at: FAKE_DATE,
      updated_at: FAKE_DATE,
    },
    confirm: "Delete server",
    add: "Add MCP server",
    empty: /No MCP servers in the directory yet/,
  },
  {
    noun: "OAuth application",
    route: CREDENTIALS,
    card: "OAuth Applications",
    listPath: "/admin/oauth-apps",
    entry: {
      id: FAKE_ID,
      name: `${RUN}-last`,
      authorization_endpoint: "https://last.example.com/authorize",
      token_endpoint: "https://last.example.com/token",
      default_service_uri: "https://last.example.com",
      client_id: "e2e-client",
      has_client_secret: true,
      scopes: "",
      token_endpoint_auth_method: "client_secret_post",
      agent_params: {},
      use_pkce: true,
      enabled: true,
      credential_count: 0,
      redirect_uri: "https://last.example.com/callback",
      created_at: FAKE_DATE,
      updated_at: FAKE_DATE,
    },
    extra: { redirect_uri: "https://last.example.com/callback" },
    confirm: "Delete application",
    add: "Add application",
    empty: /No OAuth applications yet/,
  },
]

for (const c of LAST_ENTRY_CASES) {
  test(`deleting the last ${c.noun} moves focus to Add`, async (t) => {
    const page = await signedInPage(t)
    await stubOnlyEntry(page, c.listPath, c.entry, c.extra)
    await open(page, c.route)
    const card = cardTitled(page, c.card)
    const label = c.entry.title ?? c.entry.name
    await card
      .getByRole("button", { name: `Actions for the ${c.noun} ${label}` })
      .click()
    await page.getByRole("menuitem", { name: "Delete" }).click()
    await page
      .getByRole("alertdialog")
      .getByRole("button", { name: c.confirm })
      .click()
    await card.getByText(c.empty).waitFor()
    await page.getByRole("alertdialog").waitFor({ state: "detached" })
    // Focus is handed back a tick after the dialog goes.
    await page.waitForTimeout(500)
    const add = card.getByRole("button", { name: c.add })
    assert.ok(
      await add.evaluate((el) => el === document.activeElement),
      "the Add button has focus",
    )
  })
}

test("Channels load failure offers Try again", async (t) => {
  const page = await signedInPage(t)
  let failing = true
  await page.route(
    (url) => url.pathname === "/api/v1/admin/server-channels",
    async (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      await route.fulfill(
        failing
          ? { status: 500, headers: CORS, json: { detail: "e2e failure" } }
          : { headers: CORS, json: [] },
      )
    },
  )
  await open(page, CHANNELS)
  const card = cardTitled(page, "Channels")
  const alert = card.getByRole("alert")
  await alert.getByText("Couldn't load channels").waitFor()
  failing = false
  await alert.getByRole("button", { name: "Try again" }).click()
  await card.getByText("No channels configured").waitFor()
})
