import { useState, useEffect, useMemo, KeyboardEvent, forwardRef, DragEvent } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { eventService, EventTypes } from "@/services/eventService"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { Send, Square, Loader2, Plus, Paperclip, Sparkles } from "lucide-react"
import { RotatingHints } from "@/components/Common/RotatingHints"
import { FileUploadModal } from "./FileUploadModal"
import { GettingStartedModal } from "@/components/Onboarding/GettingStartedModal"
import { FileBadge } from "./FileBadge"
import { FilesService, MessagesService, UtilsService } from "@/client"
import type { FileUploadPublic, SessionCommandPublic } from "@/client"
import { SlashCommandPopup } from "./SlashCommandPopup"
import useCustomToast from "@/hooks/useCustomToast"

interface MessageInputProps {
  onSend: (content: string, fileIds?: string[]) => void
  onStop?: () => void
  /** @deprecated Use isStreaming instead. Kept for backward compatibility. */
  sendDisabled?: boolean
  /** When true, the stop button is shown and the agent is responding. Input remains enabled so the user can queue messages. */
  isStreaming?: boolean
  isInterruptPending?: boolean
  placeholder?: string
  agentId?: string
  mode?: "building" | "conversation"
  isNewAgent?: boolean
  /** When provided, enables slash command autocomplete popup. */
  sessionId?: string
  /**
   * Imperative seed for the input text (used to restore a message after a
   * failed send so the user can retry). The `nonce` makes every seed request
   * distinct so re-seeding the *same* text twice still fires; the textarea is
   * only repopulated when it is currently empty, so it never clobbers text the
   * user is actively typing.
   */
  seed?: { text: string; nonce: number; files?: FileUploadPublic[] }
  /**
   * For a narrow docked panel (the dashboard chat): tighter padding, 40 px
   * Add and Send buttons, and no rotating hints row — so the textarea keeps room for its placeholder at
   * 320–360 px.
   */
  compact?: boolean
}

