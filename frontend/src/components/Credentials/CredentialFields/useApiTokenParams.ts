import { useCallback, useMemo } from "react"
import { type UseFormReturn, useWatch } from "react-hook-form"

import {
  type ApiTokenFormValues,
  type ApiTokenParam,
  declaredParamIndexes,
  readDeclaredFields,
  readParams,
} from "./apiTokenParams"

/**
 * The api_token form's `params` array and the declared fields bound to it.
 * `params` is one form value written as a whole (`setValue` with
 * `shouldDirty`), so the route's dirty tracking and Reset cover every row.
 */
export function useApiTokenParams(form: UseFormReturn<ApiTokenFormValues>) {
  const rawParams = useWatch({
    control: form.control,
    name: "credential_data.params",
  })
  const rawDeclared = useWatch({
    control: form.control,
    name: "credential_data.declared_fields",
  })

  const params = useMemo(() => readParams(rawParams), [rawParams])
  const declared = useMemo(() => readDeclaredFields(rawDeclared), [rawDeclared])
  const boundIndexes = useMemo(
    () => declaredParamIndexes(params, declared),
    [params, declared],
  )

  const setParams = useCallback(
    (next: ApiTokenParam[]) => {
      form.setValue("credential_data.params", next, {
        shouldDirty: true,
      })
    },
    [form],
  )

  return { params, declared, boundIndexes, setParams }
}
