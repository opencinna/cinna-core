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
// P2 (plan capability_discovery_p2 §10): the card dispatches on kind, sub_kind
// and actions — knowledge, three agent variants and a generic fallback — and
// every primary action posts to `/act`. Every API call is intercepted;
// proposals come from the per-test list.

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
    action: null,
    brief: null,
    actions: ["install"],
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
    answers: { act: { json: installing } },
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
  assert.deepEqual(calls, [
    { id: "p-1", action: "act", body: { action: "install" } },
  ])
})

test("S2: Always install from the source, for all my agents", async (t) => {
  const { page, calls } = await openPage(t, {
    proposals: [proposal({ can_remember_source: true })],
    answers: {
      act: { json: proposal({ state: "installing", auto: false }) },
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
    {
      id: "p-1",
      action: "act",
      body: { action: "install", remember_source: "user" },
    },
  ])
})

test("item changed: the click does nothing but say so", async (t) => {
  const { page } = await openPage(t, {
    proposals: [proposal()],
    answers: {
      act: {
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
      act: async () => {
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

// ── P2: knowledge, agent and generic cards (UI spec S1–S5) ──────────────────

const KNOWLEDGE_ITEM = {
  ref: "knowledge:9a1f",
  kind: "knowledge",
  name: "Refund policy",
  title: "Refund policy",
  summary: "How refunds are approved and paid out",
  publisher: { name: "Support handbook", verified: false },
  source: {
    type: "knowledge_source",
    id: "ks-1",
    name: "Support handbook",
    trust: "admin",
  },
  web_url: "https://cinna.example/knowledge/art-1",
}

const BRIEF = `Draft the Q4 refund report. ${"Use the ledger export and flag outliers. ".repeat(40)}`.slice(
  0,
  1000,
)

function agentItem(subKind, overrides = {}) {
  const base = {
    own_agent: {
      title: "Finance assistant",
      publisher: { name: null, verified: false },
      source: {
        type: "own_agents",
        id: "core-own-agents",
        name: "Your agents",
        trust: "catalog",
      },
      agent: { sub_kind: "own_agent", agent_id: "a-1" },
      web_url: "https://cinna.example/agent/a-1",
    },
    discoverable_agent: {
      title: "Ledger bot",
      publisher: { name: "Dana Ortiz", verified: false },
      source: {
        type: "agent_connector",
        id: "core-shared-agents",
        name: "Shared agents",
        trust: "catalog",
      },
      agent: { sub_kind: "discoverable_agent", connector_id: "c-1" },
      web_url: null,
    },
    catalog_agent: {
      title: "Invoice reader",
      version: "2.1.0",
      publisher: { name: "ACME IT", verified: true },
      source: {
        type: "agent_catalog",
        id: "core-agent-catalog",
        name: "Agent catalog",
        trust: "catalog",
      },
      agent: { sub_kind: "catalog_agent", bundle_id: "invoice-reader" },
      web_url: "https://cinna.example/catalog/agents/install/invoice-reader",
    },
  }[subKind]
  return {
    ref: `agent:${subKind}`,
    kind: "agent",
    name: base.title,
    summary: `${base.title} summary`,
    ...base,
    ...overrides,
  }
}

const AGENT_ACTION = {
  own_agent: "delegate",
  discoverable_agent: "connect",
  catalog_agent: "install_agent",
}

function agentProposal(subKind, overrides = {}) {
  return proposal({
    ref: `agent:${subKind}`,
    kind: "agent",
    item: agentItem(subKind),
    reason: "The user wants this handled by a specialist.",
    actions: [AGENT_ACTION[subKind]],
    brief: subKind === "own_agent" ? BRIEF : null,
    ...overrides,
  })
}

const knowledgeProposal = (overrides = {}) =>
  proposal({
    ref: KNOWLEDGE_ITEM.ref,
    kind: "knowledge",
    item: KNOWLEDGE_ITEM,
    reason: "The policy answers the user's question.",
    actions: ["use_in_chat", "open"],
    ...overrides,
  })

const blockFor = (p) => ({
  messageId: p.message_id,
  calls: [{ ref: p.ref, reason: p.reason }],
})

const groupNamed = (page, prefix) =>
  page.getByRole("group", { name: new RegExp(`^${prefix}:`) })

test("S2 knowledge: title opens the article, Use in this chat shares it", async (t) => {
  const p = knowledgeProposal()
  const { page, calls } = await openPage(t, {
    proposals: [p],
    blocks: [blockFor(p)],
    answers: {
      act: {
        json: knowledgeProposal({
          state: "ready",
          action: "use_in_chat",
          outcome: { article_id: "art-1" },
        }),
      },
    },
  })
  const c = groupNamed(page, "Knowledge proposal")
  await expect(c).toHaveAccessibleName("Knowledge proposal: Refund policy")
  const open = c.getByRole("link", {
    name: "Refund policy, opens in a new tab",
  })
  await expect(open).toHaveAttribute("href", KNOWLEDGE_ITEM.web_url)
  await expect(open).toHaveAttribute("target", "_blank")
  // The source name is printed once, though it is also the publisher.
  await expect(c.getByText("Support handbook", { exact: true })).toHaveCount(1)
  await expect(c.getByText("Curated by your administrator")).toHaveCount(1)
  // Two controls: Open is the title, never a button.
  await expect(c.getByRole("button")).toHaveText(["Use in this chat", "Dismiss"])

  await c.getByRole("button", { name: "Use in this chat" }).click()
  await expect(c.getByText("Shared with the agent")).toBeVisible()
  await expect(c.getByText("Agent:")).toHaveCount(0)
  assert.deepEqual(calls, [
    { id: "p-1", action: "act", body: { action: "use_in_chat" } },
  ])
})

test("S3 own agent: the labelled brief scrolls, Delegate runs the handover", async (t) => {
  const p = agentProposal("own_agent")
  const { page, calls } = await openPage(t, {
    proposals: [p],
    blocks: [blockFor(p)],
    answers: {
      act: {
        json: agentProposal("own_agent", {
          state: "installing",
          action: "delegate",
          progress: [{ step: "handover", status: "running" }],
        }),
      },
    },
  })
  const c = groupNamed(page, "Agent proposal")
  await expect(c).toHaveAccessibleName("Agent proposal: Finance assistant")
  await expect(c.getByText("Your agents")).toBeVisible()
  // Own agents carry no trust glyph: "published to the catalog" would be false.
  await expect(c.getByText(/Published to this instance/)).toHaveCount(0)
  await expect(
    c.getByText("Agent's brief for Finance assistant:"),
  ).toBeVisible()
  const briefBox = c.locator("p", { hasText: "Agent's brief for" })
  await expect(briefBox).toContainText(BRIEF.slice(-40))
  await expect(briefBox).toHaveClass(/max-h-48/)
  await expect(briefBox).toHaveClass(/overflow-y-auto/)
  await expect(c.getByRole("button")).toHaveText(["Delegate", "Dismiss"])

  await c.getByRole("button", { name: "Delegate" }).click()
  await expect(c.getByText("Creating the task")).toBeVisible()
  assert.deepEqual(calls, [
    { id: "p-1", action: "act", body: { action: "delegate" } },
  ])
})

test("S3 discoverable agent: the sharer on the source line, Connect, kind-aware refusal", async (t) => {
  const p = agentProposal("discoverable_agent")
  const refused = agentProposal("discoverable_agent", {
    id: "p-2",
    message_id: "m-2",
    state: "refused",
    refusal: { code: "already_installed", message: "x" },
  })
  const { page, calls } = await openPage(t, {
    proposals: [p, refused],
    blocks: [blockFor(p), blockFor(refused)],
    answers: {
      act: {
        json: agentProposal("discoverable_agent", {
          state: "ready",
          action: "connect",
          outcome: {
            credential_id: "cred-1",
            provider_agent_id: "a-7",
            provider_agent_name: "Ledger bot",
          },
        }),
      },
    },
  })
  const [c, r] = [
    groupNamed(page, "Agent proposal").nth(0),
    groupNamed(page, "Agent proposal").nth(1),
  ]
  await expect(c.getByText("Dana Ortiz")).toBeVisible()
  await expect(c.getByText("Shared agents")).toBeVisible()
  await expect(c.locator("a")).toHaveCount(0)
  await expect(c.getByText("Agent's brief", { exact: false })).toHaveCount(0)
  await expect(r.getByText("Already connected to this agent.")).toBeVisible()

  await c.getByRole("button", { name: "Connect" }).click()
  await expect(
    c.getByText(
      "Connected — its tools are available from the agent's next turn",
    ),
  ).toBeVisible()
  assert.deepEqual(calls, [
    { id: "p-1", action: "act", body: { action: "connect" } },
  ])
})

test("S3 catalog agent: version, catalog glyph, Install as new agent, ready links the agent", async (t) => {
  const p = agentProposal("catalog_agent")
  const ready = agentProposal("catalog_agent", {
    id: "p-2",
    message_id: "m-2",
    state: "ready",
    action: "install_agent",
    outcome: { agent_id: "a-9", agent_name: "Invoice reader (2)" },
  })
  const { page, calls } = await openPage(t, {
    proposals: [p, ready],
    blocks: [blockFor(p), blockFor(ready)],
    answers: {
      act: {
        json: agentProposal("catalog_agent", {
          state: "installing",
          action: "install_agent",
          progress: [{ step: "create_agent", status: "running" }],
        }),
      },
    },
  })
  const [c, done] = [
    groupNamed(page, "Agent proposal").nth(0),
    groupNamed(page, "Agent proposal").nth(1),
  ]
  await expect(c.getByText("v2.1.0")).toBeVisible()
  await expect(
    c.getByText("Published to this instance's agent catalog"),
  ).toHaveCount(1)
  await expect(
    c.getByRole("link", { name: "Invoice reader, opens in a new tab" }),
  ).toHaveAttribute("href", agentItem("catalog_agent").web_url)
  const installed = done.getByRole("link", { name: "Invoice reader (2)" })
  await expect(installed).toHaveAttribute("href", "/agent/a-9")
  await expect(installed).not.toHaveAttribute("target", "_blank")

  await c.getByRole("button", { name: "Install as new agent" }).click()
  await expect(c.getByText("Installing the agent")).toBeVisible()
  assert.deepEqual(calls, [
    { id: "p-1", action: "act", body: { action: "install_agent" } },
  ])
})

test("S3 failed and gone: verb sentences, Retry, toasts on act errors", async (t) => {
  const failed = agentProposal("own_agent", {
    state: "failed",
    action: "delegate",
    error: { code: "handover_failed", message: "" },
  })
  const p = agentProposal("own_agent", { id: "p-2", message_id: "m-2" })
  const { page } = await openPage(t, {
    proposals: [failed, p],
    blocks: [blockFor(failed), blockFor(p)],
    answers: {
      act: {
        status: 422,
        json: {
          detail: { code: "action_not_available", message: "nope" },
        },
      },
    },
  })
  const [f, c] = [
    groupNamed(page, "Agent proposal").nth(0),
    groupNamed(page, "Agent proposal").nth(1),
  ]
  await expect(f.getByText("Delegating failed.")).toBeVisible()
  await expect(f.getByRole("button", { name: "Retry" })).toBeVisible()
  await c.getByRole("button", { name: "Delegate" }).click()
  await expect(
    page.getByText("This action isn't available any more"),
  ).toBeVisible()
})

test("S4 generic: an unknown kind or only unknown actions get header, summary and Dismiss", async (t) => {
  const unknownKind = proposal({
    ref: "workflow:1",
    kind: "workflow",
    item: {
      ...ITEM,
      ref: "workflow:1",
      kind: "workflow",
      title: "Nightly sync",
      summary: "Runs every night",
    },
    actions: ["schedule"],
  })
  const unknownAction = knowledgeProposal({
    id: "p-2",
    message_id: "m-2",
    actions: ["summarize"],
  })
  const { page, calls } = await openPage(t, {
    proposals: [unknownKind, unknownAction],
    blocks: [blockFor(unknownKind), blockFor(unknownAction)],
    answers: {
      dismiss: { json: { ...unknownKind, state: "dismissed" } },
    },
  })
  const [g, k] = [
    groupNamed(page, "Proposal").nth(0),
    groupNamed(page, "Proposal").nth(1),
  ]
  await expect(g).toHaveAccessibleName("Proposal: Nightly sync")
  await expect(k).toHaveAccessibleName("Proposal: Refund policy")
  await expect(g.getByText("Runs every night")).toBeVisible()
  // An unknown kind's text is not vetted: no reason box, no link, no badge.
  await expect(g.getByText("Agent:")).toHaveCount(0)
  await expect(g.locator("a")).toHaveCount(0)
  await expect(g.getByRole("button")).toHaveText(["Dismiss"])
  await g.getByRole("button", { name: "Dismiss" }).click()
  await expect(g.getByText("Dismissed")).toBeVisible()
  await expect(g).toBeFocused()
  assert.deepEqual(calls, [{ id: "p-1", action: "dismiss", body: null }])
})

test("a refused agent proposal with no item still shows the agent card and sentence", async (t) => {
  const gone = proposal({
    ref: "agent:7f1c2d3e-0000-4000-8000-000000000000",
    kind: "agent",
    state: "refused",
    item: null,
    actions: [],
    refusal: { code: "not_found" },
  })
  const { page } = await openPage(t, {
    proposals: [gone],
    blocks: [blockFor(gone)],
  })
  await expect(
    page.getByText("This agent is no longer available to you."),
  ).toBeVisible()
})

test("S5: continuation lines are keyed by state and action", async (t) => {
  const base = {
    session_id: "session-1",
    role: "user",
    timestamp: "2026-12-06T10:00:00",
    status: "",
    sent_to_agent_status: "sent",
    files: [],
    content: "[Cinna] Continue the task.",
  }
  const notices = [
    ["ready", "use_in_chat", "Refund policy"],
    ["ready", "delegate", "Finance assistant"],
    ["ready", "install_agent", "Invoice reader"],
    ["ready", "connect", "Ledger bot", undefined, "agent"],
    ["failed", "delegate", "Finance assistant"],
    ["failed", "install_agent", "Invoice reader"],
    ["failed", "connect", "Ledger bot", undefined, "agent"],
    ["ready", "install", "odoo"],
    ["dismissed", "delegate", "Finance assistant"],
    ["ready", "teleport", "Thing"],
    ["failed", "connect", "odoo", "[Cinna] Installing odoo failed: boom.", "mcp"],
    ["failed", "connect", "Old agent row"],
  ]
  const { page } = await openPage(t, {
    blocks: [],
    messages: notices.map(([state, action, title, content, itemKind], i) => ({
      ...base,
      ...(content ? { content } : {}),
      id: `n-${i}`,
      sequence_number: i,
      message_metadata: {
        system_notice: {
          kind: "capability_proposal",
          proposal_id: `p-${i}`,
          state,
          action,
          title,
          ...(itemKind ? { item_kind: itemKind } : {}),
        },
      },
    })),
  })
  for (const sentence of [
    "Told the agent: you shared Refund policy",
    "Told the agent: you delegated the work to Finance assistant",
    "Told the agent: Invoice reader is installed as a new agent",
    "Told the agent: Ledger bot is connected",
    "Told the agent: delegating to Finance assistant failed",
    "Told the agent: installing Invoice reader as a new agent failed",
    "Told the agent: connecting Ledger bot failed",
    "Told the agent: odoo is installed",
    "Told the agent: you dismissed Finance assistant",
    "Told the agent: Thing is installed",
    "Told the agent: installing odoo failed",
    "Told the agent: installing Old agent row failed",
  ]) {
    await expect(page.getByText(sentence, { exact: true })).toBeVisible()
  }
})

test("screenshots: knowledge and own agent proposed (light)", async (t) => {
  const k = knowledgeProposal({ id: "p-k", message_id: "m-k" })
  const a = agentProposal("own_agent", { id: "p-a", message_id: "m-a" })
  const { page } = await openPage(t, {
    proposals: [k, a],
    blocks: [blockFor(k), blockFor(a)],
  })
  await expect(groupNamed(page, "Agent proposal")).toBeVisible()
  await shot(page, "capability-card-p2-proposed-light")
})

test("screenshots: own agent ready, catalog installing, generic (dark)", async (t) => {
  const ready = agentProposal("own_agent", {
    id: "p-r",
    message_id: "m-r",
    state: "ready",
    action: "delegate",
    outcome: {
      task_id: "t-1",
      task_ref: "TASK-12",
      agent_id: "a-1",
      agent_name: "Finance assistant",
    },
  })
  const installing = agentProposal("catalog_agent", {
    id: "p-i",
    message_id: "m-i",
    state: "installing",
    action: "install_agent",
    progress: [{ step: "create_agent", status: "running" }],
  })
  const generic = proposal({
    id: "p-g",
    message_id: "m-g",
    ref: "workflow:1",
    kind: "workflow",
    item: {
      ...ITEM,
      ref: "workflow:1",
      kind: "workflow",
      title: "Nightly sync",
      summary: "Runs every night and reports drift to the owner.",
    },
    actions: ["schedule"],
  })
  const { page } = await openPage(t, {
    dark: true,
    proposals: [ready, installing, generic],
    blocks: [blockFor(ready), blockFor(installing), blockFor(generic)],
  })
  const taskLink = page.getByRole("link", { name: "TASK-12" })
  await expect(taskLink).toHaveAttribute("href", "/task/t-1")
  await expect(
    page.getByText(/Delegated to Finance assistant as task/),
  ).toBeVisible()
  await expect(page.getByText("Installing the agent")).toBeVisible()
  await shot(page, "capability-card-p2-final-dark")
})