export const MessageInput = forwardRef<HTMLTextAreaElement, MessageInputProps>(
  function MessageInput({
    onSend,
    onStop,
    sendDisabled = false,
    isStreaming = false,
    isInterruptPending = false,
    placeholder = "Type your message...",
    agentId,
    mode = "conversation",
    isNewAgent = false,
    sessionId,
    seed,
    compact = false,
  }, ref) {
    // Resolve effective streaming state: prefer the new isStreaming prop, fall
    // back to the legacy sendDisabled prop so callers that haven't migrated yet
    // still work correctly.
    const effectiveIsStreaming = isStreaming || sendDisabled
    const [message, setMessage] = useState("")
    const [attachedFiles, setAttachedFiles] = useState<FileUploadPublic[]>([])
    const [showFileModal, setShowFileModal] = useState(false)
    const [isDraggingOver, setIsDraggingOver] = useState(false)
    const [showGettingStarted, setShowGettingStarted] = useState(false)
    const [isHovering, setIsHovering] = useState(false)
    const [showCommandPopup, setShowCommandPopup] = useState(false)
    const [selectedCommandIndex, setSelectedCommandIndex] = useState(-1)
    const { showErrorToast } = useCustomToast()
    const queryClient = useQueryClient()

    // Seed the input from the `seed` prop (e.g. restoring a message after a
    // failed send). Keyed on the nonce so the same text can be re-seeded; only
    // applied when the textarea is empty so it never clobbers active typing.
    useEffect(() => {
      if (seed?.text) {
        setMessage((current) => (current.trim() ? current : seed.text))
      }
      // Already-uploaded files to attach (Open with agent), unsent.
      const seedFiles = seed?.files
      if (seedFiles?.length) {
        setAttachedFiles((current) => [
          ...current,
          ...seedFiles.filter((f) => !current.some((c) => c.id === f.id)),
        ])
      }
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [seed?.nonce])

    const { data: commandsData } = useQuery({
      queryKey: ["sessionCommands", sessionId],
      queryFn: () => MessagesService.listSessionCommands({ sessionId: sessionId! }),
      enabled: !!sessionId && showCommandPopup,
      staleTime: 30_000,
    })

    // Live-refresh the /run:* slash command list when the backend re-caches
    // CLI commands from the environment. Scope by agent_id so an unrelated
    // agent's refresh doesn't invalidate this session's command list.
    useEffect(() => {
      if (!sessionId) return

      const subId = eventService.subscribe(
        EventTypes.CLI_COMMANDS_UPDATED,
        (event) => {
          if (agentId && event.meta?.agent_id && event.meta.agent_id !== agentId) {
            return
          }
          queryClient.invalidateQueries({
            queryKey: ["sessionCommands", sessionId],
          })
        },
      )

      return () => {
        eventService.unsubscribe(subId)
      }
    }, [sessionId, agentId, queryClient])

    const filteredCommands = useMemo<SessionCommandPublic[]>(() => {
      if (!commandsData?.commands || !message.startsWith("/")) return []
      const query = message.slice(1).toLowerCase()
      if (!query) return commandsData.commands
      return commandsData.commands.filter((cmd) =>
        cmd.name.toLowerCase().includes(query),
      )
    }, [commandsData, message])

    // Clamp selectedCommandIndex when filteredCommands length changes
    useEffect(() => {
      if (filteredCommands.length === 0) {
        setSelectedCommandIndex(-1)
      } else {
        setSelectedCommandIndex((prev) => Math.min(prev, filteredCommands.length - 1))
      }
    }, [filteredCommands.length])

    const refineMutation = useMutation({
      mutationFn: () =>
        UtilsService.refinePrompt({
          requestBody: {
            user_input: message,
            has_files_attached: attachedFiles.length > 0,
            agent_id: agentId || null,
            mode: mode,
            is_new_agent: isNewAgent,
          },
        }),
      onSuccess: (data) => {
        if (data.success && data.refined_prompt) {
          setMessage(data.refined_prompt)
        } else if (data.error) {
          showErrorToast(data.error)
        }
      },
      onError: (error: Error) => {
        showErrorToast(error.message || "Failed to refine prompt")
      },
    })

    const deleteMutation = useMutation({
      mutationFn: (fileId: string) => FilesService.deleteFile({ fileId }),
    })

    const uploadMutation = useMutation({
      mutationFn: (file: File) => {
        return FilesService.uploadFile({ formData: { file } })
      },
      onSuccess: (data) => {
        setAttachedFiles(prev => [...prev, data])
      },
      onError: (err: any) => {
        const detail = err?.body?.detail ?? err?.response?.data?.detail
        const message = typeof detail === "string"
          ? detail
          : Array.isArray(detail) && detail.length > 0
            ? detail[0]?.msg
            : err?.message
        showErrorToast(message || "Upload failed")
      },
    })

    const handleSend = () => {
      const trimmedMessage = message.trim()
      if (trimmedMessage || attachedFiles.length > 0) {
        const fileIds = attachedFiles.map(f => f.id)
        onSend(trimmedMessage, fileIds)
        setMessage("")
        setAttachedFiles([])
      }
    }

    const handleStop = () => {
      if (onStop) {
        onStop()
      }
    }

    const handleCommandSelect = (command: SessionCommandPublic) => {
      if (!command.is_available) return
      const fileIds = attachedFiles.map((f) => f.id)
      onSend(command.name, fileIds)
      setMessage("")
      setAttachedFiles([])
      setShowCommandPopup(false)
      setSelectedCommandIndex(-1)
    }

    const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (showCommandPopup && filteredCommands.length > 0) {
        if (e.key === "ArrowDown") {
          e.preventDefault()
          setSelectedCommandIndex((prev) => {
            let next = prev + 1
            // Skip unavailable commands going forward
            while (next < filteredCommands.length && !filteredCommands[next].is_available) {
              next++
            }
            if (next >= filteredCommands.length) {
              // Wrap to first available
              next = filteredCommands.findIndex((c) => c.is_available)
            }
            return next === -1 ? prev : next
          })
          return
        }
        if (e.key === "ArrowUp") {
          e.preventDefault()
          setSelectedCommandIndex((prev) => {
            let next = prev - 1
            // Skip unavailable commands going backward
            while (next >= 0 && !filteredCommands[next].is_available) {
              next--
            }
            if (next < 0) {
              // Wrap to last available
              const entries = filteredCommands.map((c, i) => ({ c, i })).filter((x) => x.c.is_available)
              next = entries.length > 0 ? entries[entries.length - 1].i : prev
            }
            return next
          })
          return
        }
        if (e.key === "Tab") {
          e.preventDefault()
          const targetIndex =
            selectedCommandIndex >= 0
              ? selectedCommandIndex
              : filteredCommands.findIndex((c) => c.is_available)
          if (targetIndex >= 0 && filteredCommands[targetIndex]) {
            setMessage(filteredCommands[targetIndex].name + " ")
          }
          return
        }
        if (e.key === "Enter" && !e.shiftKey) {
          const cmd =
            selectedCommandIndex >= 0 ? filteredCommands[selectedCommandIndex] : null
          if (cmd?.is_available) {
            e.preventDefault()
            const fileIds = attachedFiles.map((f) => f.id)
            onSend(cmd.name, fileIds)
            setMessage("")
            setAttachedFiles([])
            setShowCommandPopup(false)
            setSelectedCommandIndex(-1)
            return
          }
        }
        if (e.key === "Escape") {
          e.preventDefault()
          setShowCommandPopup(false)
          setSelectedCommandIndex(-1)
          return
        }
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault()
        handleSend()
      }
    }

    const handleFileUploaded = (file: FileUploadPublic) => {
      setAttachedFiles(prev => [...prev, file])
    }

    const handleFileRemove = async (fileId: string) => {
      // Optimistic update
      setAttachedFiles(prev => prev.filter(f => f.id !== fileId))
      // Call API to delete
      await deleteMutation.mutateAsync(fileId)
    }

    const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault()
      e.stopPropagation()
      setIsDraggingOver(true)
    }

    const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault()
      e.stopPropagation()
      setIsDraggingOver(false)
    }

    const handleDrop = (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault()
      e.stopPropagation()
      setIsDraggingOver(false)

      const files = Array.from(e.dataTransfer.files)
      files.forEach(file => {
        // Validate file size (100MB)
        if (file.size > 100 * 1024 * 1024) {
          showErrorToast(`File ${file.name} is too large (max 100MB)`)
          return
        }
        uploadMutation.mutate(file)
      })
    }

    return (
      <div className={`border-t ${compact ? "p-3" : "p-4"} bg-background/60 shrink-0 relative`}>
        {showCommandPopup && filteredCommands.length > 0 && (
          <SlashCommandPopup
            commands={filteredCommands}
            selectedIndex={selectedCommandIndex}
            onSelect={handleCommandSelect}
            filter={message}
          />
        )}
        <div className="flex gap-2 items-end max-w-7xl mx-auto">
          {/* Add Button */}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="outline"
                size="icon"
                className={`h-[60px] ${compact ? "w-10" : "w-[60px]"} shrink-0`}
              >
                <Plus className="h-5 w-5" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent>
              <DropdownMenuItem onClick={() => setShowFileModal(true)}>
                <Paperclip className="h-4 w-4 mr-2" />
                Attach File
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>

          {/* Textarea with drag-drop support */}
          <div
            className="relative flex-1 max-h-[60px] group"
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
            onMouseEnter={() => setIsHovering(true)}
            onMouseLeave={() => setIsHovering(false)}
          >
            <Textarea
              ref={ref}
              value={message}
              onChange={(e) => {
                const val = e.target.value
                setMessage(val)
                if (sessionId && val.startsWith("/")) {
                  setShowCommandPopup(true)
                } else {
                  setShowCommandPopup(false)
                  setSelectedCommandIndex(-1)
                }
              }}
              onKeyDown={handleKeyDown}
              placeholder={placeholder}
              className={`min-h-[60px] max-h-[200px] resize-none transition-colors pr-12 ${
                isDraggingOver ? 'border-primary border-2 bg-primary/5' : ''
              }`}
              rows={2}
              disabled={refineMutation.isPending}
              readOnly={refineMutation.isPending}
            />
            {isDraggingOver && (
              <div className="absolute inset-0 flex items-center justify-center bg-primary/10 border-2 border-primary border-dashed rounded-md pointer-events-none">
                <p className="text-sm font-medium text-primary">Drop files to attach</p>
              </div>
            )}
            {/* Refine Prompt Button - appears on hover */}
            {message.trim() && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    onClick={() => refineMutation.mutate()}
                    disabled={refineMutation.isPending}
                    className={`
                      absolute bottom-2 right-2
                      p-1.5 rounded-md
                      transition-all duration-200
                      ${isHovering || refineMutation.isPending ? 'opacity-100' : 'opacity-0'}
                      ${refineMutation.isPending
                        ? 'text-amber-500 cursor-wait'
                        : 'text-muted-foreground hover:text-amber-500 hover:bg-amber-500/10 cursor-pointer'}
                    `}
                  >
                    <Sparkles
                      className={`h-4 w-4 ${refineMutation.isPending ? 'animate-pulse' : ''}`}
                      style={refineMutation.isPending ? {} : undefined}
                    />
                  </button>
                </TooltipTrigger>
                <TooltipContent side="top">
                  <p>Refine prompt with AI</p>
                </TooltipContent>
              </Tooltip>
            )}
          </div>

          {/* Send / Stop Buttons */}
          <div className="flex flex-col gap-1 shrink-0">
            {effectiveIsStreaming && (
              <Button
                onClick={handleStop}
                variant="destructive"
                size="icon"
                className={`h-[28px] ${compact ? "w-10" : "w-[60px]"}`}
                disabled={isInterruptPending}
                title="Stop agent"
              >
                {isInterruptPending ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Square className="h-4 w-4" />
                )}
              </Button>
            )}
            <Button
              onClick={handleSend}
              disabled={!message.trim() && attachedFiles.length === 0}
              size="icon"
              className={`${effectiveIsStreaming ? "h-[28px]" : "h-[60px]"} ${compact ? "w-10" : "w-[60px]"}`}
              title="Send message"
            >
              <Send className="h-5 w-5" />
            </Button>
          </div>
        </div>

        {/* File Upload Modal */}
        {showFileModal && (
          <FileUploadModal
            open={showFileModal}
            onOpenChange={setShowFileModal}
            onFileUploaded={handleFileUploaded}
          />
        )}

        {/* Footer: Show attached files or rotating hints */}
        {attachedFiles.length > 0 ? (
          <div className="mt-2 max-w-7xl mx-auto">
            <div className="flex flex-wrap gap-2">
              {attachedFiles.map(file => (
                <FileBadge
                  key={file.id}
                  file={file}
                  onRemove={() => handleFileRemove(file.id)}
                />
              ))}
            </div>
          </div>
        ) : compact ? null : (
          <RotatingHints
            className="mt-2 max-w-7xl mx-auto"
            onClick={() => setShowGettingStarted(true)}
          />
        )}

        {/* Getting Started Modal */}
        <GettingStartedModal
          open={showGettingStarted}
          onOpenChange={setShowGettingStarted}
        />
      </div>
    )
  }
)
