"""Small stdio MCP client used by local GameSight integration tests."""
from __future__ import annotations
import asyncio
import sys
from typing import Any
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def call_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
    params = StdioServerParameters(command=sys.executable, args=["-m", "gamesight.mcp_server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool(name, arguments or {})

def call(name: str, arguments: dict[str, Any] | None = None) -> Any:
    return asyncio.run(call_tool(name, arguments))
