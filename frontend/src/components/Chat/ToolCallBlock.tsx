import { FileEdit, FileText, Wrench } from "lucide-react"
import { AgentHandoverToolBlock } from "./AgentHandoverToolBlock"
import { ApplyPatchToolBlock } from "./ApplyPatchToolBlock"
import { AskUserQuestionToolBlock } from "./AskUserQuestionToolBlock"
import { BashToolBlock } from "./BashToolBlock"
import { CapabilityProposalBlock } from "./CapabilityProposalBlock"
import { CompactBashBlock } from "./CompactBashBlock"
import { EditToolBlock } from "./EditToolBlock"
import { GlobToolBlock } from "./GlobToolBlock"
import { KnowledgeQueryToolBlock } from "./KnowledgeQueryToolBlock"
import { MarkdownRenderer } from "./MarkdownRenderer"
import { ReadToolBlock } from "./ReadToolBlock"
import { SkillToolBlock } from "./SkillToolBlock"
import { TodoWriteToolBlock } from "./TodoWriteToolBlock"
import { UpdateSessionStateToolBlock } from "./UpdateSessionStateToolBlock"
import { WebFetchToolBlock } from "./WebFetchToolBlock"
import { WebSearchToolBlock } from "./WebSearchToolBlock"
import { WriteToolBlock } from "./WriteToolBlock"
import { isCapabilityProposeTool } from "@/utils/capabilities"
import { isMessagesSendTool } from "@/utils/messageDrafts"
import { MessageDraftBlock } from "./MessageDraftBlock"

interface ToolCallBlockProps {
  toolName: string
  toolInput?: Record<string, any>
  conversationModeUi?: string
  /** The agent message holding this event (capability cards match on it). */
  messageId?: string
  /** Position among this message's proposals of the same `ref`. */
  occurrence?: number
  /** The message is still streaming. */
  isLive?: boolean
  /** For a `messages_send` call: its position and every such call's title. */
  draftCall?: { position: number; titles: (string | undefined)[] }
}

const CREATE_TASK_TOOLS = new Set([
  "mcp__cinna__tasks_create",
  "cinna_tasks_create",
  "mcp__agent_task__create_task",
])

const REPORT_TASK_TOOLS = new Set([
  "mcp__cinna__tasks_report",
  "cinna_tasks_report",
  "mcp__agent_task__update_status",
])

