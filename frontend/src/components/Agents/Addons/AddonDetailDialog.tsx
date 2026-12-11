import { useQuery } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"
import { ChevronRight, MessageCircle, Wrench } from "lucide-react"
import { useState } from "react"

import type { AddonPublic, SkillEntryPublic } from "@/client"
import { SkillsService } from "@/client"
import { SkillContentFact } from "@/components/Agents/SkillContentFact"
import { SkillCredentialSlotRow } from "@/components/Catalog/SkillCredentialSlotRow"
import { ListRow, ListRowGroup, RowInfo } from "@/components/Common/ListRow"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import {
  addonFormatLabel,
  addonIsFlagged,
  addonNoun,
  addonRowStatus,
  addonSourceFlag,
} from "@/utils/addons"
import type { AddonNeeds } from "@/utils/pluginNeeds"
import { skillRevisionLabel } from "@/utils/skillCatalog"
import { ISSUE_REASON_COPY } from "@/utils/skillCredentials"
import { formatSkillSize, skillKey, skillRowStatus } from "@/utils/skills"
import { AddonLocalBadge } from "./AddonBadges"
import { AddonNeedsSection } from "./AddonNeedsSection"
import { SkillDeclaredCredentials } from "./SkillDeclaredCredentials"
import { SkillDetailDialog } from "./SkillDetailDialog"
import { SkillDocumentTabs } from "./SkillDocumentTabs"

interface AddonDetailDialogProps {
  agentId: string
  addon: AddonPublic
  /** What the plugin needs before it works, when it needs anything. */
  needs?: AddonNeeds
  /** Open the plugin's Finish setup. The host closes this dialog first. */
  onSetUp: () => void
  open: boolean
  onOpenChange: (open: boolean) => void
}

function Fact({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <span className="shrink-0 text-xs text-muted-foreground">{label}</span>
      <span className="min-w-0 truncate text-sm">{value}</span>
    </div>
  )
}

/**
 * "What is this addon, where did it come from, what does it ship, and why is
 * it flagged" — S2, read-only.
 *
 * A **new composition**: no house pattern covers a read-only dialog whose body
 * is facts plus a document. A row that *is* one skill (a catalog install, a
 * local folder, a `skills`-format entry) splits the two into tabs at the top —
 * **Details** and **SKILL.md** (`SkillDocumentTabs`) — because stacked, every
 * open was the facts over a page of prose. A plugin that ships *n* skills has
 * no single document: its facts are followed by one row per skill, and a row
 * opens `SkillDetailDialog` — a dialog over this one, which R8 discourages and
 * which this used to avoid by swapping one skill's source into its own body.
 * That did not survive a plugin like chrome-devtools-mcp: a dozen rows plus a
 * document pane overflowed the viewport. So this dialog scrolls, and a skill
 * gets a dialog of its own.
 *
 * Nothing here mutates. Every verb — enable, update, uninstall, share — stays
 * on the row that opened this (A2/R8).
 */
