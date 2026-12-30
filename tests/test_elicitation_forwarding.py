"""Tests for elicitation forwarding through the proxy.

An elicitation from a proxied server is a fresh request on its own session, with no
reference to the tool call that triggered it, so the proxy can only route one while
exactly one tool call is in flight. These cover that rule, the two elicitation modes,
the full path from a proxied server out to the connected client, and the reverse
path from a remote HTTP server to a stdio client.
"""

import asyncio
import contextlib
import os
import shlex
import subprocess
import sys
import typing as t
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx2
import pytest
import uvicorn
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server
from sse_starlette.sse import AppStatus
from starlette.applications import Starlette

from mcp_proxy.mcp_server import create_single_instance_routes
from mcp_proxy.proxy_server import ElicitationRouter, create_proxy_server
from tests.in_memory import create_connected_server_and_client_session, lists_tools
from tests.test_mcp_server import (
    BackgroundServer,
    _isolated_sse_server_lifetime,
    _stop_stdio_proxy,
    _wait_for_proxy_url,
)

FORM_PARAMS = types.ElicitRequestFormParams(
    message="Approve this?",
    requested_schema={"type": "object", "properties": {}},
)


def _fake_context(request_id: int = 7) -> MagicMock:
    ctx = MagicMock()
    ctx.request_id = request_id
    ctx.session = AsyncMock()
    return ctx


async def test_no_call_in_flight_fails_closed() -> None:
    """With nothing in flight there is no client to ask, so this is an error."""
    router = ElicitationRouter()

    result = await router(None, FORM_PARAMS)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR
    assert "expected exactly one" in result.message


async def test_several_calls_in_flight_fail_closed() -> None:
    """Two calls in flight would mean guessing which caller to ask."""
    router = ElicitationRouter()

    with router.track(_fake_context(1)), router.track(_fake_context(2)):
        result = await router(None, FORM_PARAMS)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR


async def test_form_elicitation_is_forwarded() -> None:
    """A form elicitation reaches the client session that made the tool call."""
    router = ElicitationRouter()
    ctx = _fake_context(11)
    answer = types.ElicitResult(action="accept", content={})
    ctx.session.elicit_form.return_value = answer

    with router.track(ctx):
        result = await router(None, FORM_PARAMS)

    assert result is answer
    ctx.session.elicit_form.assert_awaited_once_with(
        message="Approve this?",
        requested_schema={"type": "object", "properties": {}},
        related_request_id="11",
    )


async def test_url_elicitation_is_forwarded() -> None:
    """A URL elicitation uses elicit_url and carries its elicitation id."""
    router = ElicitationRouter()
    ctx = _fake_context(12)
    answer = types.ElicitResult(action="accept", content={})
    ctx.session.elicit_url.return_value = answer

    params = types.ElicitRequestURLParams(
        message="Sign in",
        url="https://example.com/authorize",
        elicitation_id="abc",
    )
    with router.track(ctx):
        result = await router(None, params)

    assert result is answer
    ctx.session.elicit_url.assert_awaited_once_with(
        message="Sign in",
        url="https://example.com/authorize",
        elicitation_id="abc",
        related_request_id="12",
    )


async def test_undeliverable_elicitation_is_an_error_not_a_decline() -> None:
    """A client that cannot be asked is reported as an error, never as a decline.

    A decline means a human said no. Reporting a transport gap that way would let a
    tool that could not ask look exactly like one that was refused.
    """
    router = ElicitationRouter()
    ctx = _fake_context()
    ctx.session.elicit_form.side_effect = RuntimeError("no elicitation capability")

    with router.track(ctx):
        result = await router(None, FORM_PARAMS)

    assert isinstance(result, types.ErrorData)
    assert "could not be delivered" in result.message


async def test_elicitation_times_out_rather_than_hanging() -> None:
    """A client that never answers fails the call instead of pinning it open."""
    router = ElicitationRouter(timeout=0.05)
    ctx = _fake_context()

    async def _never_answers(**_kwargs: object) -> types.ElicitResult:
        await anyio.sleep(5)
        raise AssertionError  # pragma: no cover

    ctx.session.elicit_form = _never_answers

    with router.track(ctx):
        result = await router(None, FORM_PARAMS)

    assert isinstance(result, types.ErrorData)
    assert "timed out" in result.message


