import { Lock, LockOpen, Plus, X } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Toggle } from "@/components/ui/toggle"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

import { type ApiTokenParam, MAX_API_TOKEN_PARAMS } from "./apiTokenParams"

interface ApiTokenExtraParamsProps {
  params: ApiTokenParam[]
  boundIndexes: Map<string, number>
  onParamsChange: (next: ApiTokenParam[]) => void
}

/** Where focus goes after the next render: a row's key input, or the Add button. */
type FocusTarget = { kind: "key"; index: number } | { kind: "add" } | null

/**
 * Free-form `params` rows (key, value, secret toggle, remove) — every entry
 * not bound to a declared field, so a declared key never shows twice (C7).
 * Edits go through the form; nothing here saves on its own.
 */
export function ApiTokenExtraParams({
  params,
  boundIndexes,
  onParamsChange,
}: ApiTokenExtraParamsProps) {
  const boundSet = new Set(boundIndexes.values())
  const freeIndexes = params
    .map((_, index) => index)
    .filter((index) => !boundSet.has(index))

  const atLimit = params.length >= MAX_API_TOKEN_PARAMS

  const keyInputs = useRef(new Map<number, HTMLInputElement>())
  const addButton = useRef<HTMLButtonElement>(null)
  const [focusTarget, setFocusTarget] = useState<FocusTarget>(null)

  useEffect(() => {
    if (!focusTarget) return
    if (focusTarget.kind === "key") {
      keyInputs.current.get(focusTarget.index)?.focus()
    } else {
      addButton.current?.focus()
    }
    setFocusTarget(null)
  }, [focusTarget])

  const update = (index: number, patch: Partial<ApiTokenParam>) => {
    onParamsChange(params.map((p, i) => (i === index ? { ...p, ...patch } : p)))
  }

  const add = () => {
    onParamsChange([...params, { key: "", value: "", secret: false }])
    setFocusTarget({ kind: "key", index: params.length })
  }

  const remove = (index: number) => {
    onParamsChange(params.filter((_, i) => i !== index))
    // The removed row's button unmounts with it: move focus to the row that
    // takes its place, or to "Add parameter" when it was the last one.
    const next = freeIndexes.find((i) => i > index)
    setFocusTarget(
      next === undefined ? { kind: "add" } : { kind: "key", index: next - 1 },
    )
  }

  return (
    <div className="space-y-3 min-w-0">
      <div>
        <h4 className="text-sm font-medium">Extra parameters</h4>
        <p className="text-xs text-muted-foreground break-words">
          Named values scripts read by key. Use {"{param.<key>}"} in a template
          or username.
        </p>
      </div>

      {freeIndexes.length === 0 ? (
        <p className="text-sm text-muted-foreground">No extra parameters.</p>
      ) : (
        <div className="space-y-2">
          {freeIndexes.map((index) => {
            const param = params[index]
            const secretLabel = param.secret
              ? "Secret: masked, never shipped in templates"
              : "Not secret: click to mark secret"
            return (
              <div key={index} className="flex items-center gap-2">
                <Input
                  ref={(el) => {
                    if (el) keyInputs.current.set(index, el)
                    else keyInputs.current.delete(index)
                  }}
                  aria-label="Parameter key"
                  placeholder="key"
                  className="w-28 shrink-0 font-mono"
                  value={param.key}
                  onChange={(e) => update(index, { key: e.target.value })}
                />
                <Input
                  aria-label={`Value of ${param.key || "parameter"}`}
                  placeholder="value"
                  type={param.secret ? "password" : "text"}
                  className="flex-1 min-w-0"
                  value={param.value}
                  onChange={(e) => update(index, { value: e.target.value })}
                />
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Toggle
                      size="sm"
                      className="h-8 w-8 shrink-0"
                      pressed={param.secret}
                      onPressedChange={(secret) => update(index, { secret })}
                      // Stable name; Radix Toggle announces the state via aria-pressed.
                      aria-label="Secret"
                    >
                      {param.secret ? (
                        <Lock className="h-3.5 w-3.5" />
                      ) : (
                        <LockOpen className="h-3.5 w-3.5" />
                      )}
                    </Toggle>
                  </TooltipTrigger>
                  <TooltipContent>{secretLabel}</TooltipContent>
                </Tooltip>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8 shrink-0"
                      onClick={() => remove(index)}
                      aria-label="Remove parameter"
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>Remove parameter</TooltipContent>
                </Tooltip>
              </div>
            )
          })}
        </div>
      )}

      <div className="space-y-1.5">
        <Button
          ref={addButton}
          type="button"
          variant="outline"
          size="sm"
          onClick={add}
          disabled={atLimit}
        >
          <Plus className="h-4 w-4" />
          Add parameter
        </Button>
        {atLimit && (
          <p className="text-xs text-muted-foreground">
            20 parameters is the limit.
          </p>
        )}
      </div>
    </div>
  )
}
