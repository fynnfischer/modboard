"""Start a built Modboard's MCP server the way an AI app does and list its tools.

The release build runs this on every platform. A bundle whose libraries are
missing or clash still builds, but its MCP server dies on start; this makes
that fail the build instead of reaching a user's Claude. It runs against an
empty temporary database, so it needs no synced data.

    uv run python .github/scripts/mcp_smoke.py dist/modboard
"""

import sys
import tempfile
from pathlib import Path

import anyio
from mcp.client import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def tools_of(exe: str, data: Path) -> list[str]:
    params = StdioServerParameters(
        command=exe,
        args=["mcp", "--db", str(data / "moodle.sqlite"), "--corpus", str(data / "corpus"),
              "--log-dir", str(data / "logs")],
    )
    with anyio.fail_after(120):  # a one-file bundle unpacks itself first
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return [tool.name for tool in (await session.list_tools()).tools]


def main() -> None:
    exe = str(Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory() as tmp:
        tools = anyio.run(tools_of, exe, Path(tmp))
    if not tools:
        sys.exit("MCP server started but offers no tools")
    print(f"MCP server ok: {len(tools)} tools ({', '.join(tools)})")


if __name__ == "__main__":
    main()