async def test_track_releases_the_context_on_failure() -> None:
    """A tool call that raises must not leave its context in flight."""
    router = ElicitationRouter()

    with pytest.raises(RuntimeError), router.track(_fake_context()):
        raise RuntimeError

    result = await router(None, FORM_PARAMS)
    assert isinstance(result, types.ErrorData)
    assert "0 tool calls in flight" in result.message


async def test_elicitation_reaches_the_client_through_the_proxy() -> None:
    """End to end: a proxied server asks, and the connected client answers."""
    backend: Server[t.Any] = Server("backend")

    @lists_tools(backend)  # type: ignore[no-untyped-call,misc]
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="needs_approval",
                description="Asks before acting",
                input_schema={"type": "object", "properties": {}},
            ),
        ]

    async def _call_tool(ctx: t.Any, _params: types.CallToolRequestParams) -> types.CallToolResult:  # noqa: ANN401
        answer = await ctx.session.elicit_form(
            message="Approve this?",
            requested_schema={"type": "object", "properties": {}},
        )
        return types.CallToolResult(content=[types.TextContent(type="text", text=answer.action)])

    backend.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)

    asked: list[str] = []

    async def _client_answers(
        context: object,  # noqa: ARG001
        params: types.ElicitRequestParams,
    ) -> types.ElicitResult:
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={})

    router = ElicitationRouter()
    async with create_connected_server_and_client_session(
        backend,
        elicitation_callback=router,
    ) as remote_session:
        proxy = await create_proxy_server(remote_session, elicitation_router=router)
        async with create_connected_server_and_client_session(
            proxy,
            elicitation_callback=_client_answers,
        ) as proxy_session:
            result = await proxy_session.call_tool("needs_approval", {})

    assert asked == ["Approve this?"]
    assert not result.is_error
    assert isinstance(result.content[0], types.TextContent)
    assert result.content[0].text == "accept"


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_elicitation_timeout_must_be_finite_and_positive(timeout: float) -> None:
    """Invalid deadlines cannot disable the bound on unanswered requests."""
    with pytest.raises(ValueError, match=r"finite.*positive"):
        ElicitationRouter(timeout=timeout)


