# Tool Call Rendering — Technical Reference

## File Locations

### Dispatcher

- `frontend/src/components/Chat/ToolCallBlock.tsx` — Central dispatcher: imports all specialized blocks, matches `toolName.toLowerCase()` + required input fields, delegates rendering. Resolves the read/write/edit file path as `file_path` then `path` (OpenCode 2.x `read` sends `path`). Handles compact mode branching for Read, Edit, Bash tools inline

### Specialized Tool Blocks

- `frontend/src/components/Chat/ReadToolBlock.tsx` — Displays the file path from tool input
- `frontend/src/components/Chat/WriteToolBlock.tsx` — Displays `file_path` and `content`
- `frontend/src/components/Chat/EditToolBlock.tsx` — Displays `file_path` with `old_string` → `new_string` comparison
- `frontend/src/components/Chat/ApplyPatchToolBlock.tsx` — Renders the OpenCode `apply_patch` tool's (named `patch` on OpenCode 2.x, dispatched on either name; the `toolName` prop labels the raw fallback) `patch_text` as a proper diff (parses the `*** Begin/End Patch`, `*** Add/Update/Delete File:`, `*** Move to:`, `@@`, `+`/`-`/context envelope). Per-file op badge (Add/Update/Delete) + `+N/−M` counts + colored monospace diff body, collapsible past 8 lines, multi-file aware, compact one-liner mode. Unparseable input falls back to a raw `<pre>` (never markdown). Added because `apply_patch` has no other dedicated block, so it fell through to the default renderer which markdown-flattened the diff (single newlines collapsed to spaces, `***`/`-`/`+` mis-parsed)
- `frontend/src/components/Chat/BashToolBlock.tsx` — Displays `command` in a styled block
- `frontend/src/components/Chat/CompactBashBlock.tsx` — Compact variant of BashToolBlock, used when `conversationModeUi === "compact"`
- `frontend/src/components/Chat/GlobToolBlock.tsx` — Displays `pattern` for file matching
- `frontend/src/components/Chat/WebSearchToolBlock.tsx` — Displays `query` text
- `frontend/src/components/Chat/WebFetchToolBlock.tsx` — Displays `url` as clickable link with optional `prompt` subtitle
- `frontend/src/components/Chat/TodoWriteToolBlock.tsx` — Renders `todos[]` array with status checkmarks (pending/in_progress/completed)
- `frontend/src/components/Chat/AskUserQuestionToolBlock.tsx` — Shows count of `questions[]`, opens debug modal on click
- `frontend/src/components/Chat/KnowledgeQueryToolBlock.tsx` — Shows `query` + optional `article_ids` list
- `frontend/src/components/Chat/AgentHandoverToolBlock.tsx` — Shows the target agent name and the task title/description, differentiates direct handover from inbox task; `ToolCallBlock.tsx` routes `mcp__cinna__tasks_create`, `cinna_tasks_create` and the retired `mcp__agent_task__create_task` here (`CREATE_TASK_TOOLS`), and `tasks_report` / the retired `update_status` to `UpdateSessionStateToolBlock` (`REPORT_TASK_TOOLS`)
- `frontend/src/components/Chat/UpdateSessionStateToolBlock.tsx` — Shows `state` (completed/needs_input/error) + `summary`
- `frontend/src/components/Chat/SkillToolBlock.tsx` — "Loading skill *name*" for the `skill` tool, with the `GraduationCap` glyph the addons surfaces use for a skill, and Claude Code's optional `args` on a labelled second line. Compact variant inline, matching the Read/Edit compact rows. **Three input shapes, all confirmed:** OpenCode sends `{name}` (1.x, observed in recorded sessions) or `{id}` (2.x) and Claude Code sends `{skill, args}` (its live tool schema); `ToolCallBlock` tries `name` → `skill` → `skill_name` → `id` and, finding none, falls through to the default renderer. The *tool name* needs no such fallback — `core/server/adapters/tool_name_registry.py` maps `Skill → skill`, so both engines arrive lowercase — but that registry maps **names only**, never input keys, which is why the key chain exists. Adding an engine, or an adapter that reshapes `tool_input`, is what would silently un-fire this block. See [agent_skills](../../agents/agent_skills/agent_skills.md)
- `frontend/src/components/Chat/WebappActionBlock.tsx` — Shows action name + data payload (rendered in StreamEventRenderer, not ToolCallBlock dispatcher)

### Supporting Components

- `frontend/src/components/Chat/MarkdownRenderer.tsx` — Used by default renderer for markdown-like tool input values
- `frontend/src/components/Chat/StreamEventRenderer.tsx` — Routes `type === "tool"` events to ToolCallBlock, routes `type === "webapp_action"` directly to WebappActionBlock

## Data Flow

### During Streaming

```
WebSocket stream_event (type: "tool")
  → useSessionStreaming handler
  → streamingEvents state update
  → MessageList passes to StreamingMessage
  → StreamingMessage renders StreamEventRenderer
  → StreamEventRenderer checks event.type === "tool"
  → ToolCallBlock receives: toolName=event.tool_name, toolInput=event.metadata.tool_input, conversationModeUi
```

### In Persisted Messages

```
MessageBubble receives message
  → Extracts streaming_events from message.message_metadata.streaming_events
  → Passes to StreamEventRenderer
  → Same dispatch path as streaming
```

## Props Interface

`ToolCallBlockProps`:
- `toolName: string` — Tool identifier, lowercased for matching
- `toolInput?: Record<string, any>` — Structured tool parameters
- `conversationModeUi?: string` — `"detailed"` (default) or `"compact"`

## Extending with New Tool Blocks

1. Create `frontend/src/components/Chat/YourToolBlock.tsx` with appropriate props <!-- nocheck -->
2. Import in `frontend/src/components/Chat/ToolCallBlock.tsx`
3. Add condition before the default renderer: `if (toolNameLower === "newtool" && toolInput?.required_field) { return <NewToolBlock ... /> }`
4. For compact mode support: check `isCompact` and return simplified JSX or a dedicated compact component
5. Unrecognized tools always fall through to the default JSON renderer — the new block is purely an enhancement
6. **Add the block to the list above.** This file is the only inventory of which tools have a renderer; a block that is not listed here is one nobody can find. (`SkillToolBlock` shipped without this step and was caught by a docs audit, not by anyone reading the code.)
7. **Check the tool's input shape per engine.** `tool_name_registry.py` unifies tool *names* across Claude Code and OpenCode; it does **not** touch `tool_input`, so the same tool can arrive with different keys from each engine. Match the keys you have evidence for and let the rest fall through — never guess a key and let the block render a partial state

## Styling Conventions

- Tool blocks use `text-sm` sizing with muted foreground colors
- Icons from `lucide-react` at `h-3.5 w-3.5` to `h-4 w-4`
- Background: `bg-slate-100 dark:bg-slate-800` for default, specialized blocks may vary
- Code/path values: `font-mono bg-muted px-1 py-0.5 rounded text-xs`
- Compact blocks: inline-flex layout, minimal vertical space
