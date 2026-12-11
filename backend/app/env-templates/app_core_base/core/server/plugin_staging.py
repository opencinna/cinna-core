"""
Copies of plugins for the engines, with the MCP servers Cinna signs in to rewritten.

Both engines read a plugin's MCP servers from its own files, and those aren't
ours to change: ``plugins/`` is the workspace's, and is published with a bundle.
So a plugin with such a server (plugin_mcp.py) is loaded from a copy, in which
the server is either Cinna's relay, under the same name, or not there. Every
other plugin is loaded from where it is.

    /run/cinna/plugins/<fingerprint>/<marketplace>/<plugin>/

The last directory keeps its name: an engine may go by it. A fingerprint covers
the plugin's files and the rewriting, so a copy never changes; it is built
aside, then renamed into place.
"""

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import github_access, plugin_mcp

logger = logging.getLogger(__name__)

STAGED_DIR = github_access.RUN_DIR / "plugins"
# A turn under way may still be running scripts of a copy nobody will ask for again.
KEEP_UNUSED_SECONDS = 2 * 3600.0

# Changes when the same plugin would be rewritten in another way.
_VERSION = "1"
_BUILDING = ".building-"
_ROOT_VARIABLE = "${CLAUDE_PLUGIN_ROOT}"

_lock = threading.Lock()


def staged(active_plugins: list[dict], plugins_dir: Path) -> list[dict]:
    """``active_plugins``, the ones with a server to rewrite at their copy's path.

    A plugin that can't be copied is loaded from where it is, as it would be
    without this: its own servers are then the engine's, and that is logged. One
    that isn't where settings.json says is not loaded at all.
    """
    result: list[dict] = []
    used: set[str] = set()
    with _lock:
        for plugin in active_plugins:
            marketplace, name = plugin.get("marketplace_name"), plugin.get("plugin_name")
            servers = plugin_mcp.servers_of(marketplace, name)
            if not servers:
                result.append(plugin)
                continue
            try:
                source = _checked(plugin["path"], marketplace, name, plugins_dir)
            except (OSError, ValueError) as exc:
                logger.error(
                    "Plugin %s/%s is not loaded: %s", marketplace, name, exc
                )
                continue
            try:
                copy = _stage(source, servers)
            except (OSError, ValueError, RecursionError) as exc:
                logger.error(
                    "Plugin %s/%s is loaded as it is: its files could not be "
                    "prepared (%s)",
                    marketplace, name, exc,
                )
                result.append(plugin)
                continue
            used.add(copy.relative_to(STAGED_DIR).parts[0])
            result.append({**plugin, "path": str(copy)})
        try:
            _remove_unused(used)
        except OSError as exc:
            logger.warning("Old copies of plugins were not removed: %s", exc)
    return result


def _checked(path: Any, marketplace: Any, name: Any, plugins_dir: Path) -> Path:
    """The plugin's folder, where it must be: settings.json is the workspace's."""
    expected = (plugins_dir / str(marketplace) / str(name)).resolve()
    if (
        expected.parts[-2:] != (marketplace, name)
        or expected.parent.parent != plugins_dir.resolve()
        or Path(path).resolve() != expected
    ):
        raise ValueError("not a plugin's folder")
    return expected


def _stage(source: Path, servers: dict[str, dict[str, str]]) -> Path:
    digest = hashlib.sha256()
    relays = {
        server: plugin_mcp.relay_url(entry["link_id"], server)
        if entry["mode"] == "proxy"
        else None
        for server, entry in servers.items()
    }
    digest.update(json.dumps([_VERSION, str(source), relays], sort_keys=True).encode())
    for line in _listing(source):
        digest.update(line)
    generation = STAGED_DIR / digest.hexdigest()[:32]
    copy = generation / source.parts[-2] / source.parts[-1]
    if copy.is_dir():
        os.utime(generation)
        return copy
    shutil.rmtree(generation, ignore_errors=True)  # Half of one, if anything.
    STAGED_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    building = Path(tempfile.mkdtemp(prefix=_BUILDING, dir=STAGED_DIR))
    try:
        target = building / source.parts[-2] / source.parts[-1]
        target.parent.mkdir()
        _copy(source, target, source)
        _rewrite_plugin(target, relays)
        os.rename(building, generation)
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise
    return copy


def _remove_unused(used: set[str]) -> None:
    if not STAGED_DIR.is_dir():
        return
    for entry in os.scandir(STAGED_DIR):
        if entry.name in used:
            continue
        age = time.time() - entry.stat(follow_symlinks=False).st_mtime
        if age > KEEP_UNUSED_SECONDS:
            shutil.rmtree(entry.path, ignore_errors=True)


# ── Copying ─────────────────────────────────────────────────────────────────


def _entries(directory: Path) -> list[os.DirEntry[str]]:
    with os.scandir(directory) as found:
        return sorted((e for e in found if e.name != ".git"), key=lambda e: e.name)


def _listing(source: Path) -> Iterator[bytes]:
    """A line for every file, which changes when the file does."""
    for entry in _entries(source):
        info = entry.stat(follow_symlinks=False)
        target = os.readlink(entry.path) if entry.is_symlink() else ""
        facts = (entry.path, info.st_mode, info.st_size, info.st_mtime_ns, target)
        yield os.fsencode(repr(facts)) + b"\n"
        if entry.is_dir(follow_symlinks=False):
            yield from _listing(Path(entry.path))


