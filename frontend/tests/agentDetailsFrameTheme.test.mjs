// Agent Details: the theme transform (contract C6, the page follows the app's
// Light/Dark setting, not the browser's).
//
// Runs the production `applyFrameTheme` in Chromium (it needs the browser's
// DOMParser) over every fixture in tests/fixtures/agentDetailsTheme × {light,
// dark}: the rewritten text, then the page rendered with the browser
// preferring the *opposite* scheme, so a result that only looks right because
// the browser agreed with the app fails.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import path from "node:path"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { chromium } from "@playwright/test"
import { createServer } from "vite"

const frontendRoot = fileURLToPath(new URL("..", import.meta.url))
const fixtureDir = path.join(frontendRoot, "tests/fixtures/agentDetailsTheme")
const fixture = (name) => readFileSync(path.join(fixtureDir, name), "utf8")

const TRUE = "(min-width: 0px)"
const FALSE = "(max-width: 0px)"
const OPPOSITE = { light: "dark", dark: "light" }

let server
let browser
let page

before(async () => {
  server = await createServer({
    configFile: false,
    root: frontendRoot,
    resolve: { alias: { "@": path.join(frontendRoot, "src") } },
    server: { host: "127.0.0.1", port: 0 },
    logLevel: "error",
  })
  await server.listen()
  const baseUrl = `http://127.0.0.1:${server.httpServer.address().port}`
  browser = await chromium.launch({ headless: true })
  page = await browser.newPage()
  await page.route(`${baseUrl}/`, (route) =>
    route.fulfill({ contentType: "text/html", body: "<html></html>" }),
  )
  await page.goto(`${baseUrl}/`)
})

after(async () => {
  await browser?.close()
  await server?.close()
})

/** The transform's output plus the parsed facts the C6 table names. */
function transform(html, theme) {
  return page.evaluate(
    async ({ input, theme }) => {
      const { applyFrameTheme, frameScheme } = await import(
        /* @vite-ignore */ "/src/components/AgentDetails/frameTheme.ts"
      )
      const output = applyFrameTheme(input, theme)
      const doc = new DOMParser().parseFromString(output, "text/html")
      const head = [...doc.head.children]
      return {
        output,
        scheme: frameScheme(input, theme),
        styles: [...doc.querySelectorAll("style")].map((s) => s.textContent),
        styleMedia: [...doc.querySelectorAll("style")].map((s) =>
          s.getAttribute("media"),
        ),
        inline: [...doc.querySelectorAll("[style]")].map((e) =>
          e.getAttribute("style"),
        ),
        first: head[0]?.getAttribute("http-equiv"),
        second: [
          head[1]?.getAttribute("name"),
          head[1]?.getAttribute("content"),
        ],
        schemeMetas: doc.querySelectorAll('meta[name="color-scheme"]').length,
        paragraph: doc.querySelector("p")?.textContent ?? null,
      }
    },
    { input: html, theme },
  )
}

/** Render `html` in a fresh page whose browser prefers `colorScheme`. */
async function render(html, colorScheme, probe) {
  const context = await browser.newContext({ colorScheme })
  try {
    const view = await context.newPage()
    await view.setContent(html)
    return await view.evaluate(probe)
  } finally {
    await context.close()
  }
}

const colours = () => {
  const css = (sel, prop) =>
    document.querySelector(sel)
      ? getComputedStyle(document.querySelector(sel))[prop]
      : null
  return {
    bodyColor: css("body", "color"),
    bodyBackground: css("body", "backgroundColor"),
    card: css(".card", "backgroundColor"),
    tag: document.querySelector(".tag")
      ? getComputedStyle(document.querySelector(".tag"), "::after").content
      : null,
  }
}

function assertMetaPlacement(result, scheme) {
  assert.equal(result.first, "Content-Security-Policy", "CSP meta stays first")
  assert.deepEqual(result.second, ["color-scheme", scheme])
  assert.equal(result.schemeMetas, 1, "exactly one color-scheme meta")
}

