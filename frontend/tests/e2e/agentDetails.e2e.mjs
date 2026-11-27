// Agent Details end-to-end (plan §7, V8): runs against the real stack.
//
//   E2E_BASE_URL=http://localhost:5199 npm run test:agent-details:e2e
//
// E2E_BASE_URL (default http://localhost:5173) is the SPA; E2E_API_URL
// (default http://localhost:8000) is the API it talks to. The docker frontend
// on :5173 serves the image's build, so point E2E_BASE_URL at a Vite dev
// server (`npx vite --port 5199`, then http://localhost:5199 — `localhost`, which
// the backend's CORS list allows) or rebuild the image first. The
// superuser credentials come from the repo's .env (FIRST_SUPERUSER*).
//
// The SPA reads the real catalog and agents; only the Details responses are
// replaced (`page.route`), so every assertion runs against a known document —
// an HTML page, a platform summary, a warnings list — whatever the dev
// database's agents carry. A check whose host data is missing (no cloud
// agent, no desktop agent with two versions, no agent of one's own) skips
// with the reason rather than passing.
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

/** The exact sandbox contract C5 names for the web. */
const SANDBOX = "allow-popups allow-popups-to-escape-sandbox"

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

async function api(url) {
  const response = await fetch(`${API}/api/v1${url}`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  const text = await response.text()
  if (!response.ok) throw new Error(`GET ${url} → ${response.status} ${text}`)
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
  await browser?.close()
})

/**
 * A browser context signed in as the superuser. The SPA keeps its access token
 * in memory only (a token in localStorage is no longer read), and the login
 * form reloads the page, which restores the session from the cookie only for
 * an origin the backend trusts. So: on a Vite dev server, hand the token to
 * the app's own session module (the same module instance the app runs); on a
 * built image, sign in through the form. Move around with `open` (in-app
 * navigation) afterwards, never `page.goto`, which reloads.
 */
