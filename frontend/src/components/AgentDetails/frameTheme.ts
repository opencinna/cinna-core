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
 * Nothing else changes: body text and CSS comments or strings that happen
 * to mention these words are untouched. The frame's own background follows
 * the scheme `frameDocument` returns (step 5, in `AgentDetailsView.tsx`).
 */

import { neutraliseFrameLinks } from "./frameLinks"

export type FrameScheme = "light" | "dark"

const DARK_CAPABLE = /prefers-color-scheme|color-scheme|light-dark\(/i

const SCHEME_QUERY = /\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)/gi

/**
 * A `color-scheme` property (not the tail of `prefers-color-scheme` or of a
 * `--color-scheme` custom property): it starts after `{`, `;`, whitespace or
 * the start of the text, its value is keywords only, and it ends the
 * declaration (`!`, `;`, `}` or the end). So the words inside a comment
 * (the closing `*` follows) or a string (a quote follows) are not one.
 */
const SCHEME_DECLARATION =
  /(^|[{;\s])color-scheme(\s*:\s*)([a-z-]+(?:\s+[a-z-]+)*)(?=\s*(?:!|;|}|$))/gi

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
      return `${lead}color-scheme${colon}${effective}`
    },
  )
}

/** The page rewritten so it renders in the app's resolved `theme`. */
export function applyFrameTheme(html: string, theme: FrameScheme): string {
  const effective = frameScheme(html, theme)
  const doc = new DOMParser().parseFromString(html, "text/html")

  // Only the style's own Text children: an SVG `<style>` may hold elements
  // too, which `textContent =` would flatten into text.
  for (const style of doc.querySelectorAll("style")) {
    for (const node of style.childNodes) {
      if (node.nodeType !== Node.TEXT_NODE) continue
      const text = node as Text
      const next = rewriteDeclarations(
        rewriteQueries(text.data, effective),
        effective,
      )
      if (next !== text.data) text.data = next
    }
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

/** The frame's document and the scheme its canvas must match. */
export interface FrameDocument {
  doc: string
  scheme: FrameScheme
}

/**
 * The publisher's page made ready for `srcDoc` (C5 + C6): links neutralised,
 * the scheme decided on that same text (so a removed href that mentioned
 * `color-scheme` cannot make the canvas disagree with the page), the theme
 * applied, and the links neutralised once more, since the theme pass
 * serialises again and the frame parses that last output.
 */
export function frameDocument(
  content: string,
  theme: FrameScheme,
): FrameDocument {
  const linked = neutraliseFrameLinks(content)
  return {
    doc: neutraliseFrameLinks(applyFrameTheme(linked, theme)),
    scheme: frameScheme(linked, theme),
  }
}
