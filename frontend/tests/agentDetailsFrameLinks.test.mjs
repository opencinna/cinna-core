// Agent Details: the frame-link rewrite (contract C5, no in-frame navigation).
//
// Runs the production `neutraliseFrameLinks` in Chromium (it needs the
// browser's DOMParser), loaded from a Vite dev server started here.
import assert from "node:assert/strict"
import path from "node:path"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { chromium } from "@playwright/test"
import { createServer } from "vite"

const frontendRoot = fileURLToPath(new URL("..", import.meta.url))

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

/** Rewrites `html` in the browser; returns every link's attributes and the output. */
function rewrite(html) {
  return page.evaluate(async (input) => {
    const { neutraliseFrameLinks } = await import(
      /* @vite-ignore */ "/src/components/AgentDetails/frameLinks.ts"
    )
    const output = neutraliseFrameLinks(input)
    const doc = new DOMParser().parseFromString(output, "text/html")
    const attrs = (el) =>
      Object.fromEntries([...el.attributes].map((a) => [a.name, a.value]))
    return {
      output,
      links: [...doc.querySelectorAll("a, area")].map(attrs),
      bases: doc.querySelectorAll("base").length,
      forms: [...doc.querySelectorAll("form, button")].map(attrs),
    }
  }, html)
}

test("an https link opens a new tab, overriding its own target and rel", async () => {
  const { links } = await rewrite(
    '<a href="https://example.com/a">a</a>' +
      '<a href="HTTPS://example.com/b" target="_self" rel="opener">b</a>' +
      '<map><area href=" https://example.com/c"></map>',
  )
  for (const link of links) {
    assert.equal(link.target, "_blank")
    assert.equal(link.rel, "noopener noreferrer")
  }
  assert.equal(links[0].href, "https://example.com/a")
  assert.equal(links.length, 3)
})

test("a fragment link stays an in-page jump, untouched", async () => {
  const { links } = await rewrite('<a href="#install" class="x">jump</a>')
  assert.deepEqual(links, [{ href: "#install", class: "x" }])
})

test("every other href is removed", async () => {
  const hrefs = [
    "http://example.com",
    "javascript:alert(1)",
    " JavaScript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html,<p>x</p>",
    "mailto:a@example.com",
    "/settings",
    "page.html",
    "//example.com/x",
    "",
  ]
  const { links } = await rewrite(
    hrefs.map((h) => `<a href="${h}" target="_top">x</a>`).join("") +
      '<svg><a xlink:href="javascript:alert(1)"><text>s</text></a></svg>',
  )
  assert.equal(links.length, hrefs.length + 1)
  for (const link of links) assert.deepEqual(link, {}, JSON.stringify(link))
})

test("an https href with a bad xlink:href on the same SVG link is removed", async () => {
  const { links } = await rewrite(
    '<svg><a href="https://example.com" xlink:href="/x"><text>s</text></a></svg>',
  )
  assert.deepEqual(links, [{}])
})

test("base tags are dropped and form actions removed; the doctype survives", async () => {
  const { output, bases, forms } = await rewrite(
    '<!doctype html><html><head><base href="https://evil.example/"></head><body>' +
      '<form action="https://evil.example" target="_top"><button formaction="/x">go</button></form>' +
      "<h1>Hi</h1></body></html>",
  )
  assert.equal(bases, 0)
  assert.deepEqual(forms, [{}, {}])
  assert.ok(output.startsWith("<!DOCTYPE html><html>"), output.slice(0, 40))
  assert.ok(output.includes("<h1>Hi</h1>"))
})

// Mis-nested <form>/<math> markup hides the <a> as text on the first parse;
// the serialised output reparses into a live link. The output the frame will
// parse must have none.
const MUTATING =
  '<form><math><mtext></form><form><mglyph><style></math><a href="http://evil.example/">x</a>'

/** Every href on the parse of `html`, the way the frame will parse it. */
function liveHrefs(html) {
  return page.evaluate(
    (input) =>
      [
        ...new DOMParser()
          .parseFromString(input, "text/html")
          .querySelectorAll("a[href], area[href]"),
      ].map((a) => a.getAttribute("href")),
    html,
  )
}

test("a link that only appears on the reparse is neutralised too", async () => {
  const { output } = await rewrite(MUTATING)
  assert.deepEqual(await liveHrefs(output), [])
  assert.ok(output.includes(">x</a>"), output)
  // The output is a fixed point: rewriting it again changes nothing.
  assert.equal((await rewrite(output)).output, output)
})

test("a page that does not settle within the pass cap becomes an empty page", async () => {
  const { output, empty } = await page.evaluate(async (input) => {
    const { neutraliseFrameLinks, UNSETTLED_FRAME_PAGE } = await import(
      /* @vite-ignore */ "/src/components/AgentDetails/frameLinks.ts"
    )
    return {
      output: neutraliseFrameLinks(input, 1),
      empty: UNSETTLED_FRAME_PAGE,
    }
  }, MUTATING)
  assert.equal(output, empty)
  assert.deepEqual(await liveHrefs(output), [])
})
