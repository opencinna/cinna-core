"""
Per-turn usage metadata shared by every adapter.

Every DONE, ERROR and INTERRUPTED SDKEvent carries the same keys, built here
(plan §5 "E6 — Usage metadata"). A key is always present; ``None`` means the
engine did not report it::

    usage:          {input, output, cache_read, cache_write, reasoning}  (int|None each)
    cost_usd:       float|None
    cost_source:    "reported" | None   ("reported" exactly when cost_usd is not None)
    model:          str|None
    engine:         "claude-code" | "opencode"
    engine_version: str|None
    image_version:  str|None
    duration_ms:    int|None
    num_turns:      int|None

Token counts are uncached input / output / cache read / cache write /
reasoning for the whole turn. The backend forwards these keys into the agent
message's ``message_metadata`` (usage-telemetry reads them there).
"""

from typing import Any, Mapping, Optional

ENGINE_CLAUDE_CODE = "claude-code"
ENGINE_OPENCODE = "opencode"

USAGE_KEYS = ("input", "output", "cache_read", "cache_write", "reasoning")
TURN_METADATA_KEYS = (
    "usage",
    "cost_usd",
    "cost_source",
    "model",
    "engine",
    "engine_version",
    "image_version",
    "duration_ms",
    "num_turns",
)


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def empty_usage() -> dict:
    """A usage dict with every key present and unknown."""
    return {key: None for key in USAGE_KEYS}


def build_turn_metadata(
    *,
    engine: str,
    usage: Optional[Mapping[str, Optional[int]]] = None,
    cost_usd: Optional[float] = None,
    model: Optional[str] = None,
    engine_version: Optional[str] = None,
    image_version: Optional[str] = None,
    duration_ms: Optional[int] = None,
    num_turns: Optional[int] = None,
) -> dict:
    """The §5 metadata block for one terminal event."""
    merged = empty_usage()
    if usage:
        for key in USAGE_KEYS:
            merged[key] = _int_or_none(usage.get(key))
    cost = float(cost_usd) if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) else None
    return {
        "usage": merged,
        "cost_usd": cost,
        "cost_source": "reported" if cost is not None else None,
        "model": model or None,
        "engine": engine,
        "engine_version": engine_version or None,
        "image_version": image_version or None,
        "duration_ms": _int_or_none(duration_ms),
        "num_turns": _int_or_none(num_turns),
    }


# ---------------------------------------------------------------------------
# Engine-specific usage readers
# ---------------------------------------------------------------------------

def usage_from_claude(usage: Optional[Mapping[str, Any]]) -> dict:
    """Claude Code ``ResultMessage.usage`` → §5 usage (reasoning is not split out)."""
    if not isinstance(usage, Mapping):
        return empty_usage()
    return {
        "input": _int_or_none(usage.get("input_tokens")),
        "output": _int_or_none(usage.get("output_tokens")),
        "cache_read": _int_or_none(usage.get("cache_read_input_tokens")),
        "cache_write": _int_or_none(usage.get("cache_creation_input_tokens")),
        "reasoning": None,
    }


def claude_model_from_usage(model_usage: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The ``model_usage`` key with the most output tokens, or ``None``."""
    if not isinstance(model_usage, Mapping) or not model_usage:
        return None
    best_name: Optional[str] = None
    best_output = -1
    for name, entry in model_usage.items():
        output = _int_or_none(entry.get("outputTokens")) if isinstance(entry, Mapping) else None
        output = output if output is not None else 0
        if output > best_output:
            best_name, best_output = name, output
    return best_name


def usage_from_acp(usage: Optional[Mapping[str, Any]]) -> dict:
    """ACP prompt-result ``usage`` (OpenCode 2) → §5 usage.

    OpenCode sends ``inputTokens``/``outputTokens``/``totalTokens`` and
    ``cachedReadTokens``; ``cachedWriteTokens`` and ``thoughtTokens`` only when
    the provider reports them. When the usage object exists, the two cache keys
    default to 0; reasoning stays ``None`` unless reported. No object (a
    mid-stream cancel) → every key ``None``.
    """
    if not isinstance(usage, Mapping):
        return empty_usage()
    cache_read = _int_or_none(usage.get("cachedReadTokens"))
    cache_write = _int_or_none(usage.get("cachedWriteTokens"))
    return {
        "input": _int_or_none(usage.get("inputTokens")),
        "output": _int_or_none(usage.get("outputTokens")),
        "cache_read": cache_read if cache_read is not None else 0,
        "cache_write": cache_write if cache_write is not None else 0,
        "reasoning": _int_or_none(usage.get("thoughtTokens")),
    }


def add_usage(total: Optional[dict], part: Optional[dict]) -> Optional[dict]:
    """Sum two §5 usage dicts key by key (``None`` + n = n; both ``None`` = ``None``).

    Used when one backend turn spans several ACP prompts (the deny re-prompt).
    """
    if total is None:
        return dict(part) if part is not None else None
    if part is None:
        return total
    summed = {}
    for key in USAGE_KEYS:
        a, b = total.get(key), part.get(key)
        summed[key] = None if a is None and b is None else (a or 0) + (b or 0)
    return summed