@pytest.mark.parametrize("value", ["invalid", "nan", "inf", "0", "-1"])
def test_elicitation_environment_timeout_is_validated(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Read and validate the environment when enabling elicitation, not on import."""
    monkeypatch.setenv("MCP_PROXY_ELICITATION_TIMEOUT", value)
    with pytest.raises(ValueError, match=r"finite.*positive|could not convert"):
        ElicitationRouter()


def test_elicitation_environment_timeout_is_read_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit timeout overrides the environment; otherwise use its current value."""
    monkeypatch.setenv("MCP_PROXY_ELICITATION_TIMEOUT", "12.5")
    assert ElicitationRouter()._timeout == 12.5  # noqa: SLF001, PLR2004
    assert ElicitationRouter(timeout=1)._timeout == 1  # noqa: SLF001


def test_invalid_elicitation_environment_does_not_break_buffered_cli() -> None:
    """The default mode never reads the optional elicitation deadline."""
    result = subprocess.run(
        [sys.executable, "-m", "mcp_proxy", "--version"],
        env={**os.environ, "MCP_PROXY_ELICITATION_TIMEOUT": "invalid"},
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


_ELICITATION_BACKEND = """import json,sys
elicitation=False
for line in sys.stdin:
    req=json.loads(line)
    method=req.get('method');params=req.get('params',{})
    if method=='initialize':
        elicitation='elicitation' in params.get('capabilities',{})
        result={'protocolVersion':params['protocolVersion'],'capabilities':{'tools':{}},'serverInfo':{'name':'elicitation-wire','version':'1'}}
    elif method=='tools/list':
        result={'tools':[{'name':'approve','inputSchema':{'type':'object'}}]}
    elif method=='tools/call':
        answer='fallback'
        if elicitation:
            mode=params.get('arguments',{}).get('mode','form')
            prompt={'mode':mode,'message':'Approve this?'}
            if mode=='form':prompt['requestedSchema']={'type':'object','properties':{}}
            else:prompt.update(url='https://example.com/approve',elicitationId='wire')
            print(json.dumps({'jsonrpc':'2.0','id':500,'method':'elicitation/create','params':prompt}),flush=True)
            for response in sys.stdin:
                response=json.loads(response)
                if response.get('id')==500:
                    answer=response.get('result',{}).get('action','error')
                    break
        result={'content':[{'type':'text','text':answer}]}
    else:result={}
    if 'id' in req:print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}),flush=True)
"""


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("mode", ["buffered", "form", "url"])
async def test_cli_elicitation_roundtrip(tmp_path: Path, *, named: bool, mode: str) -> None:
    """Real stdio and HTTP preserve fallback, form and URL elicitation for both routes."""
    script = tmp_path / "backend.py"
    script.write_text(_ELICITATION_BACKEND)
    argv = [sys.executable, "-m", "mcp_proxy", "--host", "127.0.0.1", "--port", "0"]
    if mode != "buffered":
        argv.append("--no-json-response")
    child = [sys.executable, str(script)]
    argv += ["--named-server", "proof", shlex.join(child)] if named else ["--", *child]
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output = None
    asked: list[str] = []

    async def answer(_context: object, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.mode)
        return types.ElicitResult(action="accept", content={})

    try:
        base, _ = await _wait_for_proxy_url(process)
        assert process.stdout is not None
        output = asyncio.create_task(process.stdout.read())
        url = base + ("/servers/proof" if named else "") + "/mcp/"
        async with (
            httpx2.AsyncClient(timeout=10) as client,
            streamable_http_client(url, http_client=client) as streams,
            ClientSession(streams[0], streams[1], elicitation_callback=answer) as session,
        ):
            await session.initialize()
            result = await session.call_tool("approve", {"mode": mode})
        assert not result.is_error
        assert result.content[0].text == ("fallback" if mode == "buffered" else "accept")
        assert asked == ([] if mode == "buffered" else [mode])
    finally:
        if output:
            output.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await output
        await _stop_stdio_proxy(process)


def _elicitation_http_app(backend: Server[t.Any]) -> Starlette:
    """Serve SSE and streaming Streamable HTTP so a mid-call elicitation can return."""
    routes, http_manager = create_single_instance_routes(
        backend,
        stateless_instance=False,
        json_response=False,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> t.AsyncIterator[None]:
        async with http_manager.run():
            yield

    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return app


@pytest.mark.parametrize(("transport", "path"), [("sse", "/sse"), ("streamablehttp", "/mcp")])
async def test_reverse_cli_forwards_elicitation_to_the_stdio_client(
    transport: str,
    path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remote server's elicitation must reach the stdio client of a reverse proxy."""
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)

    backend: Server[t.Any] = Server("reverse-elicit")

    @lists_tools(backend)  # type: ignore[no-untyped-call,misc]
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="approve",
                description="Asks before acting",
                input_schema={"type": "object", "properties": {}},
            ),
        ]

    async def _call_tool(
        ctx: t.Any,  # noqa: ANN401
        _params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        answer = await ctx.session.elicit_form(
            message="Approve this?",
            requested_schema={"type": "object", "properties": {}},
        )
        return types.CallToolResult(content=[types.TextContent(type="text", text=answer.action)])

    backend.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)

    asked: list[str] = []

    async def answer(_context: object, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={})

    server = BackgroundServer(
        uvicorn.Config(_elicitation_http_app(backend), port=0, log_level="error"),
    )
    async with _isolated_sse_server_lifetime(), server.run_in_background():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_proxy", "--transport", transport, server.url + path],
            env={**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
        )
        with anyio.fail_after(20):
            async with (
                stdio_client(params) as streams,
                ClientSession(*streams, elicitation_callback=answer) as session,
            ):
                await session.initialize()
                result = await session.call_tool("approve", {})

    assert asked == ["Approve this?"]
    assert not result.is_error
    assert isinstance(result.content[0], types.TextContent)
    assert result.content[0].text == "accept"
