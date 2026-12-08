"""Serve the Modboard dashboard.

    python app.py                  # http://127.0.0.1:8765
    python app.py --port 8000
    python app.py --db other.sqlite
    python app.py mcp              # MCP server over stdio, for an AI app
    python app.py mcp-config       # how to add that server to an AI app

Reads the database the pipeline wrote and serves it. It never syncs on its own:
that is a button on the page, and the run happens in a background thread.

The dashboard opens in the default browser once the server is up;
``--no-browser`` skips that.

``--debug`` turns on Flask's reloader. It is off by default because the
reloader restarts the process, and a restart would abandon a sync mid-run.

Every start opens a new log file under ``logs/``; see :mod:`src.logs`. The
MCP server logs under ``logs/mcp/``: an AI app starts it often, and its
sessions must not push the dashboard's out of the kept window.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import webbrowser

from src import logs
from src.app import create_app
from src.config import DEFAULT_CORPUS_ROOT, DEFAULT_DB_PATH, DEFAULT_SITE, LOG_DIR

#: Subcommands; anything else on the command line is the dashboard's.
MCP_COMMANDS = ("mcp", "mcp-config")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite file to read")
    parser.add_argument("--site", default=DEFAULT_SITE, help="Moodle site a sync talks to")
    parser.add_argument("--host", default="127.0.0.1")
    # Not 5000: macOS 12+ reserves it for the AirPlay Receiver.
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the dashboard in the default browser",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable the reloader. A restart abandons a running sync.",
    )
    parser.add_argument(
        "--log-dir",
        default=str(LOG_DIR),
        help="Directory this session's log file is written to",
    )
    return parser.parse_args(argv)


def parse_mcp_args(argv: list[str]) -> argparse.Namespace:
    """Parse ``mcp`` / ``mcp-config`` and their options."""
    parser = argparse.ArgumentParser(
        prog="modboard " + argv[0],
        description=(
            "Serve Modboard to an AI app over MCP (stdio)" if argv[0] == "mcp"
            else "Print how to add Modboard's MCP server to an AI app"
        ),
    )
    parser.add_argument("command", choices=MCP_COMMANDS)
    parser.add_argument("--db", default=None, help="SQLite file to read")
    parser.add_argument("--corpus", default=None, help="Harvest directory to read")
    parser.add_argument(
        "--log-dir", default=str(LOG_DIR / "mcp"),
        help="Directory this session's log file is written to",
    )
    return parser.parse_args(argv)


def main_mcp(argv: list[str]) -> int:
    """Run the MCP server, or print its client configuration."""
    args = parse_mcp_args(argv)

    if args.command == "mcp-config":
        # Imported on its own: printing a config needs no MCP SDK.
        from src.mcp_server import connect

        entry = connect.server_entry(args.db, args.corpus)
        desktop = connect.desktop_config_path()
        print("Claude Desktop" + (f" -- merge this into {desktop}" if desktop else "") + ",")
        print("then restart Claude Desktop:\n")
        print(json.dumps(connect.client_config(entry), indent=2))
        print("\nClaude Code -- run once:\n")
        print("  " + connect.shell_line(connect.claude_code_command(entry)))
        print("\nOther MCP apps (Cursor, VS Code, ...) take the same command and args.")
        print("The dashboard does both for you: Settings -> Connect to Claude.")
        return 0

    from src.mcp_server import server

    # The terminal handler writes to stderr, which an AI app shows as the
    # server's log; stdout belongs to the protocol.
    logs.configure(
        log_dir=args.log_dir,
        context={"mode": "mcp", "db": args.db or DEFAULT_DB_PATH,
                 "corpus": args.corpus or DEFAULT_CORPUS_ROOT},
    )
    server.run(args.db or DEFAULT_DB_PATH, args.corpus or DEFAULT_CORPUS_ROOT)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Build the app and serve it, or hand over to an MCP subcommand."""
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in MCP_COMMANDS:
        return main_mcp(argv)
    args = parse_args(argv)
    # First thing in the run: everything below it, and every module it
    # imports, logs into this session's file.
    log_path = logs.configure(
        log_dir=args.log_dir,
        context={
            "db": args.db,
            "site": args.site,
            "address": f"http://{args.host}:{args.port}",
            "debug": args.debug,
        },
    )
    log = logs.get_logger("app")

    app = create_app(db_path=args.db, site=args.site)
    store = app.extensions["modboard"]["store"]
    courses = store.courses()
    url = f"http://{_browser_host(args.host)}:{args.port}"
    print(f"Modboard on {url}")
    print(f"  database {store.path} -- {len(courses)} course(s)")
    if log_path:
        print(f"  logging to {log_path}")
    if not courses:
        print("  empty: the page will offer to run a sync")
    print("  close this window or press Ctrl+C to stop Modboard")
    log.info("serving on http://%s:%s -- %d course(s)", args.host, args.port, len(courses))
    # The reloader runs this function again in a child process; only the
    # first run opens a tab.
    if not args.no_browser and not os.environ.get("WERKZEUG_RUN_MAIN"):
        # Delayed so the server is listening by the time the page loads.
        threading.Timer(1.0, webbrowser.open, [url]).start()
    try:
        app.run(host=args.host, port=args.port, debug=args.debug, use_reloader=args.debug)
    finally:
        log.info("server stopped")
    return 0


def _browser_host(host: str) -> str:
    """The address a browser should use for a server bound to ``host``."""
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


if __name__ == "__main__":
    raise SystemExit(main())
