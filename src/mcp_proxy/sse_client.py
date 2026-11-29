"""Create a local server that proxies requests to a remote server over SSE."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from typing import Any, cast

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.shared.message import SessionMessage

from .httpx_client import custom_httpx_client
from .proxy_server import create_proxy_server
from .reconnecting_session import ReconnectingClientSession, SessionObserver
from .stdio import stdio_client_lifespan


async def _relay_sse_stream(
    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception],
    write_stream: MemoryObjectSendStream[SessionMessage | Exception],
    observer: SessionObserver,
) -> None:
    """Forward SDK SSE frames, observing transport failure without consuming calls twice."""
    try:
        async with write_stream:
            async for message in read_stream:
                if isinstance(message, httpx.TransportError):
                    observer.lost.set()
                await write_stream.send(message)
    finally:
        observer.lost.set()


async def run_sse_client(
    url: str,
    headers: dict[str, Any] | None = None,
    auth: httpx.Auth | None = None,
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

    @asynccontextmanager
    async def connect(observer: SessionObserver) -> AsyncIterator[ClientSession]:
        # SSE's SDK reader may send an exception and close its message stream
        # while its outer connection context remains open.
        async with (
            sse_client(
                url=url,
                headers=headers,
                auth=auth,
                httpx_client_factory=partial(custom_httpx_client, verify_ssl=verify_ssl),
            ) as streams,
            anyio.create_task_group() as relay_tasks,
        ):
            relay_send, relay_receive = anyio.create_memory_object_stream[
                SessionMessage | Exception
            ](0)
            relay_tasks.start_soon(_relay_sse_stream, streams[0], relay_send, observer)
            async with ClientSession(relay_receive, streams[1]) as session:
                try:
                    yield session
                finally:
                    relay_tasks.cancel_scope.cancel()
                    await relay_receive.aclose()

    async with (
        stdio_client_lifespan() as (read_stream, write_stream),
        ReconnectingClientSession(connect) as session,
    ):
        app = await create_proxy_server(cast("ClientSession", session))
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )
