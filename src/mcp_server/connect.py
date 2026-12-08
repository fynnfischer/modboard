"""Register Modboard's MCP server with Claude Desktop and Claude Code.

Both apps start an MCP server from a command they keep in their own config,
and each keeps it differently:

**Claude Desktop** reads ``claude_desktop_config.json`` at startup, a small
file documented for exactly this. It is edited here directly: backed up,
merged (every other server and setting is kept), and replaced atomically. A
file that is not valid JSON is left alone, since a merge would have to guess.
Desktop only reads it at startup, so it has to be restarted once.

**Claude Code** keeps its servers in ``~/.claude.json`` together with a lot of
its own state, and running sessions write to it. That file is never touched
here; Claude Code's own ``claude mcp`` command makes the change. When the
``claude`` command cannot be found, the caller gets the command to run instead.

Registering again is how a moved or updated Modboard is fixed: the entry is
compared with what this process would write, and an entry pointing elsewhere
is reported as ``outdated``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CORPUS_ROOT, DEFAULT_DB_PATH, FROZEN, PROJECT_ROOT
from ..logs import get_logger

log = get_logger("mcp.connect")

#: The key in an AI app's config, and the name the server announces.
SERVER_NAME = "modboard"

#: Seconds a ``claude mcp`` call may take; it starts a Node process.
CLI_TIMEOUT = 30

#: Where Claude Code's installers put the ``claude`` command, for when the
#: PATH this process inherited does not include it -- an app started from
#: Finder or the Start menu gets a shorter PATH than a terminal.
_CLI_CANDIDATES = (
    "~/.claude/local/claude",
    "~/.local/bin/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    "~/.local/bin/claude.exe",
    "%APPDATA%/npm/claude.cmd",
)


# ----------------------------------------------------------------------
# What to register
# ----------------------------------------------------------------------


def server_entry(
    db_path: str | Path | None = None, corpus_root: str | Path | None = None
) -> dict[str, Any]:
    """The command an AI app runs to start this Modboard's MCP server.

    A packaged build runs itself. From source, the virtualenv's Python runs
    ``app.py`` by absolute path: AI apps start servers with a minimal PATH and
    an arbitrary working directory, so nothing may depend on either. Paths
    that are the defaults are left out, so the entry stays short.
    """
    if FROZEN:
        command, args = sys.executable, ["mcp"]
    else:
        command, args = sys.executable, [str(PROJECT_ROOT / "app.py"), "mcp"]
    if db_path and _resolved(db_path) != _resolved(DEFAULT_DB_PATH):
        args += ["--db", str(_resolved(db_path))]
    if corpus_root and DEFAULT_CORPUS_ROOT and _resolved(corpus_root) != _resolved(DEFAULT_CORPUS_ROOT):
        args += ["--corpus", str(_resolved(corpus_root))]
    return {"command": command, "args": args}


def client_config(entry: dict[str, Any]) -> dict[str, Any]:
    """The ``mcpServers`` block an app's config file takes."""
    return {"mcpServers": {SERVER_NAME: entry}}


def claude_code_command(entry: dict[str, Any], cli: str = "claude") -> list[str]:
    """``claude mcp add`` for this entry, as an argument list."""
    return [cli, "mcp", "add", "--scope", "user", SERVER_NAME, "--", entry["command"], *entry["args"]]


def shell_line(argv: list[str]) -> str:
    """An argument list as one line to paste into a terminal."""
    return " ".join(f'"{a}"' if any(c in a for c in ' "\'') else a for a in argv)


def location_warning() -> str | None:
    """Why the path being registered may not last, if it may not.

    macOS runs an unsigned app from a quarantined folder out of a random
    read-only copy ("App Translocation"); that path is gone after a restart.
    """
    if "/AppTranslocation/" in sys.executable:
        return (
            "macOS is running Modboard from a temporary copy. Move the Modboard "
            "folder out of Downloads (for example to Applications), start it "
            "from there, and connect again."
        )
    return None


def _resolved(path: str | Path) -> Path:
    """A path made absolute, for comparing two spellings of one file."""
    return Path(path).expanduser().resolve()


# ----------------------------------------------------------------------
# Claude Desktop
# ----------------------------------------------------------------------


def desktop_config_path() -> Path | None:
    """Where Claude Desktop reads its MCP servers from, or ``None`` on an OS
    it does not run on."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) / "Claude" / "claude_desktop_config.json" if appdata else None
    return None


def _desktop_installed(config: Path) -> bool:
    """Whether Claude Desktop has ever run here (it creates its folder)."""
    if config.parent.is_dir():
        return True
    return sys.platform == "darwin" and Path("/Applications/Claude.app").exists()


def _read_desktop_config(path: Path) -> dict[str, Any]:
    """The config as a dict; ``{}`` when there is none. Raises ``ValueError``
    when the file exists but is not a JSON object."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("the file is not a JSON object")
    return data


def desktop_status(entry: dict[str, Any]) -> dict[str, Any]:
    """Whether Claude Desktop starts this Modboard.

    ``state`` is ``unsupported``, ``not_installed``, ``unreadable``,
    ``not_connected``, ``outdated`` (registered, but another path) or
    ``connected``.
    """
    path = desktop_config_path()
    if path is None:
        return {"state": "unsupported", "detail": "Claude Desktop does not run on this system."}
    base = {"config_path": str(path)}
    if not _desktop_installed(path):
        return {**base, "state": "not_installed",
                "detail": "Claude Desktop is not installed, or has never been opened."}
    try:
        config = _read_desktop_config(path)
    except (OSError, ValueError) as exc:
        return {**base, "state": "unreadable",
                "detail": f"Its config file could not be read ({exc}). Fix or remove it, then try again."}
    current = (config.get("mcpServers") or {}).get(SERVER_NAME)
    if current is None:
        return {**base, "state": "not_connected", "detail": "Not connected yet."}
    if _same_entry(current, entry):
        return {**base, "state": "connected", "detail": "Connected."}
    return {**base, "state": "outdated",
            "detail": "Connected to a Modboard in another place. Connect again to use this one."}


