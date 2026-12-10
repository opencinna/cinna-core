import type { PluginRepositoryNeed } from "@/client"

/**
 * The words for a plugin's repository and MCP needs. The admin's Cinna
 * manifest card and the Add addon dialog both read them from here, so a need
 * reads the same on both.
 */

/** Temporary: goes away once cloud agents can check out repositories. */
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
