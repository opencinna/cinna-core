# API Token Credentials

## Purpose

An `api_token` credential holds one secret token plus the rules for sending it: an auth scheme and, optionally, extra parameters (an account email, a region, a second secret). The platform derives the ready-to-send header or query pair, so agent scripts never assemble auth themselves. Parent feature: [Agent Credentials](agent_credentials.md).

## Auth schemes

| Scheme (`api_token_type`) | Extra input | What the agent receives |
|---|---|---|
| `bearer` (default) | none | header `Authorization: Bearer <token>` |
| `custom` | header template, default `Authorization: Bearer {TOKEN}` | the template rendered and split at its first colon (`Name: value`); no colon means the `Authorization` header |
| `basic` | `basic_username` (literal or `{param.<key>}`) | header `Authorization: Basic base64(username:token)` |
| `query` | `query_param_name` | no header; the token as a URL query parameter of that name |

Templates and the basic username can use `{TOKEN}` and `{param.<key>}`. An absent param renders as an empty string. Inputs that belong to another scheme are kept, so switching schemes back loses nothing. A stored `api_token_type` of `null` (legacy rows) behaves as `custom`; an unknown stored type also derives as `custom`, but a write with an unknown type is rejected.

## Parameters

`params` is a list of `{key, value, secret}` (at most 20; key `^[a-z][a-z0-9_]{0,39}$`, unique; value at most 4096 characters). Scripts read them as `{key: value}`. Secret params are masked in README and prompts and never ship in a published template.

## Declared fields (from a plugin slot)

A marketplace plugin can declare, for an `api_token` slot, an `auth` block and a `fields` list in `.cinna-plugin/plugin.json` (a SKILL.md `credentials:` block cannot carry them: its parser has no nesting, so the keys are ignored there). Each field is `{key, label?, description?, required, secret, default?, placeholder?}`; a secret field cannot have a default; `{param.<key>}` in `auth` must name a declared field. A bad declaration makes the manifest invalid (`cinna_manifest_invalid`).

When an install creates the placeholder credential for such a slot, the placeholder is prefilled: the scheme inputs, one `params` entry per field (with its default), and a server-owned copy of the field list (`declared_fields`) used by the edit form and the completeness check. A custom slot without a template is prefilled with the default template. `declared_fields` is never taken from a client: create drops it, update keeps the stored copy. A declared `secret: true` field is forced secret on every write.

**Existing credentials are not rewritten.** A credential that already existed (including an empty placeholder created before the plugin declared fields) is not given `declared_fields`. A parameter the script needs then surfaces at run time as "credential '<slot>' has no parameter '<key>'. Add it under Advanced parameters."

## Completeness

A credential is `incomplete` while the token is empty, the current scheme's input is empty (template for custom, username for basic, query name for query), or a required declared field has an empty value. A placeholder stays `is_placeholder` until the user saves it complete, so its slot reports `not_configured`.

## Web UI

The credential edit page shows Service URI, the token, and the slot's declared fields (secret ones masked; required ones starred). An **Advanced parameters** disclosure holds the scheme select, the scheme's one input and the free-form parameter rows (add, remove, secret toggle). It opens by itself when the stored data has a non-bearer scheme without declared fields or a parameter that is not declared, and whenever a save returns a 422 (the validation message shows). A row left blank is not sent. In the template-sharing picker the "Parameters" row appears once, and only the current scheme's input is listed; sharing a template blanks secret parameter values and leaves out the inputs of schemes that are not active. On load the form gives every declared field a `params` entry, so opening it is not an edit; a free row typed to a declared key stays a duplicate and the save returns 422 `duplicate param key`.

## Errors

Invalid data returns HTTP 422 `{"detail": "<message>"}` from credential create/update and from the setup-credentials update of an install. Messages name keys, types and parameter names only, never values.

## Related

- [API Token Credentials tech](api_token_credentials_tech.md)
- [Credentials Whitelist](credentials_whitelist.md): which derived keys reach the agent
- [Credential Sharing](credential_sharing.md): template publishing
- [Agent Plugins](../agent_plugins/agent_plugins.md) and [Plugin Marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md): slot declarations
- [Local Agent Kit](../../application/local_agent_kit/local_agent_kit.md): contract 1.39.0, `.env` names, helpers

## Changelog

- Auth schemes `basic` and `query`, extra parameters and plugin-declared fields (kit contract 1.39.0).