export function ToolCallBlock({
  toolName,
  toolInput,
  conversationModeUi = "detailed",
  messageId,
  occurrence = 0,
  isLive = false,
  draftCall,
}: ToolCallBlockProps) {
  const isCompact = conversationModeUi === "compact"
  const toolNameLower = toolName.toLowerCase()

  // A building agent's addon proposal: the card, in both modes (it is a
  // decision, not trace).
  if (isCapabilityProposeTool(toolName)) {
    return (
      <CapabilityProposalBlock
        messageId={messageId}
        occurrence={occurrence}
        toolInput={toolInput}
        isLive={isLive}
      />
    )
  }

  // A message the agent prepared for the user to approve: the card, in both
  // modes. The generic block is never the fallback (it renders tool-input
  // strings as markdown).
  if (isMessagesSendTool(toolName)) {
    return (
      <MessageDraftBlock
        messageId={messageId}
        position={draftCall?.position ?? 0}
        callTitles={
          draftCall?.titles ??
          [typeof toolInput?.title === "string" ? toolInput.title : undefined]
        }
        isLive={isLive}
      />
    )
  }

  // Helper: get a tool input value by snake_case key, falling back to camelCase.
  // Claude Code uses snake_case (file_path), OpenCode uses camelCase (filePath).
  const getInput = (snakeKey: string): any => {
    if (!toolInput) return undefined
    if (toolInput[snakeKey] !== undefined) return toolInput[snakeKey]
    // Convert snake_case to camelCase for fallback lookup
    const camelKey = snakeKey.replace(/_([a-z])/g, (_, c) => c.toUpperCase())
    return toolInput[camelKey]
  }

  // Special rendering for Read tool
  // OpenCode 2.x read (and possibly write/edit) sends `path` instead.
  const filePath = getInput("file_path") || getInput("path")
  if (toolNameLower === "read" && filePath) {
    if (isCompact) {
      const fileName = filePath.split("/").pop() || filePath
      return (
        <div className="inline-flex items-center gap-2 text-sm text-muted-foreground/80 mb-1">
          <FileText className="h-3.5 w-3.5 flex-shrink-0" />
          <span>
            Reading file{" "}
            <code className="font-mono bg-muted px-1 py-0.5 rounded text-xs">
              {fileName}
            </code>
          </span>
        </div>
      )
    }
    return <ReadToolBlock filePath={filePath} />
  }

  // Special rendering for Write tool
  const writeContent = getInput("content")
  if (toolNameLower === "write" && filePath && writeContent) {
    return <WriteToolBlock filePath={filePath} content={writeContent} />
  }

  // Special rendering for OpenCode apply_patch tool (named `apply_patch` or,
  // on OpenCode 2.x, `patch`) — render patch_text as a proper diff instead of letting the default renderer markdown-flatten it.
  const patchText = getInput("patch_text")
  if (
    (toolNameLower === "apply_patch" || toolNameLower === "patch") &&
    typeof patchText === "string" &&
    patchText.trim()
  ) {
    return (
      <ApplyPatchToolBlock
        patchText={patchText}
        isCompact={isCompact}
        toolName={toolNameLower}
      />
    )
  }

  // Special rendering for Edit tool
  const oldString = getInput("old_string")
  const newString = getInput("new_string")
  if (toolNameLower === "edit" && filePath && oldString && newString) {
    if (isCompact) {
      const fileName = filePath.split("/").pop() || filePath
      return (
        <div className="inline-flex items-center gap-2 text-sm text-muted-foreground/80 mb-1">
          <FileEdit className="h-3.5 w-3.5 flex-shrink-0" />
          <span>
            Editing file{" "}
            <code className="font-mono bg-muted px-1 py-0.5 rounded text-xs">
              {fileName}
            </code>{" "}
            ...
          </span>
        </div>
      )
    }
    return (
      <EditToolBlock
        filePath={filePath}
        oldString={oldString}
        newString={newString}
      />
    )
  }

  // Special rendering for TodoWrite tool
  const todos = getInput("todos")
  if (toolNameLower === "todowrite" && todos && Array.isArray(todos)) {
    return <TodoWriteToolBlock todos={todos} />
  }

  // Special rendering for AskUserQuestion tool
  const questions = getInput("questions")
  if (
    toolNameLower === "askuserquestion" &&
    questions &&
    Array.isArray(questions)
  ) {
    return <AskUserQuestionToolBlock questions={questions} />
  }

  // Special rendering for Glob tool
  const globPattern = getInput("pattern") || toolInput?.glob
  if (toolNameLower === "glob" && globPattern) {
    return <GlobToolBlock pattern={globPattern} />
  }

  // Special rendering for WebSearch tool
  const searchQuery = getInput("query")
  if (toolNameLower === "websearch" && searchQuery) {
    return <WebSearchToolBlock query={searchQuery} />
  }

  // Special rendering for WebFetch tool
  const fetchUrl = getInput("url")
  if (toolNameLower === "webfetch" && fetchUrl) {
    return <WebFetchToolBlock url={fetchUrl} prompt={getInput("prompt")} />
  }

  // Special rendering for Bash tool
  const command = getInput("command")
  if (toolNameLower === "bash" && command) {
    if (isCompact) {
      return <CompactBashBlock command={command} />
    }
    return <BashToolBlock command={command} />
  }

  // Special rendering for Knowledge Query tool
  const knowledgeQuery = getInput("query")
  const articleIds = getInput("article_ids")
  if (
    toolNameLower === "mcp__knowledge__query_integration_knowledge" &&
    knowledgeQuery
  ) {
    return (
      <KnowledgeQueryToolBlock query={knowledgeQuery} articleIds={articleIds} />
    )
  }

  // Special rendering for task creation: the `cinna` server's tasks_create
  // (Claude Code and OpenCode names) and the retired agent_task create_task.
  const taskTitle = getInput("title")
  if (CREATE_TASK_TOOLS.has(toolNameLower) && taskTitle) {
    const description = getInput("description")
    const fullMessage = description
      ? `${taskTitle}\n\n${description}`
      : taskTitle
    return (
      <AgentHandoverToolBlock
        targetAgentId={undefined}
        targetAgentName={getInput("assignee") || getInput("assigned_to")}
        taskMessage={fullMessage}
      />
    )
  }

  // Special rendering for the executor's statement: tasks_report, and the
  // retired agent_task update_status.
  const sessionState = getInput("status")
  if (REPORT_TASK_TOOLS.has(toolNameLower) && sessionState) {
    const blocked = sessionState === "blocked"
    return (
      <UpdateSessionStateToolBlock
        state={blocked ? "needs_input" : sessionState}
        summary={
          (blocked && getInput("question")) ||
          getInput("summary") ||
          getInput("reason")
        }
      />
    )
  }

  // Special rendering for the Skill tool. OpenCode sends {name} (1.x) or {id} (2.x), Claude Code
  // sends {skill, args} — accept either shape.
  if (toolNameLower === "skill") {
    const skillName =
      getInput("name") ||
      getInput("skill") ||
      getInput("skill_name") ||
      getInput("id")
    if (typeof skillName === "string" && skillName.trim()) {
      const skillArgs = getInput("args")
      return (
        <SkillToolBlock
          skillName={skillName}
          args={
            typeof skillArgs === "string" && skillArgs.trim()
              ? skillArgs
              : undefined
          }
          isCompact={isCompact}
        />
      )
    }
  }

  // Default rendering for other tools
  return (
    <div className="flex items-start gap-2 text-sm bg-slate-100 dark:bg-slate-800 border border-border rounded px-3 py-2">
      <Wrench className="h-4 w-4 text-muted-foreground mt-0.5 flex-shrink-0" />
      <div className="flex-1 min-w-0">
        <div className="font-medium text-foreground/90 mb-1">
          Using tool:{" "}
          <code className="font-mono bg-muted px-1.5 py-0.5 rounded text-xs">
            {toolName}
          </code>
        </div>
        {toolInput && Object.keys(toolInput).length > 0 && (
          <div className="space-y-1 text-xs">
            {Object.entries(toolInput).map(([key, value]) => (
              <div key={key} className="flex flex-col gap-0.5">
                <span className="font-semibold text-foreground/80">{key}:</span>
                <div className="pl-3 text-foreground/70">
                  {typeof value === "string" ? (
                    // Check if the value contains markdown-like content (code blocks, lists, etc.)
                    value.includes("\n") ||
                    value.includes("```") ||
                    value.includes("- ") ? (
                      <MarkdownRenderer
                        content={value}
                        className="prose prose-xs dark:prose-invert max-w-none"
                      />
                    ) : (
                      <span className="whitespace-pre-wrap break-words">
                        {value}
                      </span>
                    )
                  ) : (
                    <pre className="whitespace-pre-wrap break-words font-mono">
                      {JSON.stringify(value, null, 2)}
                    </pre>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
