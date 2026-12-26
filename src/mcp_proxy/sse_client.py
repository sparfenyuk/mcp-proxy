"""Create a local server that proxies requests to a remote server over SSE."""

from functools import partial
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client

from .httpx_client import custom_httpx_client
from .proxy_server import LogForwarder, create_proxy_server
from .stdio import stdio_client_lifespan


async def run_sse_client(
    url: str,
    headers: dict[str, Any] | None = None,
    auth: httpx2.Auth | None = None,
    verify_ssl: bool | str | None = None,
) -> None:
    """Run the SSE client.

    Args:
        url: The URL to connect to.
        headers: Headers for connecting to MCP server.
        auth: Optional authentication for the HTTP client.
        verify_ssl: Control SSL verification. Use False to disable
            or a path to a certificate bundle.
    """
    log_forwarder = LogForwarder()
    async with (
        stdio_client_lifespan() as (read_stream, write_stream),
        sse_client(
            url=url,
            headers=headers,
            auth=auth,
            httpx_client_factory=partial(custom_httpx_client, verify_ssl=verify_ssl),
            max_sse_event_size=None,
        ) as (read, write),
        ClientSession(read, write, logging_callback=log_forwarder) as session,
    ):
        app = await create_proxy_server(session, log_forwarder=log_forwarder)
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )
