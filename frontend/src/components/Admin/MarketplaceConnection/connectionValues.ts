import type {
  LLMPluginMarketplacePublic,
  MarketplaceCheckProblem,
  MarketplaceCheckRequest,
  MarketplaceCheckResult,
} from "@/client"
import {
  MARKETPLACE_FORMAT_VALUES,
  type MarketplaceFormat,
} from "@/utils/marketplace"

/**
 * The four values a connection check reads. A check result belongs to one
 * set of these: any edit makes it stale, and the result block hides.
 */
export interface MarketplaceCheckValues {
  url: string
  /** Empty = the repository's default branch. */
  git_branch: string
  ssh_key_id: string | null
  type: MarketplaceFormat
}

export function normalizeCheckValues(
  values: MarketplaceCheckValues,
): MarketplaceCheckValues {
  return {
    url: values.url.trim(),
    git_branch: values.git_branch.trim(),
    ssh_key_id: values.ssh_key_id || null,
    type: values.type,
  }
}

export function sameCheckValues(
  a: MarketplaceCheckValues,
  b: MarketplaceCheckValues,
): boolean {
  const x = normalizeCheckValues(a)
  const y = normalizeCheckValues(b)
  return (
    x.url === y.url &&
    x.git_branch === y.git_branch &&
    x.ssh_key_id === y.ssh_key_id &&
    x.type === y.type
  )
}

/**
 * The request body. With `marketplaceId` the draft still wins over the saved
 * row: every field is sent, and `ssh_key_id: null` is an edit ("no key"), not
 * "keep the saved key". An empty branch means the remote default: sent
 * as "" for a saved row (null there would mean the saved branch) and as null
 * for a draft.
 */
export function checkRequestBody(
  values: MarketplaceCheckValues,
  marketplaceId?: string,
): MarketplaceCheckRequest {
  const v = normalizeCheckValues(values)
  return {
    ...(marketplaceId ? { id: marketplaceId } : {}),
    url: v.url,
    git_branch: v.git_branch || (marketplaceId ? "" : null),
    ssh_key_id: v.ssh_key_id,
    type: v.type,
  }
}

export function checkValuesFromMarketplace(
  marketplace: LLMPluginMarketplacePublic,
): MarketplaceCheckValues {
  return {
    url: marketplace.url,
    git_branch: marketplace.git_branch || "",
    ssh_key_id: marketplace.ssh_key_id || null,
    type: isMarketplaceFormat(marketplace.type) ? marketplace.type : "claude",
  }
}

function isMarketplaceFormat(value: string): value is MarketplaceFormat {
  return (MARKETPLACE_FORMAT_VALUES as readonly string[]).includes(value)
}

/** A shown problem is about a field inside the Advanced disclosure. */
export function problemsNeedAdvanced(
  problems: MarketplaceCheckProblem[],
): boolean {
  return problems.some(
    (p) =>
      p.fix?.field === "git_branch" ||
      p.code === "branch_not_found" ||
      p.code === "auth_failed" ||
      p.code === "ssh_key_not_found",
  )
}

interface RepoLocation {
  host: string
  /** `owner/repo` (GitLab: `group/subgroup/repo`), without `.git`. */
  path: string
}

/** Host and repository path of an HTTPS, `ssh://` or scp-style git URL. */
export function parseRepoLocation(url: string): RepoLocation | null {
  const trimmed = url.trim()
  if (!trimmed) return null
  let host: string
  let path: string
  const scp = /^[^@/\s]+@([^:/\s]+):(.+)$/.exec(trimmed)
  if (scp) {
    host = scp[1]
    path = scp[2]
  } else {
    try {
      const parsed = new URL(trimmed)
      host = parsed.hostname
      path = parsed.pathname
    } catch {
      return null
    }
  }
  path = path
    .replace(/^\/+|\/+$/g, "")
    .replace(/\.git$/, "")
    .replace(/\/+$/, "")
  if (!host || !path) return null
  return { host: host.toLowerCase(), path }
}

/** The last path segment without `.git`; "" for an empty or unparsable URL. */
export function repoNameFromUrl(url: string): string {
  const location = parseRepoLocation(url)
  if (!location) return ""
  const segments = location.path.split("/")
  return segments[segments.length - 1] || ""
}

/** The key name "New key…" prefills: `marketplace: <repo>`, or empty. */
export function defaultDeployKeyName(url: string): string {
  const repo = repoNameFromUrl(url)
  return repo ? `marketplace: ${repo}` : ""
}

/** The host's "add a deploy key" page, for the three hosts that have one. */
export function deployKeyPageUrl(url: string): string | null {
  const location = parseRepoLocation(url)
  if (!location) return null
  const { host, path } = location
  if (host === "github.com") {
    const [owner, repo] = path.split("/")
    if (!owner || !repo) return null
    return `https://github.com/${owner}/${repo}/settings/keys/new`
  }
  if (host === "gitlab.com") {
    return `https://gitlab.com/${path}/-/settings/repository#js-deploy-keys-settings`
  }
  if (host === "bitbucket.org") {
    return `https://bitbucket.org/${path}/admin/access-keys/`
  }
  return null
}

/** What a passing check found, per format (`MarketplaceCheckService`). */
const FOUND_BY_FORMAT: Record<MarketplaceFormat, string> = {
  claude: ".claude-plugin/marketplace.json found",
  codex: ".agents/plugins/marketplace.json found",
  skills: "SKILL.md folder found",
}

/**
 * The line for a passing check. It says only what `ok` proves: the branch was
 * read (the checked one, else the remote default the result reports) and it
 * has what the format needs. The catalog file is found, not parsed.
 */
export function connectionOkMessage(
  values: MarketplaceCheckValues,
  result: MarketplaceCheckResult,
): string {
  const branch = values.git_branch.trim() || result.default_branch || ""
  const found = FOUND_BY_FORMAT[values.type]
  return branch
    ? `Connection OK: branch ${branch}, ${found}`
    : `Connection OK: ${found}`
}

export function problemCountLabel(n: number): string {
  return `${n} connection problem${n === 1 ? "" : "s"}`
}