for (const theme of ["light", "dark"]) {
  test(`A media queries, theme=${theme}`, async () => {
    const html = fixture("A-media-query.html")
    const r = await transform(html, theme)
    assert.equal(r.scheme, theme)
    assertMetaPlacement(r, theme)
    const css = r.styles[0]
    const dark = theme === "dark" ? TRUE : FALSE
    const light = theme === "light" ? TRUE : FALSE
    assert.ok(css.includes(`@media ${dark} { body { color: #eee; }`), css)
    assert.ok(css.includes(`@media not ${dark} { .card`), css)
    assert.ok(css.includes(`@media ${light}, print { .tag`), css)
    assert.ok(!/prefers-color-scheme/i.test(css), css)

    const seen = await render(r.output, OPPOSITE[theme], colours)
    if (theme === "dark") {
      assert.equal(seen.bodyColor, "rgb(238, 238, 238)")
      assert.equal(seen.card, "rgb(29, 29, 29)")
      assert.equal(seen.tag, "none")
    } else {
      assert.equal(seen.bodyColor, "rgb(34, 34, 34)")
      assert.equal(seen.card, "rgb(243, 243, 243)")
      assert.equal(seen.tag, '" light-or-print"')
    }
  })

  test(`B light-dark(), theme=${theme}`, async () => {
    const r = await transform(fixture("B-light-dark.html"), theme)
    assert.equal(r.scheme, theme)
    assertMetaPlacement(r, theme)
    assert.ok(r.styles[0].includes(`:root { color-scheme: ${theme}; }`))
    assert.ok(r.styles[0].includes("light-dark(#ffffff, #111111)"))

    const seen = await render(r.output, OPPOSITE[theme], colours)
    if (theme === "dark") {
      assert.equal(seen.bodyBackground, "rgb(17, 17, 17)")
      assert.equal(seen.bodyColor, "rgb(238, 238, 238)")
    } else {
      assert.equal(seen.bodyBackground, "rgb(255, 255, 255)")
      assert.equal(seen.bodyColor, "rgb(34, 34, 34)")
    }
  })

  test(`C no dark support stays light, theme=${theme}`, async () => {
    const html = fixture("C-no-dark.html")
    const r = await transform(html, theme)
    assert.equal(r.scheme, "light", "effective light whatever the app theme")
    assertMetaPlacement(r, "light")
    const original = await transform(html, "light")
    assert.equal(r.output, original.output, "identical for both themes")
    assert.ok(r.styles[0].includes("body { font-family: serif; color: #333; }"))

    const seen = await render(r.output, OPPOSITE[theme], colours)
    assert.equal(seen.bodyColor, "rgb(51, 51, 51)")
  })

  test(`D mixed, theme=${theme}`, async () => {
    const r = await transform(fixture("D-mixed.html"), theme)
    assert.equal(r.scheme, theme)
    assertMetaPlacement(r, theme)
    assert.equal(r.styleMedia[1], theme === "dark" ? TRUE : FALSE)
    assert.ok(
      r.styles[0].includes(":root { color-scheme: only light; }"),
      "a single-scheme declaration is the author's choice",
    )
    assert.deepEqual(r.inline, [`color-scheme: ${theme}; padding: 8px`])
    assert.equal(
      r.paragraph,
      "Literal text (prefers-color-scheme: dark) and color-scheme: light dark stay as written.",
    )

    const seen = await render(r.output, OPPOSITE[theme], colours)
    if (theme === "dark") {
      assert.equal(seen.bodyBackground, "rgb(16, 20, 24)")
      assert.equal(seen.bodyColor, "rgb(230, 230, 230)")
    } else {
      assert.equal(seen.bodyColor, "rgb(34, 34, 34)")
    }
  })
}

test("the bare (prefers-color-scheme) and a one-scheme color-scheme stay", async () => {
  const html =
    '<!doctype html><html><head></head><body style="color-scheme: dark">' +
    "<style>@media (prefers-color-scheme) { p { color: red } } " +
    "a { color-scheme: dark light !important }</style><p>x</p></body></html>"
  const r = await transform(html, "light")
  assert.ok(r.styles[0].includes("@media (prefers-color-scheme) {"))
  assert.ok(r.styles[0].includes("color-scheme: light !important"))
  assert.deepEqual(r.inline, ["color-scheme: dark"])
  // No CSP meta: the color-scheme meta becomes the head's first child.
  assert.ok(
    r.output.includes('<head><meta name="color-scheme" content="light">'),
  )
})
