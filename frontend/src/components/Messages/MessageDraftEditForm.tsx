import { zodResolver } from "@hookform/resolvers/zod"
import { X } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"

import type { UserMessageDraftPublic } from "@/client"
import { ListRow, ListRowGroup } from "@/components/Common/ListRow"
import {
  UserSelectField,
  type UserSelectValue,
} from "@/components/Common/UserSelectField"
import { Button } from "@/components/ui/button"
import { DialogFooter } from "@/components/ui/dialog"
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { LoadingButton } from "@/components/ui/loading-button"
import { Textarea } from "@/components/ui/textarea"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { formatBytes } from "@/utils/format"
import { ActionErrorAlert } from "./ActionErrorAlert"
import { recipientName } from "./MessageDraftContent"
import { DraftPrivacyNote } from "./MessagePrivacyNote"
import type { DraftActionKind, DraftEdits } from "./messageDraftQueries"
import { BODY_MAX_BYTES, SUMMARY_MAX, TITLE_MAX } from "./messageFormat"

const encoder = new TextEncoder()

// As `UserMessageCreate`: code points for title and summary, bytes for the body.
const schema = z.object({
  recipient: z
    .object({ userId: z.string(), label: z.string() })
    .nullable()
    .refine((value) => value !== null, "Choose who receives this message."),
  title: z
    .string()
    .trim()
    .min(1, "Give the message a title.")
    .refine(
      (v) => [...v].length <= TITLE_MAX,
      `At most ${TITLE_MAX} characters.`,
    ),
  summary: z
    .string()
    .trim()
    .min(1, "Write a short summary.")
    .refine(
      (v) => [...v].length <= SUMMARY_MAX,
      `At most ${SUMMARY_MAX} characters.`,
    ),
  body: z
    .string()
    .refine(
      (v) => encoder.encode(v).length <= BODY_MAX_BYTES,
      "The message is too long.",
    ),
})

type FormValues = z.input<typeof schema>

interface MessageDraftEditFormProps {
  draft: UserMessageDraftPublic
  /** A recipient already picked on the review side, not saved yet. */
  chosen: UserSelectValue | null
  /** The action running on this draft, if any. */
  pending: DraftActionKind | undefined
  errorText: string | null
  /** The To field's id, focused after `recipient_required`. */
  toFieldId: string
  onDirtyChange: (dirty: boolean) => void
  onCancel: () => void
  onSave: (edits: DraftEdits) => void
  onSend: (edits: DraftEdits) => void
}

