import type {
  AgentPluginNeedsPublic,
  GitHubStatusPublic,
  MessagePublic,
  PluginNeedsGitHub,
  PluginNeedsItem,
  PluginNeedsMcpServer,
  PluginNeedsRepository,
  PluginRepositoryConfirmation,
  PluginRepositoryNeed,
} from "@/client"
import type { RowStatus } from "@/components/Common/ListRow"

/**
 * The words and rules for what a plugin needs before it works, in one place
 * so that a need reads the same on the admin's Cinna manifest card, in the
 * Add addon dialog, on the Addons tab and in the chat's Finish setup.
 */

/** Below `["agent", agentId]`, so whatever refreshes the agent refreshes it. */
export function pluginNeedsQueryKey(agentId: string) {
  return ["agent", agentId, "plugin-needs"] as const
}

/** While this Cinna has no GitHub app, a cloud agent reaches no repository. */
export const WORKS_IN_DESKTOP_FOR_NOW = "Works in Cinna Desktop for now."

/**
 * The credentials block's "all set" line for a plugin that also needs
 * repositories. The usual "Ready to use on this agent." would contradict the
 * line above.
 */
export const CREDENTIALS_READY = "Credentials are ready on this agent."

/** What the agent does with the repository; the server's default is `read`. */
export function repositoryAccessLabel(
  access: PluginRepositoryNeed["access"],
): string {
  return access === "write" ? "Read and write" : "Read only"
}

/** For a need without a fixed URL; `owner` hints where the repository lives. */
export function chosenRepositoryLabel(
  owner: string | null | undefined,
): string {
  return owner ? `Chosen by the user from ${owner}` : "Chosen by the user"
}

