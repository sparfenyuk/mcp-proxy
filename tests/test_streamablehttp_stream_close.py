# Copyright (c) 2024 Sergey Parfenyuk

"""Observe upstream closure through public memory-stream operations."""

import anyio
import pytest
from mcp import types
from mcp.shared.message import SessionMessage

from mcp_proxy.reconnecting_session import SessionObserver
from mcp_proxy.streamablehttp_client import _relay_upstream_stream


@pytest.mark.parametrize("close_reader", [False, True])
async def test_relay_marks_eof_and_closed_read_stream_lost(*, close_reader: bool) -> None:
    """Both peer EOF and local read closure invalidate the upstream generation."""
    upstream_send, upstream_read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    relay_send, relay_read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    observer = SessionObserver()
    async with upstream_send, upstream_read, relay_read:
        if close_reader:
            await upstream_read.aclose()
        else:
            await upstream_send.aclose()
        with anyio.fail_after(1):
            await _relay_upstream_stream(upstream_read, relay_send, observer)
        assert observer.lost.is_set()
        with pytest.raises(anyio.EndOfStream):
            await relay_read.receive()


async def test_relay_preserves_messages_and_ordinary_errors_until_eof() -> None:
    """Forward frames unchanged; a parsing error is not itself transport loss."""
    upstream_send, upstream_read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    relay_send, relay_read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    observer = SessionObserver()
    message = SessionMessage(
        types.JSONRPCMessage(types.JSONRPCResponse(jsonrpc="2.0", id=1, result={}))
    )
    messages = [message, ValueError("bad frame")]
    with anyio.fail_after(1):
        async with upstream_send, upstream_read, relay_read, anyio.create_task_group() as tasks:
            tasks.start_soon(_relay_upstream_stream, upstream_read, relay_send, observer)
            for frame in messages:
                await upstream_send.send(frame)
                assert await relay_read.receive() is frame
                assert not observer.lost.is_set()
            await upstream_send.aclose()
            await observer.lost.wait()
            with pytest.raises(anyio.EndOfStream):
                await relay_read.receive()
