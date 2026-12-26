"""Tests for relaying log messages of a proxied server to the connected client."""

import asyncio
import contextlib
import sys
import typing as t
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server

from mcp_proxy.proxy_server import LogForwarder, create_proxy_server
from tests.in_memory import create_connected_server_and_client_session, lists_tools
from tests.test_mcp_server import _stop_stdio_proxy, _wait_for_proxy_url


async def _run_clients(  # noqa: C901
    *uses: tuple[str, ...],
) -> list[list[types.LoggingLevel]]:
    """Run one client per entry, each making its requests at once, and return their logs."""
    requests = sum(len(use) for use in uses)
    server: Server[t.Any] = Server("logging-server")
    all_running = anyio.Event()
    running = 0

    @lists_tools(server)  # type: ignore[no-untyped-call,misc]
    async def _list_tools() -> list[types.Tool]:
        return [types.Tool(name="work", input_schema={"type": "object"})]

    async def work(ctx: t.Any) -> None:  # noqa: ANN401
        nonlocal running
        running += 1
        if running == requests:
            # Only the last request logs, while all the others are still running.
            await ctx.session.send_log_message("warning", "low disk", "disk")
            await anyio.wait_all_tasks_blocked()
            all_running.set()
        await all_running.wait()

    async def _call_tool(ctx: t.Any, _params: types.CallToolRequestParams) -> types.CallToolResult:  # noqa: ANN401
        await work(ctx)
        return types.CallToolResult(content=[])

    async def _read_resource(
        ctx: t.Any,  # noqa: ANN401
        _params: types.ReadResourceRequestParams,
    ) -> types.ReadResourceResult:
        await work(ctx)
        return types.ReadResourceResult(contents=[])

    async def _list_resources(_ctx: object, _params: object) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[])

    server.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)
    server.add_request_handler("resources/list", types.PaginatedRequestParams, _list_resources)
    server.add_request_handler("resources/read", types.ReadResourceRequestParams, _read_resource)

    received: list[list[types.LoggingLevel]] = [[] for _ in uses]
    forwarder = LogForwarder()
    async with create_connected_server_and_client_session(
        server, logging_callback=forwarder
    ) as upstream:
        proxy = await create_proxy_server(upstream, log_forwarder=forwarder)

        async def run_client(index: int, use: tuple[str, ...]) -> None:
            async def on_log(params: types.LoggingMessageNotificationParams) -> None:
                assert (params.data, params.logger) == ("low disk", "disk")
                received[index].append(params.level)

            async with (
                create_connected_server_and_client_session(
                    proxy, logging_callback=on_log
                ) as client,
                anyio.create_task_group() as calls,
            ):
                for request in use:
                    if request == "tool":
                        calls.start_soon(client.call_tool, "work", {})
                    else:
                        calls.start_soon(client.read_resource, "res://work")

        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                for index, use in enumerate(uses):
                    tasks.start_soon(run_client, index, use)
    return received


@pytest.mark.parametrize("use", [("tool",), ("resource",), ("tool", "tool"), ("tool", "resource")])
async def test_log_message_reaches_the_client(use: tuple[str, ...]) -> None:
    """The client gets the log message, also with several of its own requests in flight."""
    assert await _run_clients(use) == [["warning"]]


@pytest.mark.parametrize("other", ["tool", "resource"])
async def test_log_message_is_not_shown_to_another_client(other: str) -> None:
    """With requests from two clients in flight the owner is unknown, so nobody gets it."""
    assert await _run_clients(("tool",), (other,)) == [[], []]


_LOGGING_BACKEND = """import json,sys
for line in sys.stdin:
    req=json.loads(line)
    method=req.get('method');params=req.get('params',{})
    if method=='initialize':
        result={'protocolVersion':params['protocolVersion'],'capabilities':{'tools':{},'logging':{}},'serverInfo':{'name':'logging-wire','version':'1'}}
    elif method=='tools/list':
        result={'tools':[{'name':'work','inputSchema':{'type':'object'}}]}
    elif method=='tools/call':
        print(json.dumps({'jsonrpc':'2.0','method':'notifications/message','params':{'level':'info','data':'hello'}}),flush=True)
        result={'content':[]}
    else:result={}
    if 'id' in req:print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}),flush=True)
"""


@pytest.mark.parametrize("mode", ["buffered", "stream", "sse"])
async def test_cli_log_message_roundtrip(tmp_path: Path, mode: str) -> None:
    """The message reaches the client over every transport, and stderr stays clean.

    A buffered JSON body cannot carry it, so it arrives on the client's GET stream.
    """
    script = tmp_path / "backend.py"
    script.write_text(_LOGGING_BACKEND)
    argv = [sys.executable, "-m", "mcp_proxy", "--host", "127.0.0.1", "--port", "0"]
    if mode == "stream":
        argv.append("--no-json-response")
    process = await asyncio.create_subprocess_exec(
        *argv,
        "--",
        sys.executable,
        str(script),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output = None
    logged = anyio.Event()

    async def on_log(params: types.LoggingMessageNotificationParams) -> None:
        assert (params.level, params.data) == ("info", "hello")
        logged.set()

    try:
        base, _ = await _wait_for_proxy_url(process)
        assert process.stdout is not None
        output = asyncio.create_task(process.stdout.read())
        async with httpx2.AsyncClient(timeout=10) as http_client:
            transport: t.Any = (
                sse_client(base + "/sse")
                if mode == "sse"
                else streamable_http_client(base + "/mcp/", http_client=http_client)
            )
            async with (
                transport as streams,
                ClientSession(streams[0], streams[1], logging_callback=on_log) as session,
            ):
                await session.initialize()
                with anyio.fail_after(10):
                    # The GET stream opens in the background after initialization.
                    while not logged.is_set():
                        await session.call_tool("work", {})
                        await anyio.sleep(0.05)
    finally:
        await _stop_stdio_proxy(process)
        if output:
            with contextlib.suppress(asyncio.CancelledError):
                assert b"Warning" not in await output
