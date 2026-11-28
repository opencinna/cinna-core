# Secret File Credentials

## Purpose

A `file` credential ("Secret file" in the web app) stores one uploaded file, such as a client certificate, a keystore or a config file with secrets, as a credential. The file's bytes are encrypted at rest and are never shown in the web app, never returned by an API read, and never written into `credentials.json`. The platform delivers the file to the agent as a file on disk, and the agent reads it through a helper instead of opening a path by hand.

## Core Concepts

- **One file per credential.** The encrypted blob holds `filename`, `content_base64`, `mime_type`, and the server-computed `size` and `sha256`. A credential created empty is an empty draft (status `incomplete`) until a file is uploaded.
- **Limits.** 1 MiB (1,048,576 decoded bytes) per file, and 10 MiB (10,485,760 decoded bytes) of file content per agent across all its linked `file` credentials. An empty (0-byte) file is refused.
- **File name.** A basename of letters, digits, dots, dashes and underscores, 1 to 128 characters, never `.` or `..`. It is matched with `fullmatch`, so a trailing newline is refused. Agents can find the file by this name.
- **Not to be confused with** the kit's "secret files" (basenames such as `.env` that must never travel in a bundle, `layout.json` / `SECRET_FILE_RULES`). That is a separate namespace; the `secret_files` payload below belongs to this feature.

## User Flows

1. **Create.** Add Credential, group "API & Access", tile "Secret file". The credential is created empty and the user lands on its detail page.
2. **Upload.** The detail page shows a "Secret file" card with a drop zone ("Drop a file here", "Choose file", "Up to 1 MB"). The user picks a file and confirms the file name (a sanitised version of the picked name is suggested).
3. **After upload** the card shows the facts File name, Size, SHA-256 (click to copy) and Media type, with the buttons "Replace file" and "Rename". Beside it sits a "Credential information" card. The Sharing and Share as Template cards appear only once a file is stored. The content is never displayed.
4. **Replace** uploads a new file over the stored one; **Rename** changes only the file name (and media type) and keeps the stored bytes.
5. **Attach** the credential to an agent (agent or environment Credentials tab). A running environment receives the file on the next sync.
6. **Use.** A script in the environment calls `credentials.credential_file_path("<name>")` or `credentials.credential_file_bytes("<name>")` (`from core.cinna_api import credentials`). A kit agent uses `cinna_credentials.credential_file_path(...)` / `credential_file_bytes(...)` (see [Local Agent Kit](../../application/local_agent_kit/local_agent_kit.md)).

## Business Rules

- **Server computes `size` and `sha256`** on every write that carries content; client-sent values are dropped.
- **Update semantics.** A write with `content_base64` is a full replace (validated, recomputed). A write without it is a metadata edit: the stored content is carried forward and only `filename` and `mime_type` may change; any other key is refused. A PUT with an empty or null `credential_data` on a file credential that already has content leaves the file untouched (a plain name or notes edit cannot wipe it).
- **Reads never carry the content.** `GET /credentials/{id}/with-data` strips `content_base64` for `file`.
- **Per-file errors** are HTTP 422 with a bare-string `detail`: `file_too_large`, `invalid_filename`, `invalid_file_content` (not strict base64, or 0 bytes), `invalid_file_credential` (a disallowed key on a metadata edit, or a metadata edit with no stored content). The web app maps each to a sentence.
- **Per-agent total** is HTTP 400 with `detail = {"code": "file_credentials_total_too_large", "message": ...}`. It is raised when attaching the credential to an agent (agent link route, the CLI share-with-agent route) or when replacing a file with a larger one that would take a linked agent over 10 MiB. A shrinking or equal replace is never refused.
- **Installs fall back, they do not fail.** When a bundle install or skill attach would link a file credential over the total, the provisioner falls back to a placeholder instead (see [Credential Sharing](credential_sharing.md)).
- **Template sharing is force-private.** A `file` credential is never shipped in a bundle template; each installer uploads their own file. Only the credential's name and notes travel as setup instructions.
- **Redaction.** `content_base64` is a sensitive field for the README redaction and the whitelist never lets it into `credentials.json`. The env-side output guard does not know file content, so a file an agent prints as plain text is not scrubbed; agents are told never to print or copy it.
- **Cloud only content path.** The content leaves the backend only in the sibling `secret_files` payload of the env sync (and in the Desktop materialize response).

## Where the file lands

- Cloud environment: `workspace/credentials/files/<credential_id>/<filename>` (dir `0700`, file `0600`). `credentials.json` carries `filename`, `mime_type`, `size`, `sha256` and `file_path` (`credentials/files/<id>/<filename>`), and the README lists the entry with the helper calls.
- The env writes the new secret files first, replaces `credentials.json`, and only then sweeps stale files under `credentials/files/`, so a reader never sees a `file_path` whose file is not on disk. The sweep touches only `credentials/files/` and never follows links.
- Cinna Desktop: delivered per credential as `secret_file {filename, content_base64}` beside the entry; Desktop writes it to its own path. See [Desktop Credential Delivery](../../application/desktop_credentials/desktop_credentials.md).

## Readers

- **Env-side** (`core.cinna_api.credentials`): `name` is matched among `file` entries: `service_uri` (the slot) first, then credential id, then `credential_data.filename`. The first rule with any match decides; two usable matches raise an error naming the credential ids. Errors are `CredentialMissing` with reason `not_linked`, `not_configured` or `file_missing`.
- **Kit helper** (`cinna_credentials.py`): with a declared slot it matches the slot's `service_uri`, else its name, else its `filename`, then credential id, then the file's original name. With no declared slot it still tries the credential's display name and type before id and filename. Two usable matches raise `CredentialError` naming the ids.
- **An environment that has not been rebuilt** keeps its old core, which drops `secret_files`; the reader then raises `file_missing`. Rebuild the environment.

## Integration Points

- [Agent Credentials](agent_credentials.md): sync, links, completeness (`filename` and `content_base64` required).
- [Credentials Whitelist](credentials_whitelist.md): the `file` allowed fields.
- [Credential Sharing](credential_sharing.md): force-private templates, install placeholder fallback.
- [Credential Materialization](../../flows/credential_materialization.md): the `secret_files` payload and the reconcile.
- [Desktop Credential Delivery](../../application/desktop_credentials/desktop_credentials.md): `file` is locally compatible.
- [Local Agent Kit](../../application/local_agent_kit/local_agent_kit.md): contract 1.30.0 and the two reader calls.
- [Nginx Setup](../../infrastructure/nginx_setup.md): the 2 MB body limit on the credential write routes.

## Changelog

- Added the `file` credential type (kit contract 1.30.0). The Cinna CLI cannot send file content yet; its share-with-agent note says to upload the file on the credential page.
