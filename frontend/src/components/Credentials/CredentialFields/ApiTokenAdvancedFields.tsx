import { ChevronDown, ChevronRight } from "lucide-react"
import { type UseFormReturn, useWatch } from "react-hook-form"

import { Button } from "@/components/ui/button"
import {
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"

import { ApiTokenExtraParams } from "./ApiTokenExtraParams"
import type { ApiTokenFormValues, ApiTokenParam } from "./apiTokenParams"

const SCHEMES = [
  { value: "bearer", label: "Bearer" },
  { value: "custom", label: "Custom header" },
  { value: "basic", label: "Basic" },
  { value: "query", label: "Query parameter" },
] as const

interface ApiTokenAdvancedFieldsProps {
  form: UseFormReturn<ApiTokenFormValues>
  open: boolean
  onOpenChange: (open: boolean) => void
  params: ApiTokenParam[]
  boundIndexes: Map<string, number>
  onParamsChange: (next: ApiTokenParam[]) => void
}

/**
 * "Advanced parameters" (C7): how the token is sent and the free-form params.
 * Closed by default; the parent owns `open` (auto-open on mount, a 422 on
 * save). Switching scheme keeps the other schemes' inputs in the form, so
 * switching back restores them; the server keeps and ignores inactive ones.
 */
export function ApiTokenAdvancedFields({
  form,
  open,
  onOpenChange,
  params,
  boundIndexes,
  onParamsChange,
}: ApiTokenAdvancedFieldsProps) {
  const rawScheme = useWatch({
    control: form.control,
    name: "credential_data.api_token_type",
  })
  // Missing (or a legacy value) reads as the default; Bearer is shown.
  const scheme =
    typeof rawScheme === "string" && rawScheme ? rawScheme : "bearer"

  return (
    <div>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="px-0 has-[>svg]:px-0 text-muted-foreground"
        onClick={() => onOpenChange(!open)}
        aria-expanded={open}
      >
        {open ? (
          <ChevronDown className="h-4 w-4" />
        ) : (
          <ChevronRight className="h-4 w-4" />
        )}
        Advanced parameters
      </Button>
      {open && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6 pt-2">
          <div className="space-y-4 min-w-0">
            <FormField
              control={form.control}
              name="credential_data.api_token_type"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>Auth scheme</FormLabel>
                  <Select onValueChange={field.onChange} value={scheme}>
                    <FormControl>
                      <SelectTrigger className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                    </FormControl>
                    <SelectContent>
                      {SCHEMES.map((s) => (
                        <SelectItem key={s.value} value={s.value}>
                          {s.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {scheme === "bearer" && (
                    <p className="text-xs text-muted-foreground">
                      Sent as Authorization: Bearer &lt;token&gt;.
                    </p>
                  )}
                </FormItem>
              )}
            />
            {scheme === "custom" && (
              <SchemeInput
                form={form}
                name="credential_data.api_token_template"
                label="Header template"
                placeholder="Authorization: Bearer {TOKEN}"
                hint="Use {TOKEN} for the token and {param.<key>} for a parameter. Never type the token itself here. This field is not secret: template sharing copies it as written."
              />
            )}
            {scheme === "basic" && (
              <SchemeInput
                form={form}
                name="credential_data.basic_username"
                label="Username"
                placeholder="{param.email} or a fixed username"
                hint="Sent as Authorization: Basic, with this username and the token as the password. Use {param.<key>} to take it from a parameter."
              />
            )}
            {scheme === "query" && (
              <SchemeInput
                form={form}
                name="credential_data.query_param_name"
                label="Query parameter name"
                placeholder="api_key"
                hint="The token is added to every request as ?<name>=<token>."
                mono
              />
            )}
          </div>
          <ApiTokenExtraParams
            params={params}
            boundIndexes={boundIndexes}
            onParamsChange={onParamsChange}
          />
        </div>
      )}
    </div>
  )
}

interface SchemeInputProps {
  form: UseFormReturn<ApiTokenFormValues>
  name:
    | "credential_data.api_token_template"
    | "credential_data.basic_username"
    | "credential_data.query_param_name"
  label: string
  placeholder: string
  hint: string
  mono?: boolean
}

/** The one required input that belongs to the chosen scheme. */
function SchemeInput({
  form,
  name,
  label,
  placeholder,
  hint,
  mono,
}: SchemeInputProps) {
  return (
    <FormField
      control={form.control}
      name={name}
      render={({ field }) => (
        <FormItem>
          <FormLabel>
            {label} <span className="text-destructive">*</span>
          </FormLabel>
          <FormControl>
            <Input
              placeholder={placeholder}
              className={mono ? "font-mono" : undefined}
              name={field.name}
              ref={field.ref}
              onBlur={field.onBlur}
              onChange={field.onChange}
              value={typeof field.value === "string" ? field.value : ""}
            />
          </FormControl>
          <p className="text-xs text-muted-foreground break-words">{hint}</p>
          <FormMessage />
        </FormItem>
      )}
    />
  )
}
