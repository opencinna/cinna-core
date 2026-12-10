# Scripts catalog — {{NAME}}

**This file is mandatory and must never fall behind reality.** Every time a script
is added, renamed, changed or removed, update the matching entry here in the same
change. An out-of-date catalog makes the agent give wrong instructions.

Run everything from the agent root:

```bash
uv run scripts/<script>.py [args]
```

In the cloud the same scripts run as `python scripts/<script>.py` with the workspace
root as the working directory — which is why no script may use an absolute path.

## Shipped helpers

### `cinna_credentials.py`

Portability shim for credentials. Import it; do not read credential files directly.

```python
from cinna_credentials import require_credential
config = require_credential("email_imap")
```

Reads the platform-injected `credentials/credentials.json` when it exists (cloud),
otherwise assembles the values from `credentials/.env` using the `env_prefix` and
`fields` declared for that slot in `cinna-agent.json` (local). Never prints anything.

### `cinna_repos.py`

The repositories this agent's plugins need, by role. Exits 1 with a sentence for the
user when one isn't ready, and 3 where Cinna provides no repositories.

```bash
uv run scripts/cinna_repos.py require <role>
```

Reads the file named by `CINNA_REPOS_FILE`. Prints the repository as JSON.

### `update_status.py`

Writes `app-data/storage/STATUS.md` atomically with `status`, `summary` and
`timestamp` frontmatter.

```bash
uv run scripts/update_status.py --status ok --summary "All clear"
```

Severity is one of `ok`, `info`, `warning`, `error`. STATUS.md is a public artefact:
never put a secret or a personal identifier in the summary or details.

## Agent scripts

<!-- One subsection per script you add. Keep this template shape: -->

<!--
### `<script_name>.py`

**Purpose**: one line.
**Usage**: `uv run scripts/<script_name>.py --<arg> <value>`
**Reads**: config/settings.json, credential slot `<name>`
**Writes**: `app-data/storage/<file>` (format)
**Output**: what it prints to stdout, in what format.
-->

_No agent scripts yet._

## Conventions

- One step per script. If a script needs a paragraph to explain, split it.
- Every script opens with a docstring: what it does, then a `Usage:` line. Its
  options come from one `argparse.ArgumentParser` (module level or `build_parser()`)
  with literal names and a `help=` on every argument, so Cinna Desktop can show
  them as a form without running the script.
- Scripts take arguments; they do not hardcode values that belong in `config/`.
- Large results are passed between scripts through files in `app-data/storage/`,
  not through stdout.
- Paginated fetching always specifies a deterministic sort order.
- Shared helpers stay at the top level of `scripts/`; a script belonging to exactly
  one skill goes into `skills/<name>/scripts/` and is catalogued here all the same.
