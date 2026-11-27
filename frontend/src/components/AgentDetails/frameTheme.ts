/**
 * Contract C6: the publisher's page follows the app's theme, not the browser's.
 *
 * Inside a frame, `@media (prefers-color-scheme)` reports the OS / browser
 * preference, so a page styled for dark mode would ignore the app's Light /
 * Dark setting. Before the page goes into `srcDoc`, it is rewritten for the
 * app's resolved theme:
 *
 * 1. A page is dark-capable when it mentions `prefers-color-scheme`,
 *    `color-scheme` or `light-dark(` anywhere. A page that is not stays light
 *    in a dark app (its hard-coded dark text would vanish on a dark canvas).
 * 2. In `<style>` contents and `media="…"` attributes, each
 *    `(prefers-color-scheme: X)` becomes an always-true `(min-width: 0px)`
 *    when X is the effective scheme, else an always-false `(max-width: 0px)`.
 *    Valid features keep `not (…)` and `and` / `,` lists evaluating correctly.
 *    The bare boolean `(prefers-color-scheme)` is left alone.
 * 3. A `color-scheme` declaration naming both `light` and `dark` (in `<style>`
 *    or `style="…"`) becomes `color-scheme: <effective>`; one naming a single
 *    scheme is the author's choice and stays.
 * 4. Every `<meta name="color-scheme">` is replaced by one carrying the
 *    effective scheme, directly after the CSP meta (which stays first).
 *
 * Nothing else changes: body text that happens to mention these words is
 * untouched. The frame's own background follows `frameScheme` (step 5, in
 * `AgentDetailsView.tsx`).
 */

export type FrameScheme = "light" | "dark"

const DARK_CAPABLE = /prefers-color-scheme|color-scheme|light-dark\(/i

const SCHEME_QUERY = /\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)/gi

/**
 * A `color-scheme` property (not the tail of `prefers-color-scheme`): it must
 * start a declaration, after `{`, `;`, whitespace or the start of the text.
 */
const SCHEME_DECLARATION = /(^|[{;\s])color-scheme(\s*:\s*)([^;}!]*)/gi

/** The scheme the page is rendered in for the app's resolved `theme`. */
export function frameScheme(html: string, theme: FrameScheme): FrameScheme {
  return DARK_CAPABLE.test(html) ? theme : "light"
}

function rewriteQueries(text: string, effective: FrameScheme): string {
  return text.replace(SCHEME_QUERY, (_match, scheme: string) =>
    scheme.toLowerCase() === effective
      ? "(min-width: 0px)"
      : "(max-width: 0px)",
  )
}

function rewriteDeclarations(text: string, effective: FrameScheme): string {
  return text.replace(
    SCHEME_DECLARATION,
    (match, lead: string, colon: string, value: string) => {
      const words = value.toLowerCase().split(/\s+/)
      if (!words.includes("light") || !words.includes("dark")) return match
      const trailing = value.match(/\s*$/)?.[0] ?? ""
      return `${lead}color-scheme${colon}${effective}${trailing}`
    },
  )
}

/** The page rewritten so it renders in the app's resolved `theme`. */
export function applyFrameTheme(html: string, theme: FrameScheme): string {
  const effective = frameScheme(html, theme)
  const doc = new DOMParser().parseFromString(html, "text/html")

  for (const style of doc.querySelectorAll("style")) {
    const css = style.textContent ?? ""
    const next = rewriteDeclarations(rewriteQueries(css, effective), effective)
    if (next !== css) style.textContent = next
  }
  for (const el of doc.querySelectorAll("[media]")) {
    const media = el.getAttribute("media") ?? ""
    const next = rewriteQueries(media, effective)
    if (next !== media) el.setAttribute("media", next)
  }
  for (const el of doc.querySelectorAll("[style]")) {
    const inline = el.getAttribute("style") ?? ""
    const next = rewriteDeclarations(inline, effective)
    if (next !== inline) el.setAttribute("style", next)
  }

  for (const meta of doc.querySelectorAll("meta[name]")) {
    if (meta.getAttribute("name")?.trim().toLowerCase() === "color-scheme") {
      meta.remove()
    }
  }
  const schemeMeta = doc.createElement("meta")
  schemeMeta.setAttribute("name", "color-scheme")
  schemeMeta.setAttribute("content", effective)
  const csp = [...doc.head.querySelectorAll("meta[http-equiv]")].find(
    (meta) =>
      meta.getAttribute("http-equiv")?.trim().toLowerCase() ===
      "content-security-policy",
  )
  if (csp) csp.after(schemeMeta)
  else doc.head.prepend(schemeMeta)

  const doctype = doc.doctype ? `<!DOCTYPE ${doc.doctype.name}>` : ""
  return doctype + doc.documentElement.outerHTML
}
