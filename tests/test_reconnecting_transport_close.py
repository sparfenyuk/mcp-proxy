# Copyright (c) 2024 Sergey Parfenyuk

"""Regression tests for recovery when upstream transport streams close (#349)."""

import typing as t
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import types
from mcp.client.session import ClientSession

from mcp_proxy.proxy_server import create_proxy_server
from mcp_proxy.reconnecting_session import ReconnectingClientSession, SessionObserver

TWO_CONNECTS = 2

INITIALIZE_RESULT = types.InitializeResult(
    protocolVersion=types.LATEST_PROTOCOL_VERSION,
    capabilities=types.ServerCapabilities(tools=types.ToolsCapability()),
    serverInfo=types.Implementation(name="fake-upstream", version="1.0.0"),
)


class _StreamBackedFakeSession:
    """Fake session backed by real anyio memory streams to simulate post_writer closure."""

    def __init__(self, generation: int) -> None:
        self.generation = generation
        self._write_stream, self.write_receive = anyio.create_memory_object_stream[object](0)
        self.read_send, self._read_stream = anyio.create_memory_object_stream[object](0)
        self.calls: list[str] = []

    async def initialize(self) -> types.InitializeResult:
        return INITIALIZE_RESULT

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, t.Any] | None = None,
        **_kwargs: t.Any,  # noqa: ANN401
    ) -> types.CallToolResult:
        _ = arguments
        self.calls.append(name)
        if self._write_stream._state.open_receive_channels == 0:  # noqa: SLF001
            raise anyio.ClosedResourceError
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"gen-{self.generation}:{name}")],
            isError=False,
        )

    async def subscribe_resource(self, uri: str) -> types.EmptyResult:
        self.calls.append(f"subscribe:{uri}")
        return types.EmptyResult()

    def close_streams(self) -> None:
        self.write_receive.close()
        self.read_send.close()


class _RaisingClosedSession:
    """Fake session without memory streams that raises ClosedResourceError on first call."""

    def __init__(self, generation: int, *, fail_closed: bool = False) -> None:
        self.generation = generation
        self.fail_closed = fail_closed
        self.calls: list[str] = []

    async def initialize(self) -> types.InitializeResult:
        return INITIALIZE_RESULT

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, t.Any] | None = None,
        **_kwargs: t.Any,  # noqa: ANN401
    ) -> types.CallToolResult:
        _ = arguments
        self.calls.append(name)
        if self.fail_closed:
            raise anyio.ClosedResourceError
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"gen-{self.generation}:{name}")],
            isError=False,
        )


@pytest.mark.asyncio
async def test_closed_transport_stream_recovers_before_next_call() -> None:
    """When post_writer closes the write stream, the next tool call opens a new session."""
    sessions: list[_StreamBackedFakeSession] = []

    @asynccontextmanager
    async def connect(_observer: SessionObserver) -> AsyncIterator[ClientSession]:
        sess = _StreamBackedFakeSession(len(sessions) + 1)
        sessions.append(sess)
        try:
            yield t.cast("ClientSession", sess)
        finally:
            sess.close_streams()

    async with ReconnectingClientSession(connect) as proxy:
        first = await proxy.call_tool("echo", {})
        assert first.content[0].text == "gen-1:echo"

        # Simulate mcp 1.x post_writer exiting after a non-2xx ping response POST.
        sessions[0].write_receive.close()

        second = await proxy.call_tool("echo", {})
        assert second.content[0].text == "gen-2:echo"
        assert len(sessions) == TWO_CONNECTS
        assert sessions[0].calls == ["echo"]
        assert sessions[1].calls == ["echo"]


@pytest.mark.asyncio
async def test_mid_call_closed_resource_error_marks_session_lost_for_next_call() -> None:
    """ClosedResourceError during a call is not replayed, but the next call recovers."""
    sessions: list[_RaisingClosedSession] = []

    @asynccontextmanager
    async def connect(_observer: SessionObserver) -> AsyncIterator[ClientSession]:
        gen = len(sessions) + 1
        sess = _RaisingClosedSession(gen, fail_closed=(gen == 1))
        sessions.append(sess)
        yield t.cast("ClientSession", sess)

    async with ReconnectingClientSession(connect) as proxy:
        with pytest.raises(anyio.ClosedResourceError):
            await proxy.call_tool("first", {})

        recovered = await proxy.call_tool("second", {})
        assert recovered.content[0].text == "gen-2:second"
        assert len(sessions) == TWO_CONNECTS
        assert sessions[0].calls == ["first"]
        assert sessions[1].calls == ["second"]


@pytest.mark.asyncio
async def test_closed_transport_stream_refuses_recovery_after_stateful_operation() -> None:
    """Stateful sessions still refuse silent recovery when transport streams close."""
    sessions: list[_StreamBackedFakeSession] = []

    @asynccontextmanager
    async def connect(_observer: SessionObserver) -> AsyncIterator[ClientSession]:
        sess = _StreamBackedFakeSession(len(sessions) + 1)
        sessions.append(sess)
        try:
            yield t.cast("ClientSession", sess)
        finally:
            sess.close_streams()

    async with ReconnectingClientSession(connect) as proxy:
        await proxy.subscribe_resource("file:///a")
        sessions[0].write_receive.close()

        with pytest.raises(RuntimeError, match="Upstream session state was lost"):
            await proxy.call_tool("echo", {})
        assert len(sessions) == 1


@pytest.mark.asyncio
async def test_proxy_call_tool_reports_exception_type_when_message_is_empty() -> None:
    """An exception with empty str() (such as ClosedResourceError) returns non-empty error text."""
    sess = _RaisingClosedSession(1, fail_closed=True)
    server = await create_proxy_server(t.cast("ClientSession", sess))
    handler = server.request_handlers[types.CallToolRequest]
    result = await handler(
        types.CallToolRequest(params=types.CallToolRequestParams(name="echo", arguments={})),
    )
    tool_result = t.cast("types.CallToolResult", result.root)
    assert tool_result.isError is True
    first_content = tool_result.content[0]
    assert isinstance(first_content, types.TextContent)
    assert first_content.text == "ClosedResourceError"
