# Copyright (c) 2024 Sergey Parfenyuk

"""SSE transport restart recovery without implicit tool-call replay."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from mcp import types
from typing_extensions import Self

import mcp_proxy.sse_client as sse_module
from mcp_proxy.reconnecting_session import ReconnectingClientSession, SessionObserver
from mcp_proxy.sse_client import _relay_sse_stream


async def test_sse_reconnects_after_transport_exit_without_replaying_call(  # noqa: C901
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed, disconnected SSE owner is replaced for the next explicit call."""
    fail_first = anyio.Event()
    connected: list[int] = []
    closed: list[int] = []
    calls: list[int] = []
    handshake = types.InitializeResult(
        protocolVersion=types.LATEST_PROTOCOL_VERSION,
        capabilities=types.ServerCapabilities(tools=types.ToolsCapability()),
        serverInfo=types.Implementation(name="sse-test", version="1"),
    )

    @asynccontextmanager
    async def fake_sse(**_kwargs: object) -> AsyncIterator[tuple[object, int]]:
        generation = len(connected) + 1
        connected.append(generation)
        incoming_send, incoming_recv = anyio.create_memory_object_stream[object](1)
        async with incoming_send, incoming_recv, anyio.create_task_group() as owners:
            if generation == 1:

                async def disconnect() -> None:
                    await fail_first.wait()
                    raise RuntimeError("SSE stream disconnected")

                owners.start_soon(disconnect)
            try:
                yield incoming_recv, generation
            finally:
                closed.append(generation)

    class FakeClientSession:
        def __init__(self, _read: object, generation: int) -> None:
            self.generation = generation

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> types.InitializeResult:
            return handshake

        async def call_tool(self, _name: str, _arguments: dict[str, object]) -> str:
            calls.append(self.generation)
            if self.generation == 1:
                fail_first.set()
            return "ok"

    @asynccontextmanager
    async def fake_stdio() -> AsyncIterator[tuple[object, object]]:
        yield object(), object()

    class FakeApp:
        def __init__(self, session: ReconnectingClientSession) -> None:
            self.session = session

        def create_initialization_options(self) -> object:
            return object()

        async def run(self, *_args: object) -> None:
            assert await self.session.call_tool("effect", {}) == "ok"
            first = self.session._connection  # noqa: SLF001
            assert first is not None
            await first.finished.wait()

            assert await self.session.call_tool("effect", {}) == "ok"

    async def fake_create_proxy(session: ReconnectingClientSession) -> FakeApp:
        assert isinstance(session, ReconnectingClientSession)
        return FakeApp(session)

    monkeypatch.setattr(sse_module, "sse_client", fake_sse)
    monkeypatch.setattr(sse_module, "ClientSession", FakeClientSession)
    monkeypatch.setattr(sse_module, "stdio_client_lifespan", fake_stdio)
    monkeypatch.setattr(sse_module, "create_proxy_server", fake_create_proxy)

    with anyio.fail_after(5):
        await sse_module.run_sse_client("https://example.invalid/sse")

    assert connected == [1, 2]
    assert calls == [1, 2]
    assert closed == [1, 2]


@pytest.mark.parametrize(
    ("error", "expected_loss"),
    [(httpx.RemoteProtocolError("SSE connection dropped"), True), (ValueError("bad JSON"), False)],
)
async def test_sse_observer_marks_only_transport_errors(
    error: Exception, *, expected_loss: bool
) -> None:
    """Transport errors trigger later recovery; malformed data does not."""
    send, receive = anyio.create_memory_object_stream[object](1)
    forwarded_send, forwarded_receive = anyio.create_memory_object_stream[object](1)
    observer = SessionObserver()
    async with send, receive, forwarded_receive, anyio.create_task_group() as tasks:
        tasks.start_soon(_relay_sse_stream, receive, forwarded_send, observer)
        await send.send(error)
        assert await forwarded_receive.receive() is error
        assert observer.lost.is_set() is expected_loss
        await send.aclose()


async def test_sse_observer_marks_reader_eof_lost() -> None:
    """A cleanly closed upstream SSE reader also invalidates the generation."""
    send, receive = anyio.create_memory_object_stream[object](1)
    forwarded_send, forwarded_receive = anyio.create_memory_object_stream[object](1)
    observer = SessionObserver()
    async with send, receive, forwarded_receive, anyio.create_task_group() as tasks:
        tasks.start_soon(_relay_sse_stream, receive, forwarded_send, observer)
        await send.aclose()
        with pytest.raises(anyio.EndOfStream):
            await forwarded_receive.receive()
        assert observer.lost.is_set()
