# Copyright (c) 2024 Sergey Parfenyuk

"""Observe upstream closure through public memory-stream operations."""

import json

import anyio
import pytest
from mcp import types
from mcp.shared.message import SessionMessage

from mcp_proxy.reconnecting_session import SessionObserver
from mcp_proxy.streamablehttp_client import _ObservedInput


@pytest.mark.parametrize("close_reader", [False, True])
async def test_observed_input_marks_eof_and_closed_read_stream_lost(*, close_reader: bool) -> None:
    """Both peer EOF and local read closure invalidate the upstream generation."""
    send, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    observer = SessionObserver()
    async with send, _ObservedInput(read, observer) as observed:
        if close_reader:
            await read.aclose()
        else:
            await send.aclose()
        error = anyio.ClosedResourceError if close_reader else anyio.EndOfStream
        with pytest.raises(error):
            await observed.receive()
        assert observer.lost.is_set()
    with pytest.raises(anyio.ClosedResourceError):
        await read.receive()


async def test_observed_input_preserves_messages_and_ordinary_errors_until_eof() -> None:
    """Forward frames unchanged; a parsing error is not itself transport loss."""
    send, read = anyio.create_memory_object_stream[SessionMessage | Exception](1)
    observer = SessionObserver()
    message = SessionMessage(types.JSONRPCResponse(jsonrpc="2.0", id=1, result={}))
    async with send, _ObservedInput(read, observer) as observed:
        for frame in [message, ValueError("bad frame")]:
            await send.send(frame)
            assert await observed.receive() is frame
            assert not observer.lost.is_set()
        await send.aclose()
        with pytest.raises(anyio.EndOfStream):
            await observed.receive()
        assert observer.lost.is_set()


async def test_initialize_capture_stops_without_a_session_id() -> None:
    """Stateless initialization must not let later results replace its raw snapshot."""
    send, read = anyio.create_memory_object_stream[SessionMessage | Exception](1)
    observer = SessionObserver()
    wire = {
        "protocolVersion": "2025-11-25",
        "serverInfo": {"name": "upstream", "version": "1"},
        "capabilities": {},
        "vendorExtension": {"generation": 1},
    }
    async with send, _ObservedInput(read, observer) as observed:
        await send.send(SessionMessage(types.JSONRPCResponse(jsonrpc="2.0", id=0, result=wire)))
        await observed.receive()
        observer.establish()
        later = {**wire, "vendorExtension": {"generation": 2}}
        await send.send(SessionMessage(types.JSONRPCResponse(jsonrpc="2.0", id=1, result=later)))
        await observed.receive()
        assert observer.handshake == json.dumps(wire, sort_keys=True)
        assert not observer.lost.is_set()
