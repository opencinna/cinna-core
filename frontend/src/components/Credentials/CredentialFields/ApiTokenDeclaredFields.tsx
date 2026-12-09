import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

import type { ApiTokenDeclaredField, ApiTokenParam } from "./apiTokenParams"

interface ApiTokenDeclaredFieldsProps {
  declared: ApiTokenDeclaredField[]
  params: ApiTokenParam[]
  boundIndexes: Map<string, number>
  onParamsChange: (next: ApiTokenParam[]) => void
}

/**
 * The fields a plugin's credential slot declared (stored as
 * `credential_data.declared_fields`), in declaration order, each bound to the
 * `params` entry with its key. No heading: the plugin's labels are the heading.
 */
export function ApiTokenDeclaredFields({
  declared,
  params,
  boundIndexes,
  onParamsChange,
}: ApiTokenDeclaredFieldsProps) {
  if (declared.length === 0) return null

  const setValue = (field: ApiTokenDeclaredField, value: string) => {
    const index = boundIndexes.get(field.key)
    if (index === undefined) return
    onParamsChange(
      params.map((p, i) =>
        i === index ? { ...p, value, secret: field.secret } : p,
      ),
    )
  }

  return (
    <>
      {declared.map((field) => {
        const index = boundIndexes.get(field.key)
        const value = index === undefined ? "" : params[index].value
        const id = `api-token-param-${field.key}`
        return (
          <div key={field.key} className="grid gap-2">
            <Label htmlFor={id}>
              {field.label}
              {field.required && <span className="text-destructive">*</span>}
            </Label>
            <Input
              id={id}
              type={field.secret ? "password" : "text"}
              placeholder={field.placeholder}
              value={value}
              onChange={(e) => setValue(field, e.target.value)}
            />
            {field.description && (
              <p className="text-xs text-muted-foreground break-words">
                {field.description}
              </p>
            )}
          </div>
        )
      })}
    </>
  )
}
