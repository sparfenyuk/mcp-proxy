"""Tests for elicitation forwarding through the proxy.

An elicitation from a proxied server is a fresh request on its own session, with no
reference to the tool call that triggered it, so the proxy can only route one while
exactly one tool call is in flight. These cover that rule, the two elicitation modes,
and the full path from a proxied server out to the connected client.
"""

import typing as t
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from mcp import types
from mcp.server import Server
from mcp.shared.memory import create_connected_server_and_client_session

from mcp_proxy.proxy_server import ElicitationRouter, create_proxy_server

FORM_PARAMS = types.ElicitRequestFormParams(
    message="Approve this?",
    requestedSchema={"type": "object", "properties": {}},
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
        requestedSchema={"type": "object", "properties": {}},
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
        elicitationId="abc",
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

    @backend.list_tools()  # type: ignore[no-untyped-call,misc]
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="needs_approval",
                description="Asks before acting",
                inputSchema={"type": "object", "properties": {}},
            ),
        ]

    @backend.call_tool()  # type: ignore[misc]
    async def _call_tool(_name: str, _arguments: dict[str, t.Any]) -> list[types.ContentBlock]:
        answer = await backend.request_context.session.elicit_form(
            message="Approve this?",
            requestedSchema={"type": "object", "properties": {}},
        )
        return [types.TextContent(type="text", text=answer.action)]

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
    assert not result.isError
    assert isinstance(result.content[0], types.TextContent)
    assert result.content[0].text == "accept"