/** S7 — the whole draft as a form: Save keeps it, Send sends it as edited. */
export function MessageDraftEditForm({
  draft,
  chosen,
  pending,
  errorText,
  toFieldId,
  onDirtyChange,
  onCancel,
  onSave,
  onSend,
}: MessageDraftEditFormProps) {
  const initialRecipient: UserSelectValue | null =
    chosen ??
    (draft.recipient && draft.recipient_state === "resolved"
      ? { userId: draft.recipient.id, label: recipientName(draft.recipient) }
      : null)
  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: {
      recipient: initialRecipient,
      title: draft.title,
      summary: draft.summary,
      body: draft.body,
    },
  })
  const [removed, setRemoved] = useState<string[]>([])
  // The remove button unmounts with its row; focus goes to the row that took
  // its place, or to the Body field once no files are left (R21).
  const filesRef = useRef<HTMLDivElement>(null)
  const [refocusAt, setRefocusAt] = useState<number | null>(null)
  useEffect(() => {
    if (refocusAt === null) return
    setRefocusAt(null)
    const buttons =
      filesRef.current?.querySelectorAll<HTMLButtonElement>(
        "[data-remove-file]",
      )
    const next = buttons?.[Math.min(refocusAt, buttons.length - 1)]
    if (next) next.focus()
    else form.setFocus("body")
  }, [refocusAt, form])
  const files = (draft.files ?? []).filter((f) => !removed.includes(f.id))

  const dirty =
    form.formState.isDirty ||
    removed.length > 0 ||
    (chosen !== null && chosen.userId !== draft.recipient?.id)
  useEffect(() => onDirtyChange(dirty), [dirty, onDirtyChange])

  const busy = pending !== undefined

  const edits = (values: FormValues): DraftEdits => {
    const out: DraftEdits = {}
    const recipientId = values.recipient?.userId
    if (recipientId && recipientId !== draft.recipient?.id) {
      out.recipient_id = recipientId
    }
    if (values.title.trim() !== draft.title) out.title = values.title.trim()
    if (values.summary.trim() !== draft.summary)
      out.summary = values.summary.trim()
    if (values.body !== draft.body) out.body = values.body
    if (removed.length > 0) out.remove_file_ids = removed
    return out
  }

  return (
    <Form {...form}>
      <form
        className="min-w-0 space-y-4"
        onSubmit={form.handleSubmit((values) => onSend(edits(values)))}
      >
        <FormField
          control={form.control}
          name="recipient"
          render={({ field }) => (
            <FormItem>
              <FormLabel htmlFor={toFieldId}>To</FormLabel>
              <UserSelectField
                id={toFieldId}
                value={field.value ?? null}
                onChange={field.onChange}
                placeholder="Choose a person"
                suggestions={draft.candidates}
                disabled={busy}
              />
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="title"
          render={({ field }) => (
            <FormItem>
              <FormLabel>Title</FormLabel>
              <FormControl>
                <Input {...field} maxLength={TITLE_MAX} disabled={busy} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="summary"
          render={({ field }) => (
            <FormItem>
              <FormLabel>Summary</FormLabel>
              <FormControl>
                <Textarea
                  {...field}
                  rows={3}
                  maxLength={SUMMARY_MAX}
                  disabled={busy}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="body"
          render={({ field }) => (
            <FormItem>
              <FormLabel>Body</FormLabel>
              <FormControl>
                <Textarea
                  {...field}
                  rows={8}
                  className="max-h-[40vh] min-h-40 overflow-y-auto"
                  disabled={busy}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        {files.length > 0 && (
          <div ref={filesRef} className="space-y-2">
            <p className="text-sm font-medium">Files ({files.length})</p>
            <ListRowGroup>
              {files.map((file, index) => (
                <ListRow
                  key={file.id}
                  title={<span className="break-all">{file.name}</span>}
                  flags={
                    <span className="text-xs text-muted-foreground">
                      {formatBytes(file.size)}
                    </span>
                  }
                >
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        aria-label={`Remove ${file.name}`}
                        data-remove-file
                        disabled={busy}
                        onClick={() => {
                          setRemoved((current) => [...current, file.id])
                          setRefocusAt(index)
                        }}
                      >
                        <X className="h-3.5 w-3.5" />
                      </Button>
                    </TooltipTrigger>
                    <TooltipContent side="top" className="text-xs">
                      Remove {file.name}
                    </TooltipContent>
                  </Tooltip>
                </ListRow>
              ))}
            </ListRowGroup>
          </div>
        )}

        {errorText && <ActionErrorAlert text={errorText} />}

        <DialogFooter className="flex-col gap-2 md:flex-row md:items-center md:justify-between">
          <DraftPrivacyNote />
          <div className="flex flex-col-reverse gap-2 md:flex-row">
            <Button
              type="button"
              variant="ghost"
              disabled={busy}
              onClick={onCancel}
            >
              Cancel
            </Button>
            <LoadingButton
              type="button"
              variant="outline"
              loading={pending === "save"}
              disabled={busy || !dirty}
              onClick={form.handleSubmit((values) => onSave(edits(values)))}
            >
              {pending === "save" ? "Saving…" : "Save"}
            </LoadingButton>
            <LoadingButton
              type="submit"
              loading={pending === "send"}
              disabled={busy}
            >
              {pending === "send" ? "Sending…" : "Send"}
            </LoadingButton>
          </div>
        </DialogFooter>
      </form>
    </Form>
  )
}
