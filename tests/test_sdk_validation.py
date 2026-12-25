"""Pin observed SDK v2 validation at the raw stdio boundary."""

import json
import sys

import pytest
from mcp.client import Client
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError

from mcp_proxy.proxy_server import create_proxy_server


@pytest.mark.parametrize("invalid", [False, True])
async def test_unknown_fields_and_invalid_schema_shape(invalid: bool) -> None:
    """Keep _meta, drop unknown fields, and fail the whole list for a malformed tool."""
    tools = [
        {
            "name": "valid",
            "inputSchema": {"type": "object"},
            "vendorExtension": "dropped",
            "_meta": {"vendor": "kept"},
        }
    ]
    if invalid:
        tools.append({"name": "invalid", "inputSchema": "not-an-object"})
    listed = {"tools": tools, "vendorExtension": "dropped", "_meta": {"vendor": "kept"}}
    script = f"""
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {{"protocolVersion": "2025-11-25", "capabilities": {{"tools": {{}}}},
                   "serverInfo": {{"name": "raw", "version": "1"}}}}
    else:
        result = json.loads({json.dumps(listed)!r})
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": result}}), flush=True)
"""
    async with (
        stdio_client(StdioServerParameters(command=sys.executable, args=["-c", script])) as streams,
        ClientSession(*streams) as remote,
    ):
        proxy = await create_proxy_server(remote)
        async with Client(proxy, mode="legacy") as client:
            if invalid:
                with pytest.raises(MCPError, match="Invalid request parameters"):
                    await client.list_tools()
            else:
                result = await client.list_tools()
                wire = result.model_dump(by_alias=True, exclude_none=True)
                assert wire["_meta"] == {"vendor": "kept"}
                assert wire["tools"][0]["_meta"] == {"vendor": "kept"}
                assert "vendorExtension" not in wire
                assert "vendorExtension" not in wire["tools"][0]
