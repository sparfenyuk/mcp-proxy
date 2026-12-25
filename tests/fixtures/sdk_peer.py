"""Run an isolated SDK generation as a real server or client process."""

# Imports differ between isolated SDK generations; stdout is the test receipt.
# ruff: noqa: PLC0415, T201

import asyncio
import sys
from contextlib import AsyncExitStack
from importlib.metadata import version

V2 = version("mcp").startswith("2.")


def serve(transport: str, port: int) -> None:
    """Run the selected generation as a real local MCP server."""
    if V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer("isolated-v2")
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("isolated-v1", host="127.0.0.1", port=port)

    @server.tool()
    def echo(message: str) -> str:
        """Return the supplied message."""
        return message

    if V2 and transport != "stdio":
        server.run(transport=transport, host="127.0.0.1", port=port)
    else:
        server.run(transport=transport)


async def check(transport: str, target: str) -> None:
    """Assert initialization, listing and call results in the isolated process."""
    from mcp.client.session import ClientSession

    async with AsyncExitStack() as stack:
        if transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            streams = await stack.enter_async_context(
                stdio_client(
                    StdioServerParameters(
                        command=sys.argv[4],
                        args=sys.argv[5:],
                    )
                )
            )
        elif transport == "sse":
            from mcp.client.sse import sse_client

            streams = await stack.enter_async_context(sse_client(target))
        elif V2:
            from mcp.client.streamable_http import streamable_http_client

            streams = await stack.enter_async_context(streamable_http_client(target))
        else:
            from mcp.client.streamable_http import streamablehttp_client

            streams = await stack.enter_async_context(streamablehttp_client(target))
        session = await stack.enter_async_context(ClientSession(*streams[:2]))
        result = await session.initialize()
        assert result.capabilities.tools is not None
        assert [tool.name for tool in (await session.list_tools()).tools] == ["echo"]
        result = await session.call_tool("echo", {"message": "isolated café ☕"})
        assert not (result.is_error if V2 else result.isError)
        assert result.content[0].text == "isolated café ☕"
        print("initialize-list-call-ok", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve(sys.argv[2], int(sys.argv[3]))
    else:
        asyncio.run(check(sys.argv[2], sys.argv[3]))
