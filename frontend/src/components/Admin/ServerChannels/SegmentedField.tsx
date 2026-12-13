import { useId } from "react"

import { cn } from "@/lib/utils"

/**
 * A radio group that looks like a segmented control.
 *
 * Two or three mutually exclusive values with a sentence of explanation each —
 * a `Select` would hide the explanations behind a click, and the whole point of
 * these controls is that the admin reads what they are choosing between. Laid
 * out as a strip rather than as `ui/radio-group`'s vertical list because the
 * selected value has to be legible against its alternatives at a glance.
 */
export function SegmentedField({
  value,
  onChange,
  options,
  legend,
  disabled = false,
}: {
  value: string
  onChange: (next: string) => void
  options: ReadonlyArray<{
    value: string
    label: string
    description: string
  }>
  /**
   * The group's accessible name.
   *
   * Required, and it cannot come from the sibling `FormLabel`. `FormControl`
   * is a Radix `Slot` that injects `id` / `aria-describedby` / `aria-invalid`
   * into its child element — a plain function component neither accepts nor
   * forwards them, so all three are dropped and `FormLabel`'s `htmlFor` points
   * at an id that exists on nothing. The `<legend>` below is what actually
   * names the radio group to a screen reader.
   */
  legend: string
  /** Disables every radio in the group, e.g. while the owning form saves. */
  disabled?: boolean
}) {
  const active = options.find((o) => o.value === value)
  const name = useId()
  return (
    <div className="space-y-2">
      {/* Real radio inputs, visually replaced by their labels: keyboard
          navigation, form semantics and screen-reader grouping all come for
          free, which a strip of buttons with `role="radio"` only imitates. */}
      <fieldset
        disabled={disabled}
        className="grid gap-1 rounded-lg border bg-muted/40 p-1 disabled:pointer-events-none disabled:opacity-50"
        style={{ gridTemplateColumns: `repeat(${options.length}, 1fr)` }}
      >
        {/* Visually redundant with the FormLabel above it, but that label is
            not programmatically attached to anything — see `legend`. */}
        <legend className="sr-only">{legend}</legend>
        {options.map((option) => {
          const selected = option.value === value
          return (
            <label
              key={option.value}
              className={cn(
                "cursor-pointer rounded-md px-3 py-1.5 text-center text-xs font-medium transition-colors",
                "focus-within:ring-2 focus-within:ring-ring",
                selected
                  ? "bg-background text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <input
                type="radio"
                name={name}
                className="sr-only"
                value={option.value}
                checked={selected}
                onChange={() => onChange(option.value)}
              />
              {option.label}
            </label>
          )
        })}
      </fieldset>
      {/* The chosen option's own sentence, not a generic hint: the difference
          between these values is the only thing worth reading here. */}
      {active && (
        <p className="text-xs text-muted-foreground">{active.description}</p>
      )}
    </div>
  )
}
