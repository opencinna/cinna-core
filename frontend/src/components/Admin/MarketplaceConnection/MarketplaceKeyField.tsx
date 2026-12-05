import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useRef, useState } from "react"

import { type SSHKeyPublic, SshKeysService } from "@/client"
import { CopyValueButton } from "@/components/Admin/MarketplacePlugin/PluginFacts"
import { GenerateKeyModal } from "@/components/UserSettings/GenerateKeyModal"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { defaultDeployKeyName, deployKeyPageUrl } from "./connectionValues"

// Sentinels, as in `Agents/DeployKeySelect.tsx`.
const NONE_VALUE = "__none__"
const GENERATE_VALUE = "__generate__"

/** The key list query this form reads; `GenerateKeyModal` refreshes `["sshKeys"]`. */
const SSH_KEYS_KEY = ["ssh-keys"] as const

interface MarketplaceKeyFieldProps {
  id: string
  value: string | null
  onChange: (sshKeyId: string | null) => void
  /** The repository URL, for the prefilled key name and the deploy-key link. */
  repoUrl: string
  /** The key generated in this dialog, if any (owned by the dialog). */
  generatedKey: SSHKeyPublic | null
  onGenerated: (key: SSHKeyPublic) => void
  disabled?: boolean
}

/**
 * S6 — the marketplace's SSH key select with "New key…". The generate modal
 * is a value picker: it returns the key and closes, and the public key, its
 * Copy and the host's deploy-key link show here, under the select, while the
 * generated key is the selected one. No check runs after generating: the key
 * cannot work until it is added to the repository.
 */
export function MarketplaceKeyField({
  id,
  value,
  onChange,
  repoUrl,
  generatedKey,
  onGenerated,
  disabled,
}: MarketplaceKeyFieldProps) {
  const queryClient = useQueryClient()
  const triggerRef = useRef<HTMLButtonElement>(null)
  const [generateOpen, setGenerateOpen] = useState(false)

  const { data: keysData } = useQuery({
    queryKey: SSH_KEYS_KEY,
    queryFn: () => SshKeysService.readSshKeys(),
  })
  const keys = keysData?.data ?? []
  // The new key until the list refetches; a saved key of another admin (the
  // marketplace owner's) is not in this user's list but must still render.
  const extraOptions: { id: string; label: string }[] = []
  if (generatedKey && !keys.some((k) => k.id === generatedKey.id)) {
    extraOptions.push({ id: generatedKey.id, label: generatedKey.name })
  }
  if (
    value &&
    value !== generatedKey?.id &&
    keysData &&
    !keys.some((k) => k.id === value)
  ) {
    extraOptions.push({ id: value, label: "Saved key (owner's)" })
  }

  const handleSelect = (next: string) => {
    // Radix's hidden native <select> reports "" when the value is set to a
    // key whose option has not rendered yet (the key just generated).
    if (next === "") return
    if (next === GENERATE_VALUE) {
      setGenerateOpen(true)
      return
    }
    onChange(next === NONE_VALUE ? null : next)
  }

  const handleGenerated = (key: SSHKeyPublic) => {
    queryClient.invalidateQueries({ queryKey: SSH_KEYS_KEY })
    queryClient.invalidateQueries({ queryKey: ["sshKeys"] })
    onGenerated(key)
    onChange(key.id)
  }

  const closeModal = () => {
    setGenerateOpen(false)
    // Back to the select, not the copy button below it: its tooltip would
    // open on focus.
    setTimeout(() => triggerRef.current?.focus(), 0)
  }

  const showDeployKey = generatedKey !== null && value === generatedKey.id
  const deployKeyPage = showDeployKey ? deployKeyPageUrl(repoUrl) : null

  return (
    <div className="grid gap-2">
      <Label htmlFor={id}>SSH key (for private repos)</Label>
      <Select
        value={value ?? NONE_VALUE}
        onValueChange={handleSelect}
        disabled={disabled}
      >
        <SelectTrigger id={id} ref={triggerRef} className="w-full">
          <SelectValue placeholder="None (public repo)" />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={NONE_VALUE}>None (public repo)</SelectItem>
          {keys.map((key) => (
            <SelectItem key={key.id} value={key.id}>
              {key.name} ({key.fingerprint.substring(0, 16)}…)
            </SelectItem>
          ))}
          {extraOptions.map((option) => (
            <SelectItem key={option.id} value={option.id}>
              {option.label}
            </SelectItem>
          ))}
          <SelectItem value={GENERATE_VALUE}>New key…</SelectItem>
        </SelectContent>
      </Select>

      {showDeployKey && generatedKey && (
        <div className="grid min-w-0 gap-1 rounded-md bg-muted/50 p-3">
          <span className="text-xs text-muted-foreground">Public key</span>
          <div className="min-w-0">
            <CopyValueButton
              value={generatedKey.public_key}
              display={generatedKey.public_key}
              noun="Public key"
            />
          </div>
          {deployKeyPage ? (
            <a
              href={deployKeyPage}
              target="_blank"
              rel="noopener noreferrer"
              className="w-fit text-sm text-primary underline-offset-4 hover:underline"
            >
              Add it as a deploy key on the repository
            </a>
          ) : (
            <p className="text-sm text-muted-foreground">
              Add it to the repository as a read-only deploy key.
            </p>
          )}
        </div>
      )}

      {/* React events bubble through portals: the modal's own form submit
          would otherwise reach the parent form and run its Add / Save. */}
      <div className="contents" onSubmit={(e) => e.stopPropagation()}>
        <GenerateKeyModal
          open={generateOpen}
          onClose={closeModal}
          onGenerated={handleGenerated}
          defaultName={defaultDeployKeyName(repoUrl)}
          closeOnGenerated
        />
      </div>
    </div>
  )
}