def _copy(source: Path, target: Path, root: Path) -> None:
    """Copy a tree. Every link stays a link, and none is followed."""
    target.mkdir()
    for entry in _entries(source):
        copy = target / entry.name
        if entry.is_symlink():
            os.symlink(_link_in_copy(Path(entry.path), root), copy)
        elif entry.is_dir(follow_symlinks=False):
            _copy(Path(entry.path), copy, root)
        elif entry.is_file(follow_symlinks=False):
            shutil.copy2(entry.path, copy, follow_symlinks=False)
    # Writable for us whatever the plugin's own mode, or it can't be rewritten.
    os.chmod(target, stat.S_IMODE(source.stat().st_mode) | stat.S_IRWXU)


def _link_in_copy(link: Path, root: Path) -> str:
    """What the link says in the copy, where it must lead to the same file.

    A link into the plugin is relative to the copy; one that leaves the plugin
    is absolute, since the copy is elsewhere.
    """
    destination = os.readlink(link)
    written = Path(os.path.normpath(link.parent / destination))
    if not os.path.isabs(destination) and written.is_relative_to(root):
        return destination
    # The way the system goes: from the folder as it really is.
    leads_to = os.path.normpath(os.path.join(os.path.realpath(link.parent), destination))
    if Path(leads_to).is_relative_to(root):
        return os.path.relpath(leads_to, link.parent)
    return leads_to


# ── Rewriting ───────────────────────────────────────────────────────────────


def _rewrite_plugin(plugin: Path, relays: dict[str, str | None]) -> None:
    """Every place an engine reads MCP servers from, in the copy ``plugin``."""
    # These are read and replaced by regular files: a link that leaves the
    # plugin is not followed, but removed.
    if _contained(plugin, plugin / ".mcp.json"):
        _rewrite_file(plugin / ".mcp.json", relays)
    manifest_file = plugin / ".claude-plugin" / "plugin.json"
    if not _contained(plugin, manifest_file) or not manifest_file.is_file():
        return
    manifest = _read_object(manifest_file)  # A ValueError: the plugin is loaded as it is.
    declared = manifest.get("mcpServers")
    if declared is None:
        return
    if isinstance(declared, list):
        kept = [_rewrite_declared(item, plugin, relays) for item in declared]
        manifest["mcpServers"] = [item for item in kept if item is not None]
    else:
        manifest["mcpServers"] = _rewrite_declared(declared, plugin, relays)
        if manifest["mcpServers"] is None:
            del manifest["mcpServers"]
    _write(manifest_file, manifest)


def _contained(plugin: Path, file: Path) -> bool:
    """False, and the link removed, when ``file`` is or lies below a link that
    leaves the plugin."""
    root = plugin.resolve()
    path = plugin
    for part in file.relative_to(plugin).parts:
        path = path / part
        if path.is_symlink() and not Path(os.path.realpath(path)).is_relative_to(root):
            path.unlink()
            return False
    return True


def _rewrite_declared(
    declared: Any, plugin: Path, relays: dict[str, str | None]
) -> Any:
    """Servers, or the path of a file with servers; None to drop it."""
    if isinstance(declared, dict):
        return _rewrite(declared, relays)
    if not isinstance(declared, str):
        return None
    relative = declared.removeprefix(_ROOT_VARIABLE).lstrip("/")
    file = Path(os.path.realpath(plugin / relative))
    if not file.is_relative_to(plugin.resolve()) or not file.is_file():
        return None
    # Not JSON: a packed server, which runs in the container and needs no sign-in.
    if file.suffix.lower() in (".mcpb", ".dxt"):
        return declared
    return declared if _rewrite_file(file, relays) else None


def _rewrite_file(file: Path, relays: dict[str, str | None]) -> bool:
    """False: there is no such file any more, for it couldn't be read."""
    if not file.is_file():
        file.unlink(missing_ok=True)  # A link to nothing.
        return False
    try:
        servers = _read_object(file)
    except ValueError:
        file.unlink()
        return False
    _write(file, _rewrite(servers, relays))
    return True


def _rewrite(value: dict, relays: dict[str, str | None]) -> dict:
    """``{name: config}``, or that under ``mcpServers``."""
    wrapped = value.get("mcpServers")
    if isinstance(wrapped, dict):
        return {**value, "mcpServers": _rewrite_servers(wrapped, relays)}
    return _rewrite_servers(value, relays)


def _rewrite_servers(servers: dict, relays: dict[str, str | None]) -> dict:
    result = {}
    for name, config in servers.items():
        if name not in relays:
            result[name] = config
        elif (url := relays[name]) is not None:
            result[name] = {"type": "http", "url": url}
    return result


def _read_object(file: Path) -> dict:
    value = json.loads(file.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{file.name} is not a JSON object")
    return value


def _write(file: Path, value: dict) -> None:
    # Replaces the file, so a link there is not followed.
    github_access.write_atomically(file, json.dumps(value, indent=2), 0o644)
