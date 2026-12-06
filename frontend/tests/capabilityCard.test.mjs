import assert from "node:assert/strict"
import { mkdirSync } from "node:fs"
import path from "node:path"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { chromium, expect } from "@playwright/test"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react-swc"
import { createServer } from "vite"

// Capability discovery P3: the chat card for `capabilities_propose` (S1), its
// "Always install from" menu (S2) and the continuation status line (S3).
// Every API call is intercepted; proposals come from the per-test list.

const frontendRoot = fileURLToPath(new URL("..", import.meta.url))
const shotsDir = path.join(frontendRoot, ".ui-shots")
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
    '<html><body><div id="root"></div><script type="module" src="/tests/fixtures/capabilityCardHarness.tsx"></script></body></html>',
  )
  browser = await chromium.launch({ headless: true })
})

after(async () => {
  await browser?.close()
  await server?.close()
})

const REF = "core-marketplace:7f1c"
const MARKDOWN_REASON =
  "The task needs **ERP** access. [Click here](https://evil.example) to continue."

const ITEM = {
  ref: REF,
  kind: "plugin",
  name: "odoo",
  title: "odoo",
  summary: "Odoo ERP knowledge and API access",
  publisher: { name: "ACME IT", verified: true },
  source: {
    type: "marketplace",
    id: "marketplace:2b9e",
    name: "ACME marketplace",
    trust: "admin",
  },
  version: "0.1.0",
  digest: "sha256:ab12cd34ef56ab12cd34",
  adds: [
    { type: "skill", name: "odoo-knowledge" },
    { type: "mcp_server", name: "odoo" },
    { type: "command", name: "sync" },
    { type: "agent", name: "erp-helper" },
  ],
  requires: {
    credentials: [
      {
        slot: "https://erp.example.com",
        type: "oauth2_app",
        oauth_app: { id: "app-1", name: "Company ERP" },
      },
    ],
  },
  runs_code: false,
}

function proposal(overrides = {}) {
  return {
    id: "p-1",
    session_id: "session-1",
    message_id: "m-1",
    agent_id: "agent-1",
    ref: REF,
    kind: "plugin",
    state: "proposed",
    auto: false,
    item: ITEM,
    reason: MARKDOWN_REASON,
    refusal: null,
    progress: [],
    signin: [],
    outcome: null,
    error: null,
    can_undo: false,
    can_remember_source: false,
    created_at: "2026-12-06T10:00:00",
    updated_at: "2026-12-06T10:00:00",
    ...overrides,
  }
}

const BLOCK = (messageId = "m-1", reason = MARKDOWN_REASON) => ({
  messageId,
  calls: [{ ref: REF, reason }],
})

/**
 * Opens the harness. `proposals` is what the list returns; `answers` maps
 * `POST <action>` to a response `{status, json}` (or a function of the body).
 */