async function signedInPage(t, { colorScheme, theme } = {}) {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
    ...(colorScheme ? { colorScheme } : {}),
  })
  // The app's own theme setting, read by ThemeProvider on mount.
  if (theme) {
    await context.addInitScript((value) => {
      localStorage.setItem("vite-ui-theme", value)
    }, theme)
  }
  let page
  t.after(async () => {
    // E2E_SHOTS=<dir> keeps the last frame of every test, for a failure.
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
  const injected = await page.evaluate(async (value) => {
    try {
      const session = await import(/* @vite-ignore */ "/src/lib/authSession.ts")
      session.setSession(value)
      return true
    } catch {
      return false
    }
  }, token)
  if (!injected) {
    await page
      .getByPlaceholder("user@example.com")
      .fill(readEnv("FIRST_SUPERUSER"))
    await page
      .getByPlaceholder("Password", { exact: true })
      .fill(readEnv("FIRST_SUPERUSER_PASSWORD"))
    await page.getByRole("button", { name: "Log In" }).click()
    await page.waitForURL((url) => !url.pathname.startsWith("/login"))
  }
  return page
}

/** In-app navigation: TanStack Router follows `popstate`. */
async function open(page, route) {
  await page.evaluate((to) => {
    window.history.pushState({}, "", to)
    window.dispatchEvent(new PopStateEvent("popstate"))
  }, route)
}

const SUMMARY_HEADING = "E2E platform summary heading"
const PAGE_HEADING = "E2E publisher page heading"

function detailsBody({ source = "custom", warnings = [], extra = "" } = {}) {
  const generated = `## ${SUMMARY_HEADING}\n\nGenerated from the agent's settings.`
  return {
    source,
    format: source === "custom" ? "html" : "markdown",
    content:
      source === "custom"
        ? `<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'"></head><body><h1>${PAGE_HEADING}</h1>${extra}<script>document.body.dataset.ran = "yes"</script></body></html>`
        : generated,
    generated: { format: "markdown", content: generated },
    warnings,
    revision_number: null,
    etag: '"sha256-e2e"',
  }
}

/**
 * Replace the Details responses matching `pattern` with `body`, keeping the
 * real response's headers (CORS) and recording every request URL.
 */
async function stubDetails(page, pattern, body) {
  const seen = []
  await page.route(pattern, async (route) => {
    seen.push(route.request().url())
    const response = await route.fetch()
    await route.fulfill({ response, status: 200, json: body })
  })
  return seen
}

/**
 * With E2E_SHOTS=<dir>, write `<name>-<width>.png` per width: a tall viewport
 * stands in for a full page (the app scrolls an inner region), or only
 * `element` when given. The viewport is restored afterwards.
 */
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

/** A card located by its exact title. */
function cardTitled(page, title) {
  return page.locator('[data-slot="card"]', {
    has: page.locator('[data-slot="card-title"]', {
      hasText: new RegExp(`^${title}$`),
    }),
  })
}

test("install page: Details sits above Service credentials, sandboxed, with the summary switch", async (t) => {
  const items = await api("/catalog/items?kind=agent&runs_on=cloud")
  const item = items.data[0]
  if (!item) return t.skip("no cloud agent in the catalog")

  const page = await signedInPage(t)
  await stubDetails(page, "**/api/v1/catalog/items/*/details**", detailsBody())
  await open(page, `/catalog/agents/install/${item.id}`)

  const details = cardTitled(page, "Details")
  const credentials = cardTitled(page, "Service credentials")
  await details.waitFor()
  await credentials.waitFor()
  const detailsBox = await details.boundingBox()
  const credentialsBox = await credentials.boundingBox()
  assert.ok(
    detailsBox.y + detailsBox.height <= credentialsBox.y,
    `Details (${detailsBox.y}) must sit above Service credentials (${credentialsBox.y})`,
  )

  const iframe = details.locator("iframe")
  await iframe.waitFor()
  const sandbox = await iframe.getAttribute("sandbox")
  assert.equal(sandbox, SANDBOX)
  assert.ok(!sandbox.includes("allow-scripts"), "no allow-scripts")
  assert.ok(!sandbox.includes("allow-same-origin"), "no allow-same-origin")
  assert.equal(await iframe.getAttribute("src"), null, "srcdoc only, no src")
  const frame = await iframe.elementHandle().then((h) => h.contentFrame())
  await frame.getByRole("heading", { name: PAGE_HEADING }).waitFor()
  assert.equal(
    await frame
      .evaluate(() => document.body.dataset.ran ?? null)
      .catch(() => null),
    null,
    "the page's script must not run",
  )

  // The switch toggles the document.
  await details.getByRole("tab", { name: "Platform summary" }).click()
  await details.getByRole("heading", { name: SUMMARY_HEADING }).waitFor()
  assert.equal(await details.locator("iframe").count(), 0)
  await details.getByRole("tab", { name: "Publisher's page" }).click()
  await details.locator("iframe").waitFor()
  await capture(page, "agent-details-install", { widths: [1440, 1024] })
})

test("install page: a link in the publisher's page opens a new tab, never the frame", async (t) => {
  const items = await api("/catalog/items?kind=agent&runs_on=cloud")
  const item = items.data[0]
  if (!item) return t.skip("no cloud agent in the catalog")

  const page = await signedInPage(t)
  await page
    .context()
    .route("https://example.com/**", (route) =>
      route.fulfill({ contentType: "text/html", body: "<p>outside</p>" }),
    )
  await stubDetails(
    page,
    "**/api/v1/catalog/items/*/details**",
    detailsBody({
      extra:
        '<a href="https://example.com/docs">Docs</a> <a href="/settings">Relative</a>',
    }),
  )
  await open(page, `/catalog/agents/install/${item.id}`)
  const iframe = cardTitled(page, "Details").locator("iframe")
  await iframe.waitFor()
  const frame = await iframe.elementHandle().then((h) => h.contentFrame())
  await frame.getByRole("heading", { name: PAGE_HEADING }).waitFor()

  const [popup] = await Promise.all([
    page.context().waitForEvent("page"),
    frame.getByRole("link", { name: "Docs" }).click(),
  ])
  await popup.waitForLoadState()
  assert.equal(popup.url(), "https://example.com/docs")
  // The relative link has no href left, so clicking it goes nowhere.
  await frame.getByText("Relative").click()
  await page.waitForTimeout(300)
  assert.equal(frame.url(), "about:srcdoc", "the frame never navigates")
  await frame.getByRole("heading", { name: PAGE_HEADING }).waitFor()
})

test("install page: a generated summary shows no switch", async (t) => {
  const items = await api("/catalog/items?kind=agent&runs_on=cloud")
  const item = items.data[0]
  if (!item) return t.skip("no cloud agent in the catalog")

  const page = await signedInPage(t)
  await stubDetails(
    page,
    "**/api/v1/catalog/items/*/details**",
    detailsBody({ source: "generated" }),
  )
  await open(page, `/catalog/agents/install/${item.id}`)
  const details = cardTitled(page, "Details")
  await details.getByRole("heading", { name: SUMMARY_HEADING }).waitFor()
  assert.equal(await details.getByRole("tab").count(), 0)
  assert.equal(await details.locator("iframe").count(), 0)
})

test("desktop agent page: Details follows the pinned version", async (t) => {
  const items = await api("/catalog/items?kind=agent&runs_on=desktop")
  if (items.data.length === 0) return t.skip("no desktop agent in the catalog")
  let item = null
  for (const candidate of items.data) {
    const full = await api(`/catalog/items/${candidate.uuid}`)
    item ??= full
    if ((full.revisions ?? []).length >= 2) {
      item = full
      break
    }
  }

  const page = await signedInPage(t)
  const seen = await stubDetails(
    page,
    "**/api/v1/catalog/items/*/details**",
    detailsBody(),
  )
  await open(page, `/catalog/items/${item.uuid}`)
  await cardTitled(page, "Details").locator("iframe").waitFor()
  await capture(page, "agent-details-desktop")
  assert.ok(
    seen.some((u) => !new URL(u).searchParams.has("revision_number")),
    "the first read is the latest version",
  )
  if ((item.revisions ?? []).length < 2)
    return t.skip("no desktop agent with two shared versions")

  // The Versions Sheet lists newest first; the last row is an earlier version.
  await page.getByRole("button", { name: /Show every version/ }).click()
  await page
    .getByRole("dialog")
    .getByRole("button", { name: /^Read the notes of / })
    .last()
    .click()
  const earlier = new Set(
    item.revisions
      .map((r) => r.revision_number)
      .filter((n) => n !== item.latest?.revision_number)
      .map(String),
  )
  const pinnedRead = () =>
    seen.some((u) =>
      earlier.has(new URL(u).searchParams.get("revision_number")),
    )
  const deadline = Date.now() + 10000
  while (!pinnedRead()) {
    assert.ok(Date.now() < deadline, "Details must re-read the pinned version")
    await page.waitForTimeout(200)
  }
})

test("bundle tab: the owner's preview shows warnings only when there are some", async (t) => {
  const agents = await api("/agents/?limit=200")
  const own = (agents.data ?? []).find(
    (a) => !a.bundle_uuid || a.is_publisher_install,
  )
  if (!own) return t.skip("no agent of the superuser's own")

  for (const warnings of [["both_present", "both_present"], []]) {
    const page = await signedInPage(t)
    await stubDetails(
      page,
      `**/api/v1/agents/${own.id}/details`,
      detailsBody({ warnings }),
    )
    await open(page, `/agent/${own.id}#bundle`)
    const preview = cardTitled(page, "Details preview")
    await preview.locator("iframe").waitFor()
    assert.equal(
      await preview.locator("iframe").getAttribute("sandbox"),
      SANDBOX,
    )
    const alert = preview.getByRole("alert")
    if (warnings.length > 0) {
      await alert.waitFor()
      assert.match(await alert.textContent(), /Check your Details file/)
      // Deduplicated: one sentence per code.
      assert.equal(await alert.locator("li").count(), 1)
      assert.match(await alert.textContent(), /only one is shown, HTML first\./)
      await capture(page, "agent-details-bundle")
      await preview.getByRole("button", { name: "Expand" }).click()
      await page.getByRole("dialog").locator("iframe").waitFor()
      await capture(page, "agent-details-expand", { element: "[role=dialog]" })
    } else {
      assert.equal(await alert.count(), 0)
    }
    await page.context().close()
  }
})

// C6 (V2, V3): the publisher's page follows the app's theme, not the
// browser's. Each fixture opens with the app theme opposite to the browser's
// preference, then the theme is switched with the Details pane open.
// `ownBackground`: the page paints its own body background, so the frame's
// canvas is hidden under it and only A and C show it.
const THEME_FIXTURES = [
  { file: "A-media-query.html", darkCapable: true, ownBackground: false },
  { file: "B-light-dark.html", darkCapable: true, ownBackground: true },
  { file: "C-no-dark.html", darkCapable: false, ownBackground: false },
  { file: "D-mixed.html", darkCapable: true, ownBackground: true },
  { file: "E-edge-cases.html", darkCapable: true, ownBackground: false },
  { file: "F-not-dark-capable.html", darkCapable: false, ownBackground: false },
]
const themeFixture = (file) =>
  readFileSync(
    path.join(here, "..", "fixtures", "agentDetailsTheme", file),
    "utf8",
  )

/** The scheme the frame's document renders in, and the frame's canvas class. */
async function frameState(details) {
  const iframe = details.locator("iframe")
  await iframe.waitFor()
  const srcdoc = await iframe.getAttribute("srcdoc")
  const meta = srcdoc.match(/<meta name="color-scheme" content="(\w+)">/)?.[1]
  const canvas = (await iframe.getAttribute("class")).includes("bg-background")
    ? "dark"
    : "light"
  return { meta, canvas }
}

/**
 * The colour on screen in an empty corner of the frame, and the colour the
 * frame's canvas class asks for, both as [r, g, b]. Where the frame's
 * `color-scheme` disagrees with its page, Chromium paints its own opaque
 * canvas over the class's background, so the two differ.
 */
async function canvasColours(page, details) {
  const iframe = details.locator("iframe")
  const box = await iframe.boundingBox()
  const shot = await page.screenshot({
    clip: {
      x: box.x + box.width - 12,
      y: box.y + box.height - 12,
      width: 1,
      height: 1,
    },
  })
  return page.evaluate(
    async ({ png, wanted }) => {
      const pixel = (draw) => {
        const canvas = document.createElement("canvas")
        canvas.width = 1
        canvas.height = 1
        const ctx = canvas.getContext("2d")
        draw(ctx)
        return [...ctx.getImageData(0, 0, 1, 1).data.slice(0, 3)]
      }
      const image = new Image()
      image.src = `data:image/png;base64,${png}`
      await image.decode()
      return {
        seen: pixel((ctx) => ctx.drawImage(image, 0, 0)),
        wanted: pixel((ctx) => {
          ctx.fillStyle = wanted
          ctx.fillRect(0, 0, 1, 1)
        }),
      }
    },
    {
      png: shot.toString("base64"),
      wanted: await iframe.evaluate(
        (el) => getComputedStyle(el).backgroundColor,
      ),
    },
  )
}

function assertCanvasShows({ seen, wanted }) {
  const close = seen.every((value, i) => Math.abs(value - wanted[i]) <= 2)
  assert.ok(close, `frame shows rgb(${seen}), its canvas is rgb(${wanted})`)
}

async function switchTheme(page, mode) {
  await page.getByTestId("user-menu").click()
  await page.getByText("Appearance", { exact: true }).hover()
  await page.getByTestId(`${mode}-mode`).click()
  await page.keyboard.press("Escape")
}

for (const { file, darkCapable, ownBackground } of THEME_FIXTURES) {
  for (const [appTheme, browserScheme] of [
    ["dark", "light"],
    ["light", "dark"],
  ]) {
    test(`install page: ${file} with app ${appTheme}, browser ${browserScheme}, then switched`, async (t) => {
      const items = await api("/catalog/items?kind=agent&runs_on=cloud")
      const item = items.data[0]
      if (!item) return t.skip("no cloud agent in the catalog")

      const page = await signedInPage(t, {
        colorScheme: browserScheme,
        theme: appTheme,
      })
      await stubDetails(page, "**/api/v1/catalog/items/*/details**", {
        ...detailsBody(),
        content: themeFixture(file),
      })
      await open(page, `/catalog/agents/install/${item.id}`)
      const details = cardTitled(page, "Details")
      await details.waitFor()

      const expect = (theme) => (darkCapable ? theme : "light")
      assert.deepEqual(await frameState(details), {
        meta: expect(appTheme),
        canvas: expect(appTheme),
      })
      if (!ownBackground) assertCanvasShows(await canvasColours(page, details))
      const name = `agent-details-theme-${file.slice(0, 1)}-app-${appTheme}-browser-${browserScheme}`
      await capture(page, name, { element: '[data-slot="card"]:has(iframe)' })

      // V3: switching the theme with the pane open renders the page again.
      const other = appTheme === "dark" ? "light" : "dark"
      await switchTheme(page, other)
      await page.waitForFunction(
        (want) => document.documentElement.classList.contains(want),
        other,
      )
      assert.deepEqual(await frameState(details), {
        meta: expect(other),
        canvas: expect(other),
      })
      if (!ownBackground) assertCanvasShows(await canvasColours(page, details))
    })
  }
}
