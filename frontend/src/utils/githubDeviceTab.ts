/**
 * The tab the click on "Sign in to GitHub" opens, before there is a page to
 * put in it: a window opened after a request is blocked.
 */

/** Call inside the click. `null` when the browser blocked the tab. */
export function openBlankTab(): Window | null {
  const tab = window.open("", "_blank")
  if (!tab) return null
  // Not "noopener" above: that returns no handle to navigate.
  tab.opener = null
  tab.document.documentElement.style.colorScheme = "light dark"
  tab.document.body.style.font = "14px system-ui, sans-serif"
  tab.document.title = "GitHub"
  tab.document.body.textContent = "Opening GitHub…"
  return tab
}

function isGitHubPage(url: string): boolean {
  try {
    const { protocol, host, username, password } = new URL(url)
    return (
      protocol === "https:" && host === "github.com" && !username && !password
    )
  } catch {
    return false
  }
}

/** Loads GitHub's page into the tab; anything else closes it instead. */
export function showGitHubPage(tab: Window | null, url: string): void {
  if (!tab || tab.closed) return
  if (!isGitHubPage(url)) {
    tab.close()
    return
  }
  // A link in the tab itself, so GitHub is not sent Cinna's origin:
  // `tab.location.replace` sends it, whatever the tab's referrer policy says.
  // From the blank page this leaves no history entry either.
  try {
    const link = tab.document.createElement("a")
    link.href = url
    link.rel = "noreferrer"
    tab.document.body.append(link)
    link.click()
  } catch {
    // The user has taken the tab to another site: leave it there.
  }
}

/**
 * Copies a code that is not here yet. The write starts inside the click, while
 * this page still has focus: once the new tab has it, a write is refused.
 * A refused or impossible copy says nothing; the code stays on the page.
 */
export function copyWhenReady(code: Promise<string>): void {
  const writeLate = () =>
    code.then((text) => navigator.clipboard.writeText(text))
  try {
    const blob = code.then((text) => new Blob([text], { type: "text/plain" }))
    // A start that fails rejects this even if the write never reads it.
    blob.catch(() => {})
    navigator.clipboard
      .write([new ClipboardItem({ "text/plain": blob })])
      .catch(writeLate)
      .catch(() => {})
  } catch {
    // No `ClipboardItem`, or no clipboard outside a secure context.
    writeLate().catch(() => {})
  }
}