def connect_desktop(entry: dict[str, Any]) -> dict[str, Any]:
    """Add or update Modboard in Claude Desktop's config. Returns the status.

    The previous file is kept as ``…json.modboard-backup``. The new one is
    written to a temporary file and moved into place, so an interrupted write
    never leaves Claude Desktop with half a config.
    """
    status = desktop_status(entry)
    if status["state"] in {"unsupported", "not_installed", "unreadable"}:
        return {**status, "changed": False}
    path = Path(status["config_path"])
    config = _read_desktop_config(path)
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if _same_entry(servers.get(SERVER_NAME), entry):
        return {**status, "changed": False}

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".modboard-backup"))
    config["mcpServers"] = {**servers, SERVER_NAME: entry}
    temporary = path.with_name(path.name + ".modboard-tmp")
    temporary.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    log.info("registered with Claude Desktop in %s: %s", path, entry)
    return {**desktop_status(entry), "changed": True,
            "detail": "Connected. Quit and reopen Claude Desktop to finish."}


def _same_entry(current: Any, entry: dict[str, Any]) -> bool:
    """Whether a registered entry starts the same server as ``entry``."""
    return (
        isinstance(current, dict)
        and current.get("command") == entry["command"]
        and list(current.get("args") or []) == list(entry["args"])
    )


# ----------------------------------------------------------------------
# Claude Code
# ----------------------------------------------------------------------


def find_claude_cli() -> str | None:
    """The ``claude`` command, from PATH or where its installers put it."""
    found = shutil.which("claude")
    if found:
        return found
    for candidate in _CLI_CANDIDATES:
        path = Path(os.path.expandvars(candidate)).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a ``claude`` subcommand without a window and with a time limit."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=CLI_TIMEOUT,
        stdin=subprocess.DEVNULL, creationflags=flags,
    )


def code_status(entry: dict[str, Any]) -> dict[str, Any]:
    """Whether Claude Code starts this Modboard.

    ``state`` is ``not_found`` (no ``claude`` command), ``error``,
    ``not_connected``, ``outdated`` or ``connected``. ``command`` is always
    the line to run by hand.
    """
    cli = find_claude_cli()
    base = {"command": shell_line(claude_code_command(entry))}
    if cli is None:
        return {**base, "state": "not_found",
                "detail": "The claude command was not found. If Claude Code is "
                          "installed, run the command below in a terminal."}
    base["cli"] = cli
    try:
        result = _run([cli, "mcp", "get", SERVER_NAME])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**base, "state": "error", "detail": f"Running claude failed: {exc}"}
    if result.returncode != 0:
        return {**base, "state": "not_connected", "detail": "Not connected yet."}
    listed = result.stdout
    if entry["command"] in listed and all(arg in listed for arg in entry["args"]):
        return {**base, "state": "connected", "detail": "Connected."}
    return {**base, "state": "outdated",
            "detail": "Connected to a Modboard in another place. Connect again to use this one."}


def connect_code(entry: dict[str, Any]) -> dict[str, Any]:
    """Add or update Modboard in Claude Code, through its own CLI."""
    status = code_status(entry)
    if status["state"] in {"not_found", "error", "connected"}:
        return {**status, "changed": False}
    cli = status["cli"]
    if status["state"] == "outdated":
        # Registered elsewhere: remove it from every scope it may be in, so
        # the user-scope entry added next is the one Claude Code uses.
        for scope in ("user", "local", "project"):
            try:
                _run([cli, "mcp", "remove", SERVER_NAME, "--scope", scope])
            except (OSError, subprocess.TimeoutExpired):
                pass
    try:
        result = _run(claude_code_command(entry, cli))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**status, "state": "error", "changed": False,
                "detail": f"Running claude failed: {exc}"}
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip().splitlines()
        return {**status, "state": "error", "changed": False,
                "detail": "claude mcp add failed: " + (message[-1] if message else f"exit {result.returncode}")}
    log.info("registered with Claude Code via %s: %s", cli, entry)
    return {**code_status(entry), "changed": True,
            "detail": "Connected. New Claude Code sessions can use Modboard; "
                      "restart a running one or check /mcp."}


# ----------------------------------------------------------------------
# Both
# ----------------------------------------------------------------------


def status(db_path: str | Path | None = None) -> dict[str, Any]:
    """Both apps' status, plus what to paste anywhere else."""
    entry = server_entry(db_path)
    return {
        "desktop": desktop_status(entry),
        "code": code_status(entry),
        "config": client_config(entry),
        "warning": location_warning(),
    }


def connect(targets: list[str], db_path: str | Path | None = None) -> dict[str, Any]:
    """Connect the named apps (``desktop``, ``code``); report both afterwards."""
    entry = server_entry(db_path)
    if "desktop" in targets:
        try:
            desktop = connect_desktop(entry)
        except OSError as exc:
            log.exception("writing Claude Desktop's config failed")
            desktop = {**desktop_status(entry), "state": "error", "changed": False,
                       "detail": f"Could not write its config: {exc}"}
    else:
        desktop = desktop_status(entry)
    return {
        "desktop": desktop,
        "code": connect_code(entry) if "code" in targets else code_status(entry),
        "config": client_config(entry),
        "warning": location_warning(),
    }