/** A URL as a row shows it: without the "https://" every one starts with. */
export function shortUrl(url: string): string {
  return url.replace(/^https:\/\//i, "")
}

// ── Add addon ──────────────────────────────────────────────────────────────

/** `RepositoryNeedRow`'s meta line where "the user" is the reader. */
export function installRepositorySummary(
  need: PluginRepositoryNeed,
): string | undefined {
  if (need.url) return undefined
  const choose = need.owner
    ? `You choose it from ${need.owner}`
    : "You choose it"
  return `${repositoryAccessLabel(need.access)} · ${choose}`
}

const isGitHubUrl = (url: string | null | undefined): url is string =>
  !!url && /^https:\/\/github\.com\//i.test(url)

export interface RepositoriesCaption {
  text: string | null
  /**
   * The repositories the caption says installing lets the agent use, as they
   * are on screen; what the install request confirms, and nothing else.
   */
  confirmed: PluginRepositoryConfirmation[]
}

/** `status` is undefined while it is unknown: then nothing is said or agreed. */
export function installRepositoriesCaption(
  repositories: PluginRepositoryNeed[],
  status: GitHubStatusPublic | undefined,
  isOwner: boolean,
): RepositoriesCaption {
  const none = { text: null, confirmed: [] }
  if (!status || repositories.length === 0) return none
  if (!status.enabled) {
    return { text: WORKS_IN_DESKTOP_FOR_NOW, confirmed: [] }
  }
  // Only the owner's sign-in is ever used, and only they can agree to that.
  if (!isOwner) return none
  // Only a GitHub URL is something Cinna can connect.
  const confirmed = repositories.flatMap((need) =>
    isGitHubUrl(need.url)
      ? [{ role: need.role, url: need.url, access: need.access ?? "read" }]
      : [],
  )
  const others = repositories.some((need) => !need.url)
  if (confirmed.length === 0) {
    return {
      text: others ? "You choose these after installing." : null,
      confirmed: [],
    }
  }
  return {
    text: `Installing lets this agent use these repositories with your GitHub.${
      others ? " The others you choose after installing." : ""
    }`,
    confirmed,
  }
}

// ── One repository of an installed plugin ──────────────────────────────────

const OWNER_ONLY = "Only the agent's owner can see this."
const NOT_CHECKED = "Couldn't be checked"

/** "acme/specs" for a GitHub URL, the short URL for any other. */
function repositoryName(url: string): string {
  return shortUrl(url).replace(/^github\.com\//i, "")
}

export interface RepositoryRowCopy {
  status: RowStatus
  summary: string
  /** The row's `RowInfo`. */
  facts: Array<string | null>
}

export function repositoryRowCopy(
  need: PluginNeedsRepository,
  isOwner: boolean,
): RepositoryRowCopy {
  const access = repositoryAccessLabel(need.access)
  const description = need.description || null

  if (!isOwner) {
    return {
      status: { tone: "off", label: OWNER_ONLY },
      summary: OWNER_ONLY,
      facts: [description, access],
    }
  }

  const withName = (text: string) =>
    need.url ? `${text} · ${repositoryName(need.url)}` : text
  const withUrl = need.url ? `${access} · ${shortUrl(need.url)}` : access
  const waiting = (label: string): RepositoryRowCopy => ({
    status: { tone: "warning", label },
    summary: withName(label),
    facts: [description, access],
  })
  const off = (label: string, summary: string): RepositoryRowCopy => ({
    status: { tone: "off", label },
    summary,
    facts: [description, access],
  })

  switch (need.status) {
    case "needs_choice":
      return need.fixed
        ? {
            status: {
              tone: "warning",
              label: "Confirm that this agent may use it",
            },
            summary: withUrl,
            facts: [description],
          }
        : {
            status: { tone: "warning", label: "Not chosen yet" },
            summary: `${access} · Not chosen yet${
              need.owner ? `, from ${need.owner}` : ""
            }`,
            facts: [description],
          }
    case "needs_sign_in":
      return waiting("Needs the GitHub sign-in")
    case "needs_reconnect":
      return waiting("The GitHub sign-in expired")
    case "needs_access":
      return waiting("Needs access on GitHub")
    case "ready":
      return {
        status: { tone: "on", label: "Ready" },
        summary: withUrl,
        facts: [description],
      }
    case "unsupported_host": {
      const label = "Not on GitHub, so Cinna can't connect it"
      return off(label, label)
    }
    default:
      return off(NOT_CHECKED, withName(NOT_CHECKED))
  }
}

export const NEEDS_ACCESS_HINT =
  "Cinna's GitHub app can't reach it yet. If it belongs to an organization, an admin may have to approve."

// ── One MCP server of an installed plugin ─────────────────────────────────

export interface McpRowCopy {
  status: RowStatus
  summary?: string
}

export function mcpRowCopy(
  need: PluginNeedsMcpServer,
  isOwner: boolean,
): McpRowCopy {
  if (!isOwner) {
    return { status: { tone: "off", label: OWNER_ONLY }, summary: OWNER_ONLY }
  }
  const connectsTo = need.sign_in_host
    ? `Connects to ${need.sign_in_host}`
    : MCP_NEEDS_SIGN_IN
  switch (need.status) {
    case "needs_sign_in":
      return {
        status: { tone: "warning", label: MCP_NEEDS_SIGN_IN },
        summary: connectsTo,
      }
    case "error": {
      const label = need.message || MCP_SIGN_IN_UNAVAILABLE
      return {
        status: { tone: "error", label },
        summary: label,
      }
    }
    case "ready":
      return {
        status: { tone: "on", label: "Ready" },
        summary: need.message || undefined,
      }
    default:
      return {
        status: { tone: "off", label: NOT_CHECKED },
        summary: NOT_CHECKED,
      }
  }
}

/** A line of a started sign-in; the host is set apart from the words. */
export interface McpStartedLine {
  before: string
  host: string
}

export interface McpStartedCopy {
  lines: McpStartedLine[]
  /** Set when the sign-in site and the server are different sites. */
  warning?: string
}

/** What a started sign-in tells the user before the second click. */
export function mcpStartedCopy(started: {
  sign_in_host: string
  server_host: string
  cross_site: boolean
}): McpStartedCopy {
  const { sign_in_host: signIn, server_host: server } = started
  const same = signIn === server
  return {
    lines: same
      ? [{ before: "Sign in and give access to ", host: server }]
      : [
          { before: "Sign in at ", host: signIn },
          { before: "Access goes to ", host: server },
        ],
    warning:
      started.cross_site !== false
        ? `These are different sites. ${server} will be able to use your account at ${signIn}. Continue only if you trust it.`
        : undefined,
  }
}

export const mcpOpenSignInLabel = (server: string) =>
  `Open sign-in to ${server}`

const MCP_NEEDS_SIGN_IN = "Needs a sign-in"
/** The server's own sentence for it. */
export const MCP_SIGN_IN_UNAVAILABLE =
  "Cinna could not start the sign-in for this server."
export const MCP_SIGN_IN_UNFINISHED = "The sign-in didn't finish. Try again."
/** The callback page never repeats what the other site sent. */
export const MCP_SIGN_IN_DIDNT_FINISH = "The sign-in didn't finish."
export const MCP_SIGN_OUT_FAILED = "Couldn't sign out"
export const ALLOW_POPUPS = "Allow popups for this site, then try again."

/** The sign-out's confirm. */
export const mcpSignOutTitle = (server: string) => `Sign out of ${server}?`
export const MCP_SIGN_OUT_BODY =
  "Every agent of yours that uses this server loses access."

// ── Finish setup ───────────────────────────────────────────────────────────

/** What **Continue** says to the agent; Cinna Desktop sends the same. */
export const CONTINUE_MESSAGE = "Setup is finished, go on"

const isSignIn = ({ status }: PluginNeedsRepository) =>
  status === "needs_sign_in" || status === "needs_reconnect"

/** A row only the user can move on; any other status asks nothing of them. */
const isUserStep = (need: PluginNeedsRepository) =>
  need.status === "needs_choice" ||
  need.status === "needs_access" ||
  isSignIn(need)

export function unfinishedPlugins(
  needs: AgentPluginNeedsPublic | undefined,
): PluginNeedsItem[] {
  return (needs?.plugins ?? []).filter((plugin) => !plugin.ready)
}

/** A server whose MCP sign-in could not start; it does not hold the strip. */
export function signInFailed(plugin: PluginNeedsItem): boolean {
  return !!plugin.mcp?.some(({ status }) => status === "error")
}

/** One GitHub sign-in serves every repository, so it is one step. */
function countSteps(plugins: PluginNeedsItem[]): number {
  let steps = 0
  let signIn = false
  for (const plugin of plugins) {
    steps += plugin.credentials?.length ?? 0
    steps += (plugin.mcp ?? []).filter(
      ({ status }) => status === "needs_sign_in",
    ).length
    for (const need of plugin.repositories ?? []) {
      if (isSignIn(need)) signIn = true
      else if (isUserStep(need)) steps += 1
    }
  }
  return steps + (signIn ? 1 : 0)
}

/** Nothing is left but somebody's approval on GitHub. */
export function onlyAccessLeft(plugins: PluginNeedsItem[]): boolean {
  return (
    plugins.length > 0 &&
    plugins.every(
      ({ credentials, repositories, mcp }) =>
        !credentials?.length &&
        !mcp?.some(({ status }) => status === "needs_sign_in") &&
        !repositories?.some(
          (need) => isUserStep(need) && need.status !== "needs_access",
        ),
    )
  )
}

/** What is waiting for access, as one comparable string. */
export function accessFingerprint(plugins: PluginNeedsItem[]): string {
  return plugins
    .flatMap((plugin) =>
      (plugin.repositories ?? [])
        .filter(({ status }) => status === "needs_access")
        .map(({ role, url }) => `${plugin.link_id}/${role}/${url || ""}`),
    )
    .sort()
    .join("\n")
}

export function setupSentence(plugins: PluginNeedsItem[]): string {
  const [first] = plugins
  const one = plugins.length === 1
  if (onlyAccessLeft(plugins)) {
    return one
      ? `${first.title} needs access on GitHub`
      : `${plugins.length} plugins need access on GitHub`
  }
  const steps = countSteps(plugins)
  if (!one) {
    return `${steps} ${steps === 1 ? "step" : "steps"} left to set up ${plugins.length} plugins`
  }
  return steps === 1
    ? `${first.title} needs one more step before it works`
    : `${first.title} needs ${steps} more steps before it works`
}

/** The dialog shows the GitHub sign-in above its rows. */
export function showsGitHubSignIn(
  github: PluginNeedsGitHub,
  plugins: PluginNeedsItem[],
): boolean {
  return (
    github.state !== "connected" &&
    plugins.some((plugin) =>
      plugin.repositories?.some(
        (need) =>
          isSignIn(need) || (need.status === "needs_choice" && !need.fixed),
      ),
    )
  )
}

/**
 * The agent's turn ended by asking the user to finish the setup: every
 * sentence the agent is given for that points at the message box.
 */
export function asksForSetup(
  lastMessage: MessagePublic | undefined,
): lastMessage is MessagePublic {
  return (
    lastMessage?.role === "agent" &&
    /(by|under) the message box/i.test(lastMessage.content)
  )
}

/** Which of the user's sign-ins the agent is kept from (the closed notice). */
export function closedSignIns(plugins: PluginNeedsItem[]): string {
  const github = plugins.some((plugin) => plugin.repositories?.length)
  const managed = plugins.some((plugin) =>
    plugin.mcp?.some(({ sign_in_host }) => !!sign_in_host),
  )
  if (github && managed) return "GitHub or plugin sign-ins"
  return managed ? "plugin sign-ins" : "GitHub"
}

// ── Addons tab ─────────────────────────────────────────────────────────────

/** What one addon row knows about its plugin's needs. */
export interface AddonNeeds {
  agent: AgentPluginNeedsPublic
  plugin: PluginNeedsItem
  /** Only the owner sees the details, and only they can set it up. */
  isOwner: boolean
}

export const SETUP_UNFINISHED = "Setup isn't finished"
