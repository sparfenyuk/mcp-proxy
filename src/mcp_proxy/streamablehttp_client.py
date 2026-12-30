# Copyright (c) 2024 Sergey Parfenyuk

"""Expose a remote Streamable HTTP server over local MCP stdio."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import anyio
import httpx2
from anyio.abc import ObjectReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage

from .httpx_client import custom_httpx_client
from .proxy_server import ElicitationRouter, create_proxy_server
from .reconnecting_session import ReconnectingClientSession, SessionObserver
from .stdio import stdio_client_lifespan

logger = logging.getLogger(__name__)

# Only session termination receives this bound. Normal tool calls and
# long-lived GET streams retain the SDK's configured request/read timeouts.
SESSION_TERMINATION_TIMEOUT_SECONDS = 5.0
_SESSION_TERMINATION_DEADLINE_EXTENSION = "mcp_proxy.session_termination_deadline"


class _SessionTerminationAsyncClient(httpx2.AsyncClient):
    """Bound the reverse-client session DELETE through response-body reading."""

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401
        if request.method.upper() != "DELETE":
            return await super().send(request, **kwargs)

        deadline = request.extensions.get(_SESSION_TERMINATION_DEADLINE_EXTENSION)
        if deadline is None:
            deadline = anyio.current_time() + SESSION_TERMINATION_TIMEOUT_SECONDS
            request.extensions[_SESSION_TERMINATION_DEADLINE_EXTENSION] = deadline
        response: httpx2.Response | None = None
        try:
            with anyio.fail_after(max(0.0, deadline - anyio.current_time())) as timeout_scope:
                response = await super().send(request, **kwargs)
                await response.aread()
        except BaseException as exc:
            if response is not None:
                cleanup_grace_seconds = 1
                try:
                    with anyio.move_on_after(
                        cleanup_grace_seconds,
                        shield=True,
                    ) as cleanup_scope:
                        await response.aclose()
                # Cleanup errors must not replace the operation error.
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "Response cleanup failed after reverse-client DELETE cancellation"
                    )
                else:
                    if cleanup_scope.cancel_called:
                        logger.warning("Response cleanup exceeded the reverse-client DELETE grace")
            # httpx2 closes the response on cancellation, so its cleanup error can surface here.
            if timeout_scope.cancel_called and isinstance(exc, Exception):
                raise TimeoutError from None
            raise
        return response


def _termination_bounded_httpx_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    verify_ssl: bool | str | None = None,
) -> httpx2.AsyncClient:
    """Use the shared client configuration with reverse-only DELETE behavior."""
    return custom_httpx_client(
        headers=headers,
        timeout=timeout,
        auth=auth,
        verify_ssl=verify_ssl,
        client_class=_SessionTerminationAsyncClient,
    )


def _session_httpx_client_factory(
    observer: SessionObserver,
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    verify_ssl: bool | str | None = None,
) -> httpx2.AsyncClient:
    """Add one generation observer while retaining the shared client setup."""
    client = _termination_bounded_httpx_client(
        headers=headers,
        timeout=timeout,
        auth=auth,
        verify_ssl=verify_ssl,
    )
    client.event_hooks.setdefault("response", []).append(observer.observe)
    return client


class _ObservedInput(ObjectReceiveStream[SessionMessage | Exception]):
    """Record public upstream closure without another task or SDK introspection."""

    def __init__(
        self,
        stream: MemoryObjectReceiveStream[SessionMessage | Exception],
        observer: SessionObserver,
    ) -> None:
        self.stream = stream
        self.observer = observer

    async def receive(self) -> SessionMessage | Exception:
        try:
            message = await self.stream.receive()
            if isinstance(message, SessionMessage):
                self.observer.observe_message(message.message)
        except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError):
            self.observer.lost.set()
            raise
        else:
            return message

    async def aclose(self) -> None:
        await self.stream.aclose()


async def run_streamablehttp_client(
    url: str,
    headers: dict[str, Any] | None = None,
    auth: httpx2.Auth | None = None,
    verify_ssl: bool | str | None = None,
) -> None:
    """Run the StreamableHTTP client.

    Args:
        url: The URL to connect to.
        headers: Headers for connecting to MCP server.
        auth: Optional authentication for the HTTP client.
        verify_ssl: Control SSL verification. Use False to disable
            or a path to a certificate bundle.
    """
    # stdio stays open for the life of the reverse client, so a remote
    # elicitation can reach the local MCP client during a tool call.
    elicitation_router = ElicitationRouter()

    @asynccontextmanager
    async def connect(observer: SessionObserver) -> AsyncIterator[ClientSession]:
        async with (
            _session_httpx_client_factory(
                observer,
                headers=headers,
                auth=auth,
                verify_ssl=verify_ssl,
            ) as http_client,
            streamable_http_client(
                url,
                http_client=http_client,
                max_sse_event_size=None,
            ) as (read, write),
            ClientSession(
                cast(
                    "MemoryObjectReceiveStream[SessionMessage | Exception]",
                    _ObservedInput(cast("Any", read), observer),
                ),
                write,
                elicitation_callback=elicitation_router,
            ) as session,
        ):
            yield session

    async with (
        stdio_client_lifespan() as (read_stream, write_stream),
        ReconnectingClientSession(connect) as session,
    ):
        app = await create_proxy_server(
            cast("ClientSession", session),
            elicitation_router=elicitation_router,
        )
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )
