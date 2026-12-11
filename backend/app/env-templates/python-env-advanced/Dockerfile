FROM python:3.11-slim

LABEL maintainer="cinna"
LABEL env.name="python-env-advanced"
LABEL env.version="2.2.0"

# Template name and image version for /etc/cinna/image-manifest.json.
# CINNA_IMAGE_VERSION must equal LABEL env.version above.
ARG CINNA_TEMPLATE=python-env-advanced
ARG CINNA_IMAGE_VERSION=2.2.0

ENV PYTHONUNBUFFERED=1

# Install system dependencies.
# `openssh-client` provides `ssh`, `ssh-keyscan`, and `scp` — required by the
# ssh_key credential feature so agents can `git clone git@host:repo` and talk
# to any SSH endpoint using keys materialized into ~/.ssh/.
RUN apt-get update && apt-get install -y \
    curl \
    git \
    openssh-client \
    sqlite3 \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 20.x (required for Claude Code)
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install uv (Python package manager)
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /uvx /bin/

# >>> cinna-pins
# Engine pins. Keep this block byte-identical in all three env Dockerfiles
# (a unit test checks it) and in docs/agents/agent_skills/agent_skills_tech.md.
# The image tag hashes this file, so changing a pin is what rebuilds the
# image; bump LABEL env.version with it and append the new {version, hash}
# to env-templates/image_versions.lock.json. OpenCode follows Cinna Desktop's
# pin (runtimePins.ts) so kit guidance holds on both; core drives it over
# ACP (`opencode acp`). The Claude Code CLI is the one bundled inside
# claude-agent-sdk (the SDK runs `_bundled/claude` before anything on PATH);
# the build fails if that bundle is not exactly CLAUDE_CODE_VERSION.
# GH_VERSION is the GitHub CLI release; its archives' checksums are below.
ARG OPENCODE_VERSION=2.2.5
ARG CLAUDE_CODE_VERSION=2.1.318
ARG CLAUDE_AGENT_SDK_VERSION=0.2.178
ARG GH_VERSION=2.105.0
LABEL cinna.opencode.version="${OPENCODE_VERSION}"
LABEL cinna.claude_code.version="${CLAUDE_CODE_VERSION}"
LABEL cinna.claude_agent_sdk.version="${CLAUDE_AGENT_SDK_VERSION}"
# <<< cinna-pins

# Install OpenCode (npm postinstall selects @opencode/cli-linux-{x64,arm64}).
RUN npm install -g "@opencode/cli@${OPENCODE_VERSION}" \
    && opencode --version | grep -qx "opencode v${OPENCODE_VERSION}"

# Install mutagen-agent (used by cinna-cli live sync — /sync/exec spawns this binary)
ARG MUTAGEN_VERSION=0.18.1
RUN set -eux; \
    arch="$(uname -m)"; \
    case "$arch" in \
      x86_64)           mutarch=linux_amd64 ;; \
      aarch64|arm64)    mutarch=linux_arm64 ;; \
      *) echo "Unsupported arch for mutagen-agent: $arch" >&2; exit 1 ;; \
    esac; \
    tmpdir="$(mktemp -d)"; \
    curl -fsSL -o "$tmpdir/m.tgz" \
      "https://github.com/mutagen-io/mutagen/releases/download/v${MUTAGEN_VERSION}/mutagen_${mutarch}_v${MUTAGEN_VERSION}.tar.gz"; \
    tar -xzf "$tmpdir/m.tgz" -C "$tmpdir" mutagen-agents.tar.gz; \
    tar -xzf "$tmpdir/mutagen-agents.tar.gz" -C "$tmpdir"; \
    mv "$tmpdir/${mutarch}" /usr/local/bin/mutagen-agent; \
    chmod +x /usr/local/bin/mutagen-agent; \
    sha256sum /usr/local/bin/mutagen-agent | awk '{print $1}' > /etc/mutagen-agent.sha256; \
    echo "$MUTAGEN_VERSION" > /etc/mutagen-agent.version; \
    rm -rf "$tmpdir"; \
    /usr/local/bin/mutagen-agent version

# Install the GitHub CLI, not on PATH: core's wrapper (core/bin/gh) runs it.
RUN set -eux; \
    arch="$(uname -m)"; \
    case "$arch" in \
      x86_64)           gharch=linux_amd64; ghsum=79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f ;; \
      aarch64|arm64)    gharch=linux_arm64; ghsum=b1278c75107423d818f1937fd92cafc9e5e9b606631568f68d7fb816f5885a02 ;; \
      *) echo "Unsupported arch for gh: $arch" >&2; exit 1 ;; \
    esac; \
    tmpdir="$(mktemp -d)"; \
    curl -fsSL -o "$tmpdir/gh.tgz" \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_${gharch}.tar.gz"; \
    echo "$ghsum  $tmpdir/gh.tgz" | sha256sum -c -; \
    tar -xzf "$tmpdir/gh.tgz" -C "$tmpdir" --strip-components=1 --no-same-owner; \
    install -D -m 0755 "$tmpdir/bin/gh" /usr/local/lib/cinna/gh; \
    rm -rf "$tmpdir"; \
    /usr/local/lib/cinna/gh --version

# Set working directory
WORKDIR /app

# Place executables in the environment at the front of the path
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#using-the-environment
ENV PATH="/app/.venv/bin:$PATH"

# Compile bytecode
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#compiling-bytecode
ENV UV_COMPILE_BYTECODE=1

# uv Cache
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#caching
ENV UV_LINK_MODE=copy

# Copy project files
COPY pyproject.toml uv.lock* ./

# Install Python dependencies (including claude-agent-sdk)
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project

# The SDK-bundled Claude Code CLI is the pinned CLI; expose it as `claude`.
RUN ln -sf /app/.venv/lib/python3.11/site-packages/claude_agent_sdk/_bundled/claude /usr/local/bin/claude \
    && claude --version | grep -qx "${CLAUDE_CODE_VERSION} (Claude Code)"

ENV PYTHONPATH=/app

# >>> cinna-manifest
# Write /etc/cinna/image-manifest.json from the live binaries and fail the
# build if any pinned one differs from its ARG. Byte-identical in all three
# env Dockerfiles (a unit test checks it).
RUN set -eu; \
    oc="$(opencode --version | sed 's/^opencode v//')"; \
    cc="$(claude --version | awk '{print $1}')"; \
    sdk="$(python -c 'import claude_agent_sdk as s; print(s.__version__)')"; \
    sdk_cli="$(python -c 'from claude_agent_sdk._cli_version import __cli_version__ as v; print(v)')"; \
    mut="$(mutagen-agent version)"; \
    gh="$(/usr/local/lib/cinna/gh --version | awk 'NR==1 {print $3}')"; \
    fail=0; \
    for pair in "opencode:$oc:$OPENCODE_VERSION" "claude_code_cli:$cc:$CLAUDE_CODE_VERSION" \
                "claude_agent_sdk:$sdk:$CLAUDE_AGENT_SDK_VERSION" "sdk_bundled_cli:$sdk_cli:$CLAUDE_CODE_VERSION" \
                "mutagen_agent:$mut:$MUTAGEN_VERSION" "gh:$gh:$GH_VERSION"; do \
      name="${pair%%:*}"; rest="${pair#*:}"; live="${rest%%:*}"; want="${rest#*:}"; \
      if [ "$live" != "$want" ]; then echo "cinna-manifest: $name is '$live', expected '$want'" >&2; fail=1; fi; \
    done; \
    [ "$fail" -eq 0 ]; \
    mkdir -p /etc/cinna; \
    M_OC="$oc" M_CC="$cc" M_SDK="$sdk" M_MUT="$mut" M_GH="$gh" \
    M_NODE="$(node --version | sed 's/^v//')" M_UV="$(uv --version | awk '{print $2}')" \
    python -c 'import json, os, platform; e = os.environ; json.dump({"schema": 1, "template": e["CINNA_TEMPLATE"], "image_version": e["CINNA_IMAGE_VERSION"], "opencode": e["M_OC"], "claude_code_cli": e["M_CC"], "claude_agent_sdk": e["M_SDK"], "python": platform.python_version(), "node": e["M_NODE"], "uv": e["M_UV"], "mutagen_agent": e["M_MUT"], "gh": e["M_GH"]}, open("/etc/cinna/image-manifest.json", "w"), indent=2); print(open("/etc/cinna/image-manifest.json").read())'
# <<< cinna-manifest

# Note: app/workspace/ and app/core/ directories are mounted as volumes at runtime.
# app/core is bind-mounted read-only from the per-env instance directory — it is NOT
# baked into the image. This allows all environments sharing the same template to use
# a single shared image while receiving individual core updates via bind-mount.

# Default port (will be overridden by AGENT_PORT environment variable at runtime)
ENV AGENT_PORT=8000

# No EXPOSE directive - ports are managed dynamically via AGENT_PORT env var
# Communication happens via agent-bridge Docker network, not published ports

# Note: HEALTHCHECK is defined in docker-compose.yml to use runtime AGENT_PORT value

# Start FastAPI server on the port specified by AGENT_PORT
# Using shell form to allow environment variable expansion
CMD fastapi run --host 0.0.0.0 --port ${AGENT_PORT} core/main.py