export function AddonDetailDialog({
  agentId,
  addon,
  needs,
  onSetUp,
  open,
  onOpenChange,
}: AddonDetailDialogProps) {
  const skills = addon.skills ?? []
  const credentialIssues = addon.credential_issues ?? []
  const [openSkillKey, setOpenSkillKey] = useState<string | null>(null)
  const { showSuccessToast, showErrorToast } = useCustomToast()

  const copyCommit = async (hash: string | null | undefined) => {
    if (!hash) return
    try {
      await navigator.clipboard.writeText(hash)
      showSuccessToast("Commit hash copied")
    } catch {
      // `navigator.clipboard` is undefined outside a secure context and
      // `writeText` rejects on a denied permission; unhandled, both leave a
      // control that visibly does nothing.
      showErrorToast("Failed to copy the commit hash")
    }
  }

  const link = addon.link ?? null
  const source = addonSourceFlag(addon)
  const SourceIcon = source.icon
  const status = addonRowStatus(addon)
  const noun = addonNoun(addon)

  // A catalog install pins a revision, and the revision *number* is what a
  // publisher and a consumer talk about — the link carries only its uuid, so
  // the package is read to turn one into the other. Catalog rows only.
  const packageId = link?.skill_package_id ?? null
  const { data: pkg } = useQuery({
    queryKey: ["skills-catalog", "package", packageId ?? "none"],
    queryFn: () =>
      SkillsService.getSkillPackage({ packageId: packageId ?? "" }),
    enabled: !!packageId,
  })
  const pinnedRevision = pkg?.revisions?.find(
    (rev) => rev.id === link?.skill_package_revision_id,
  )

  const openSkill: SkillEntryPublic | undefined = skills.find(
    (skill) => skillKey(skill) === openSkillKey,
  )

  // The same two glyphs the Add addon modes step puts beside its checkboxes,
  // so the fact reads as the answer to that step's question.
  const conversation = (
    <span className="inline-flex items-center gap-1">
      <MessageCircle className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
      Conversation
    </span>
  )
  const building = (
    <span className="inline-flex items-center gap-1">
      <Wrench className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
      Building
    </span>
  )
  const modesValue = link ? (
    <span className="inline-flex items-center gap-1">
      {link.conversation_mode && link.building_mode ? (
        <>
          {conversation}
          <span>and</span>
          {building}
        </>
      ) : link.conversation_mode ? (
        <>
          {conversation}
          <span>only</span>
        </>
      ) : link.building_mode ? (
        <>
          {building}
          <span>only</span>
        </>
      ) : (
        "No mode enabled"
      )}
    </span>
  ) : null

  // A row that *is* one skill can put that skill's own facts in the fact list;
  // a plugin that ships several has nothing single to say and lists them below.
  const soleSkill = skills.length === 1 ? skills[0] : undefined

  // Resolved once: the helper narrows to `string | null`, so calling it twice
  // in the JSX left the second call needing a cast the first had already
  // earned.
  const formatLabel = addonFormatLabel(addon.plugin_type)

  // Everything but the document: the Details tab for a one-skill row, the head
  // of the body for a plugin.
  const details = (
    <>
      {/* Why it is flagged. Absent when the addon is healthy: an "all good"
          panel on every open would be the row's dot said twice. */}
      {addonIsFlagged(addon) && (
        <Alert variant={addon.status === "error" ? "destructive" : "default"}>
          <AlertDescription>
            {status.label}
            {addon.status_code === "orphan" && (
              <> Nothing on this agent installed it.</>
            )}
          </AlertDescription>
        </Alert>
      )}

      {/* Which slots are not usable, and why — rows rather than facts: a
          slot is a user-typed id, and `Fact`'s shrink-0 label cannot hold
          one. The same row the install dialogs showed for the same slot.
          Keyed on the issues, not on `status_code`: a link failure
          (`not_materialized`, `unverified`) outranks `credential_missing`
          for the row's dot, but the slots are still unusable. */}
      {credentialIssues.length > 0 && (
        <div className="space-y-1.5">
          <Label>Credentials</Label>
          <ListRowGroup>
            {credentialIssues.map((issue) => {
              const copy = ISSUE_REASON_COPY[issue.reason]
              return (
                <SkillCredentialSlotRow
                  key={`${issue.type}:${issue.slot}`}
                  slot={issue.slot}
                  type={issue.type}
                  status={{
                    tone: "warning",
                    label: copy.sentence(issue.slot),
                  }}
                  summary={copy.short}
                />
              )
            })}
          </ListRowGroup>
          <Button asChild variant="link" className="h-auto px-0">
            <Link
              to="/agent/$agentId"
              params={{ agentId }}
              hash="credentials"
              onClick={() => onOpenChange(false)}
            >
              Open the agent's Credentials tab
            </Link>
          </Button>
        </div>
      )}

      {/* No issues: what the skill needs, so the row's key flag has
          somewhere to point. The server checks every declared slot — a
          catalog row against its pinned revision, any other source against
          its SKILL.md — so no issues means every slot is usable. */}
      {credentialIssues.length === 0 && soleSkill && (
        <SkillDeclaredCredentials
          credentials={soleSkill.credentials ?? []}
          summary="Linked to this agent"
        />
      )}

      {needs && <AddonNeedsSection needs={needs} onSetUp={onSetUp} />}

      {/* The facts, in the two-column shape the package card uses so the two
          read as one product. */}
      <div className="space-y-1.5">
        {/* The row's own badge, repeated rather than left behind: a dialog
            opened from a badged row that drops the badge reads as a
            different thing than the row it came from. "Published" is a flag
            on the row and a fact below, so it is not repeated here. */}
        {addon.source === "local" && (
          <div className="flex flex-wrap items-center gap-1.5 pb-0.5">
            <AddonLocalBadge addon={addon} />
          </div>
        )}
        {addon.description && (
          <p className="text-sm break-words text-muted-foreground">
            {addon.description}
          </p>
        )}
        {addon.version ? (
          <Fact label="Version" value={`v${addon.version}`} />
        ) : (
          // Same rule as the row: an absent version is a fact on a local
          // skill and noise on a marketplace entry.
          addon.source === "local" && (
            <Fact
              label="Version"
              value={
                <span className="text-muted-foreground">
                  No version in SKILL.md
                </span>
              }
            />
          )
        )}
        {formatLabel && <Fact label="Format" value={formatLabel} />}
        {addon.marketplace_name && addon.source !== "local" && (
          <Fact label="Marketplace" value={addon.marketplace_name} />
        )}
        {pinnedRevision && (
          <Fact
            label="Pinned revision"
            value={skillRevisionLabel(pinnedRevision)}
          />
        )}
        {link?.installed_commit_hash && (
          <Fact
            label="Commit"
            // A hash exists to be pasted somewhere — into a `git log`, a bug
            // report — so the value itself is the copy control: hover says
            // so, click copies. No second input for it.
            value={
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    className="max-w-full cursor-pointer truncate rounded font-mono text-sm hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                    aria-label="Copy the commit hash"
                    onClick={() => copyCommit(link.installed_commit_hash)}
                  >
                    {link.installed_commit_hash}
                  </button>
                </TooltipTrigger>
                <TooltipContent side="top" className="text-xs">
                  Click to copy
                </TooltipContent>
              </Tooltip>
            }
          />
        )}
        {addon.repository_url && (
          <Fact
            label="Repository"
            value={
              <a
                href={addon.repository_url}
                target="_blank"
                rel="noopener noreferrer"
                className="block max-w-full truncate hover:underline"
              >
                {addon.repository_url}
              </a>
            }
          />
        )}
        {link && (
          <Fact
            label="Installed"
            // The house component, not a bare `formatDistanceToNow`: the
            // server's naive-UTC string has to be parsed as UTC, and the
            // hover gives the full local date.
            value={<RelativeTime timestamp={link.created_at} showTooltip />}
          />
        )}
        {modesValue && <Fact label="Modes" value={modesValue} />}
        {soleSkill?.path && <Fact label="Path" value={soleSkill.path} />}
        {soleSkill && (
          <Fact label="Size" value={formatSkillSize(soleSkill.size_bytes)} />
        )}
        {soleSkill && <SkillContentFact agentId={agentId} skill={soleSkill} />}
        {soleSkill && (
          <Fact
            label="Invocation"
            value={
              soleSkill.user_invocable
                ? `From chat as /${soleSkill.name}`
                : "Model-invoked only"
            }
          />
        )}
        {soleSkill?.has_scripts && (
          <Fact label="Scripts" value="Ships scripts the agent can run" />
        )}
        {addon.published_package_id && (
          // The word the row no longer spends a badge on. Deliberately NOT
          // labelled "Package id": `published_package_id` is the package's
          // **uuid**, while "package id" means the reverse-domain handle
          // everywhere else in the product (`SkillPackageCard` prints
          // `localhost.skill.dad-jokes` under exactly that label). Printing
          // a uuid there gave one label two meanings. The handle is one
          // click away through the catalog link below, which is where a
          // publisher goes to copy it anyway.
          <Fact label="Published" value="In the skills catalog" />
        )}
        {/* Links onward rather than opening the catalog in a second dialog. */}
        {(addon.published_package_id ?? packageId) && (
          <Button asChild variant="link" className="h-auto px-0">
            <Link
              to="/catalog/skills/$packageId"
              params={{
                packageId: (addon.published_package_id ?? packageId) as string,
              }}
            >
              Open in the skills catalog
            </Link>
          </Button>
        )}
      </div>
    </>
  )

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* Capped and scrolling: a plugin's skill list is data-driven and the
          dialog must not grow past the viewport with it. */}
      <DialogContent
        className="max-h-[85vh] overflow-x-hidden overflow-y-auto sm:max-w-2xl [&>*]:min-w-0"
        // Radix moves focus to the first focusable thing on open, which is the
        // click-to-copy commit button — and a tooltip opens on focus, so the
        // dialog appeared with "Click to copy" showing over nothing the
        // pointer was near. Focus the body itself instead; Tab still reaches
        // every control in order.
        onOpenAutoFocus={(e) => {
          e.preventDefault()
          ;(e.currentTarget as HTMLElement | null)?.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex min-w-0 items-center gap-2">
            <SourceIcon className="h-5 w-5 shrink-0" />
            <span className="truncate">{addon.display_name}</span>
          </DialogTitle>
          <DialogDescription>
            {source.label}
            {addon.author ? ` · by ${addon.author}` : ""}
          </DialogDescription>
        </DialogHeader>

        {/* One skill: facts and its SKILL.md as two tabs. Several: the facts,
            then one row per skill, and the row opens the skill's own dialog. */}
        {soleSkill ? (
          <SkillDocumentTabs agentId={agentId} skill={soleSkill}>
            {details}
          </SkillDocumentTabs>
        ) : (
          <>
            {details}
            {skills.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                This {noun} ships no skills.
              </p>
            ) : (
              <div>
                <p className="mb-1 text-xs text-muted-foreground">
                  Ships {skills.length} skills — open one to read it.
                </p>
                <ListRowGroup>
                  {skills.map((skill) => {
                    const key = skillKey(skill)
                    return (
                      // The whole row is the control, as the plugin's own row
                      // is on the Addons card: click, or Enter / Space, opens
                      // it.
                      // biome-ignore lint/a11y/useSemanticElements: `ListRow` renders `div`s, which a real `<button>` cannot contain.
                      <div
                        key={key}
                        role="button"
                        tabIndex={0}
                        aria-label={`Details of the skill ${skill.name}`}
                        className="min-w-0 cursor-pointer outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset"
                        onClick={() => setOpenSkillKey(key)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault()
                            setOpenSkillKey(key)
                          }
                        }}
                      >
                        <ListRow
                          status={skillRowStatus(skill)}
                          title={skill.name}
                          meta={skill.description}
                          flags={
                            <RowInfo
                              facts={[
                                skill.path,
                                skill.has_scripts &&
                                  "Ships scripts the agent can run",
                                skill.user_invocable
                                  ? `Invocable from chat as /${skill.name}`
                                  : "Model-invoked only",
                                formatSkillSize(skill.size_bytes),
                              ]}
                            />
                          }
                        >
                          <ChevronRight className="h-4 w-4 text-muted-foreground" />
                        </ListRow>
                      </div>
                    )
                  })}
                </ListRowGroup>
              </div>
            )}
          </>
        )}

        {openSkill && (
          <SkillDetailDialog
            agentId={agentId}
            skill={openSkill}
            partOf={`Part of the ${noun} ${addon.display_name}`}
            open
            onOpenChange={(next) => {
              if (!next) setOpenSkillKey(null)
            }}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
