"""Start the real server over stdio, the way every MCP app does, without signing in."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]


def test_server_starts_over_stdio_with_the_manifest_tools(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "GARMINTOKENS": str(tmp_path / "absent-tokens"),
        "GARMIN_OWL_DB": str(tmp_path / "unused.sqlite"),
    }
    env.pop("GARMIN_OWL_ENABLE_WRITES", None)

    async def check() -> None:
        with anyio.fail_after(30):
            async with Client(
                StdioServerParameters(
                    command=sys.executable,
                    args=["-c", "from garmin_owl.server import main; main()"],
                    env=env,
                )
            ) as client:
                result = await client.list_tools()
                expected = json.loads((ROOT / "manifest.json").read_text())["tools"]
                assert {tool.name for tool in result.tools} == {tool["name"] for tool in expected}
                response = await client.call_tool("get_activity", {"activity_id": "invalid"})
                assert response.is_error

    anyio.run(check)
    assert not (tmp_path / "absent-tokens").exists()
    assert not (tmp_path / "unused.sqlite").exists()