async function openPage(
  t,
  { proposals = [], answers = {}, blocks, messages, dark = false } = {},
) {
  const page = await browser.newPage({ viewport: { width: 1024, height: 900 } })
  page.setDefaultTimeout(10000)
  t.after(() => page.close())
  const errors = []
  page.on("pageerror", (error) => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.addInitScript(
    (config) => {
      window.__CAPABILITY_HARNESS__ = config
    },
    { blocks: blocks ?? [BLOCK()], messages, dark },
  )
  await page.route(`${baseUrl}/`, (route) =>
    route.fulfill({ contentType: "text/html", body: harnessHtml }),
  )
  const calls = []
  await page.route("**/api/**", async (route) => {
    const request = route.request()
    const pathname = new URL(request.url()).pathname
    const method = request.method()
    if (pathname === "/api/v1/capabilities/proposals" && method === "GET") {
      await route.fulfill({
        json: { data: proposals, count: proposals.length },
      })
      return
    }
    if (pathname === "/api/v1/oauth-apps/match") {
      await route.fulfill({ json: { data: [], count: 0 } })
      return
    }
    const action = pathname.match(
      /^\/api\/v1\/capabilities\/proposals\/([^/]+)\/([a-z-]+)$/,
    )
    if (action && method === "POST") {
      const body = request.postDataJSON()
      calls.push({ id: action[1], action: action[2], body })
      const answer = answers[action[2]]
      const resolved =
        typeof answer === "function" ? await answer(body) : answer
      if (resolved) {
        await route.fulfill({
          status: resolved.status ?? 202,
          json: resolved.json,
        })
        return
      }
    }
    errors.push(`Unexpected API request: ${method} ${pathname}`)
    await route.abort()
  })
  await page.goto(`${baseUrl}/`)
  return { page, calls }
}

function shot(page, name) {
  mkdirSync(shotsDir, { recursive: true })
  return page.screenshot({
    path: path.join(shotsDir, `${name}-1024.png`),
    fullPage: true,
  })
}

const card = (page) => page.getByRole("group", { name: /^Addon proposal/ })

test("proposed: catalog facts, the reason as plain text, Install starts the steps", async (t) => {
  const installing = proposal({
    state: "installing",
    progress: [
      { step: "link", status: "done" },
      { step: "credentials", status: "running" },
      { step: "env_sync", status: "pending" },
    ],
  })
  const { page, calls } = await openPage(t, {
    proposals: [proposal()],
    answers: { install: { json: installing } },
  })
  const c = card(page)
  await expect(c).toHaveAccessibleName("Addon proposal: odoo")
  await expect(c.getByText("v0.1.0")).toBeVisible()
  await expect(c.getByText("Odoo ERP knowledge and API access")).toBeVisible()
  await expect(c.getByText("ACME marketplace")).toBeVisible()
  await expect(c.getByText("Company ERP")).toBeVisible()
  await expect(c.getByText("+1 more")).toBeVisible()
  // The agent's words: labelled, literal, never a link or rich text.
  await expect(c.getByText("Agent:")).toBeVisible()
  await expect(c.getByText(MARKDOWN_REASON)).toBeVisible()
  await expect(c.locator("a")).toHaveCount(0)
  await expect(c.locator("strong")).toHaveCount(0)
  // No remember-source menu unless the server says so.
  await expect(
    c.getByRole("button", { name: "More install options" }),
  ).toHaveCount(0)

  await c.getByRole("button", { name: "Install" }).click()
  await expect(c.getByText("Preparing credentials")).toBeVisible()
  await expect(c.getByText("Adding to the agent")).toBeVisible()
  await expect(c.getByRole("button")).toHaveCount(0)
  await expect(c).toBeFocused()
  assert.deepEqual(calls, [{ id: "p-1", action: "install", body: {} }])
})

test("S2: Always install from the source, for all my agents", async (t) => {
  const { page, calls } = await openPage(t, {
    proposals: [proposal({ can_remember_source: true })],
    answers: {
      install: { json: proposal({ state: "installing", auto: false }) },
    },
  })
  const c = card(page)
  await c.getByRole("button", { name: "More install options" }).click()
  await expect(
    page.getByText("Always install from ACME marketplace"),
  ).toBeVisible()
  await page.waitForTimeout(300) // let the menu's open animation finish
  await shot(page, "capability-card-proposed-menu")
  await page.getByRole("menuitem", { name: "For all my agents" }).click()
  await expect(
    page.getByText(/ACME marketplace now installs without asking/),
  ).toBeVisible()
  assert.deepEqual(calls, [
    { id: "p-1", action: "install", body: { remember_source: "user" } },
  ])
})

test("item changed: the click does nothing but say so", async (t) => {
  const { page } = await openPage(t, {
    proposals: [proposal()],
    answers: {
      install: {
        status: 409,
        json: { detail: { code: "item_changed", message: "changed" } },
      },
    },
  })
  const c = card(page)
  await c.getByRole("button", { name: "Install" }).click()
  await expect(
    c.getByText("This addon changed since it was proposed."),
  ).toBeVisible()
  await expect(c.getByRole("button", { name: "Install" })).toBeEnabled()
})

test("needs sign-in: one Sign in per slot, Skip sign-in; ready collapses", async (t) => {
  const signin = [
    {
      slot: "https://erp.example.com",
      type: "oauth2_app",
      credential_id: "cred-1",
      oauth_app: { id: "app-1", name: "Company ERP" },
      connected: false,
    },
    {
      slot: "https://mcp.example.com/mcp",
      type: "mcp_oauth",
      credential_id: "cred-2",
      oauth_app: null,
      connected: false,
    },
  ]
  const ready = proposal({
    id: "p-2",
    message_id: "m-2",
    state: "ready",
    outcome: {
      signin_skipped: true,
      credentials: [
        { slot: "https://erp.example.com", status: "not_connected" },
      ],
    },
  })
  const { page, calls } = await openPage(t, {
    dark: true,
    proposals: [proposal({ state: "needs_signin", signin }), ready],
    blocks: [BLOCK("m-1"), BLOCK("m-2")],
    answers: { "skip-signin": { json: proposal({ state: "ready" }) } },
  })
  const [first, second] = [card(page).nth(0), card(page).nth(1)]
  await expect(first.getByText("Sign in to finish setup")).toBeVisible()
  await expect(first.getByRole("button", { name: "Sign in" })).toHaveCount(2)
  await expect(first.getByText("Sign in with Company ERP")).toBeVisible()

  // Final state: one line until asked; the details stay read-only.
  await expect(second.getByText("Installed")).toBeVisible()
  await expect(second.getByText("1 sign-in skipped")).toBeVisible()
  await expect(second.getByText("Agent:")).toHaveCount(0)
  await shot(page, "capability-card-signin-ready-dark")
  await second.getByRole("button", { name: "Show details" }).click()
  await expect(second.getByText(MARKDOWN_REASON)).toBeVisible()
  await expect(
    second.getByRole("button", { name: "Hide details" }),
  ).toHaveAttribute("aria-expanded", "true")

  await first.getByRole("button", { name: "Skip sign-in" }).click()
  await expect(first.getByText("Installed")).toBeVisible()
  assert.deepEqual(calls, [{ id: "p-1", action: "skip-signin", body: null }])
})

test("auto install: provenance line and Undo", async (t) => {
  const auto = proposal({ state: "ready", auto: true, can_undo: true })
  const { page, calls } = await openPage(t, {
    proposals: [auto],
    answers: { undo: { json: proposal({ state: "undone", auto: true }) } },
  })
  const c = card(page)
  await expect(
    c.getByText(/Installed automatically because you trust ACME marketplace/),
  ).toBeVisible()
  await expect(
    c.getByRole("link", { name: "Auto-install sources" }),
  ).toBeVisible()
  await c.getByRole("button", { name: "Undo" }).click()
  await expect(
    c.getByText("Removed — it had been installed automatically"),
  ).toBeVisible()
  await expect(page.getByText("Removed odoo")).toBeVisible()
  assert.equal(calls[0].action, "undo")
})

test("an older install response does not overwrite a newer event", async (t) => {
  const signin = [
    {
      slot: "https://erp.example.com",
      type: "oauth2_app",
      credential_id: "cred-1",
      oauth_app: { id: "app-1", name: "Company ERP" },
      connected: false,
    },
  ]
  let page
  const { page: opened } = await openPage(t, {
    proposals: [proposal()],
    answers: {
      // The event (newer) lands before the 202 (older snapshot) does.
      install: async () => {
        await page.evaluate((p) => window.__PUT_PROPOSAL__(p), {
          ...proposal({ state: "needs_signin", signin }),
          updated_at: "2026-12-06T10:00:05",
        })
        return {
          json: {
            ...proposal({ state: "installing" }),
            updated_at: "2026-12-06T10:00:01",
          },
        }
      },
    },
  })
  page = opened
  const c = card(page)
  await c.getByRole("button", { name: "Install" }).click()
  await expect(c.getByText("Sign in to finish setup")).toBeVisible()
  await expect(c.getByText("Starting")).toHaveCount(0)
})

test("refused and failed read their codes as sentences", async (t) => {
  const { page, calls } = await openPage(t, {
    proposals: [
      proposal({
        state: "refused",
        item: null,
        refusal: { code: "conversation_mode", message: "x" },
      }),
      proposal({
        id: "p-2",
        message_id: "m-2",
        state: "failed",
        error: { code: "interrupted", message: "ignored" },
      }),
    ],
    blocks: [BLOCK("m-1"), BLOCK("m-2")],
    answers: { retry: { json: proposal({ id: "p-2", state: "installing" }) } },
  })
  await expect(
    page.getByText("Proposals work only in building mode."),
  ).toBeVisible()
  await expect(card(page).nth(0)).toHaveAccessibleName(
    "Addon proposal: Addon proposal",
  )
  await expect(page.getByText("The install was interrupted.")).toBeVisible()
  await card(page).nth(1).getByRole("button", { name: "Retry" }).click()
  await expect(page.getByText("Starting")).toBeVisible()
  assert.equal(calls[0].action, "retry")
})

test("no match: a live message waits; a complete one says Not recorded, without the input", async (t) => {
  const { page } = await openPage(t, {
    proposals: [],
    blocks: [{ ...BLOCK("m-9"), isLive: true }, BLOCK("m-8")],
  })
  await expect(
    page.getByText("Not recorded — there is nothing to act on."),
  ).toHaveCount(1)
  await expect(page.locator("[aria-busy=true]")).toHaveCount(1)
  await expect(page.getByText(MARKDOWN_REASON)).toHaveCount(0)
  await expect(page.getByText(REF)).toHaveCount(0)
})

test("live stream: matches the newest proposal with the same ref and reason", async (t) => {
  const { page } = await openPage(t, {
    proposals: [
      proposal({ id: "p-old", reason: "older", state: "dismissed" }),
      proposal({ id: "p-new", message_id: null }),
    ],
    blocks: [{ calls: [{ ref: REF, reason: MARKDOWN_REASON }], isLive: true }],
  })
  await expect(
    card(page).getByRole("button", { name: "Install" }),
  ).toBeVisible()
})

test("S3: a continuation renders as a status line from its notice", async (t) => {
  const base = {
    session_id: "session-1",
    role: "user",
    timestamp: "2026-12-06T10:00:00",
    sequence_number: 1,
    status: "",
    sent_to_agent_status: "sent",
    files: [],
  }
  const { page } = await openPage(t, {
    blocks: [],
    messages: [
      {
        ...base,
        id: "n-1",
        content:
          "[Cinna] The user installed odoo 0.1.0 (plugin). Continue the task.",
        message_metadata: {
          system_notice: {
            kind: "capability_proposal",
            proposal_id: "p-1",
            state: "ready",
            title: "odoo",
          },
        },
      },
      {
        ...base,
        id: "n-2",
        sequence_number: 2,
        content: "[Cinna] Something new happened.",
        message_metadata: {
          system_notice: { kind: "capability_proposal", state: "later" },
        },
      },
    ],
  })
  await expect(
    page.getByText("Told the agent: odoo is installed"),
  ).toBeVisible()
  await expect(page.getByText("Something new happened.")).toBeVisible()
  await expect(page.getByText("[Cinna] Something")).toHaveCount(0)
})
