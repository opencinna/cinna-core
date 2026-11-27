/**
 * Contract C5: the Details frame never navigates after its initial load.
 * The sandbox already blocks scripts, forms and top navigation, but a plain
 * `<a href>` with no target still navigates the frame itself, so an outside
 * site would load inside the pane. Before the page goes into `srcDoc`, every
 * link is rewritten here:
 *
 * - an `https:` link opens in a new tab (`target="_blank"`, which the sandbox's
 *   `allow-popups` permits), with no opener and no referrer;
 * - a `#fragment` link stays an in-page jump, untouched;
 * - any other link (http:, javascript:, data:, mailto:, relative, `//host`)
 *   loses its href, so it navigates nowhere.
 *
 * `<base>` tags are dropped (they would re-target relative links) and form
 * `action`s removed; the CSP's `base-uri`/`form-action 'none'` covers both
 * too, this only keeps the document honest.
 *
 * The frame parses the *serialised* output, and HTML serialisation does not
 * always round-trip: crafted markup (mis-nested `<form>` / `<math>`) can hide
 * an `<a>` as text on one parse and turn it into a live link on the next. So
 * the rewrite is repeated on its own output until a pass changes nothing,
 * which means the parse the frame will make has no link left to rewrite. A
 * page that does not settle within `MAX_PASSES` is replaced by an empty one
 * that cannot navigate, never passed through.
 */

/** The protocol of an absolute URL, or null for anything relative. */
function absoluteProtocol(href: string): string | null {
  try {
    // A bogus base makes every relative or protocol-relative href resolve
    // onto it, so only an explicitly absolute href keeps its own protocol.
    const url = new URL(href, "invalid-base:/")
    return url.protocol === "invalid-base:" ? null : url.protocol
  } catch {
    return null
  }
}

/** Whether `href` may stay on a link: an in-page jump or an https URL. */
function keepsHref(href: string): boolean {
  // URL parsing strips the surrounding whitespace and controls that browsers
  // ignore, and lower-cases the scheme, so ` JavaScript:` is not https.
  return href.trim().startsWith("#") || absoluteProtocol(href) === "https:"
}

/** An SVG `<a>` may carry its target in `xlink:href` as well as `href`. */
const HREF_ATTRIBUTES = ["href", "xlink:href"]

function rewriteLink(link: Element): void {
  const hrefs = HREF_ATTRIBUTES.map((name) => link.getAttribute(name)).filter(
    (href): href is string => href !== null,
  )
  if (hrefs.length === 0) return
  if (!hrefs.every(keepsHref)) {
    for (const name of HREF_ATTRIBUTES) link.removeAttribute(name)
    link.removeAttribute("target")
    return
  }
  if (hrefs.every((href) => href.trim().startsWith("#"))) return
  link.setAttribute("target", "_blank")
  link.setAttribute("rel", "noopener noreferrer")
}

/** Passes before a page that keeps changing is given up on (2 is typical). */
const MAX_PASSES = 4

/** What the frame shows for a page whose links never settle. */
export const UNSETTLED_FRAME_PAGE =
  "<!DOCTYPE html><html><head></head><body></body></html>"

/** One parse, rewrite and serialise of `html`. */
function rewriteOnce(html: string): string {
  const doc = new DOMParser().parseFromString(html, "text/html")
  for (const link of doc.querySelectorAll("a, area")) rewriteLink(link)
  for (const base of doc.querySelectorAll("base")) base.remove()
  for (const form of doc.querySelectorAll("form")) {
    form.removeAttribute("action")
    form.removeAttribute("target")
  }
  for (const submitter of doc.querySelectorAll("[formaction], [formtarget]")) {
    submitter.removeAttribute("formaction")
    submitter.removeAttribute("formtarget")
  }
  const doctype = doc.doctype ? `<!DOCTYPE ${doc.doctype.name}>` : ""
  return doctype + doc.documentElement.outerHTML
}

/**
 * The page with every link made unable to navigate the frame itself, on the
 * parse the frame will make of it. `maxPasses` exists for the tests.
 */
export function neutraliseFrameLinks(
  html: string,
  maxPasses = MAX_PASSES,
): string {
  let current = html
  for (let pass = 0; pass < maxPasses; pass++) {
    const next = rewriteOnce(current)
    if (next === current) return next
    current = next
  }
  return UNSETTLED_FRAME_PAGE
}
