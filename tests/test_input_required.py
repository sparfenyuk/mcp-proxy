"""Tests for elicitation with 2026-07-28 clients, which retry a call instead of being called.

Most of them drive the wire format by hand, because `Client` hides the rounds in between.
"""

import asyncio
import json
import sys
import typing as t
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette

from mcp_proxy import input_required
from mcp_proxy.mcp_server import create_single_instance_routes
from mcp_proxy.proxy_server import ElicitationRouter, create_proxy_server
from tests.in_memory import create_connected_server_and_client_session
from tests.test_elicitation_forwarding import _ELICITATION_BACKEND
from tests.test_mcp_server import _stop_stdio_proxy, _wait_for_proxy_url

FORM = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
ACCEPT = {"action": "accept", "content": {"ok": True}}
INVALID_STATE = "Invalid or expired requestState"

Tool = Callable[[t.Any, dict[str, t.Any]], Awaitable[str]]
Post = Callable[..., Awaitable[dict[str, t.Any]]]


async def _ask(ctx: t.Any, message: str = "Approve?") -> str:  # noqa: ANN401
    answer = await ctx.session.elicit_form(message=message, requested_schema=FORM)
    return f"{answer.action} {json.dumps(answer.content)}"


@asynccontextmanager
async def _proxy(
    tool: Tool,
    *,
    answer_timeout: float = 5,
    second_page: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[tuple[Post, httpx2.AsyncClient]]:
    """Serve `tool` behind the proxy and yield a raw `tools/call` sender and its HTTP client."""
    backend: Server[t.Any] = Server("backend")

    async def list_tools(
        _ctx: object, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        if second_page and not (params and params.cursor):
            return types.ListToolsResult(tools=[], next_cursor="2")
        if second_page:
            await second_page()
        return types.ListToolsResult(
            tools=[types.Tool(name=name, input_schema={"type": "object"}) for name in ("act", "b")]
        )

    async def call_tool(ctx: t.Any, params: types.CallToolRequestParams) -> types.CallToolResult:  # noqa: ANN401
        text = await tool(ctx, params.arguments or {})
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])

    backend.add_request_handler("tools/list", types.PaginatedRequestParams, list_tools)
    backend.add_request_handler("tools/call", types.CallToolRequestParams, call_tool)

    router = ElicitationRouter(timeout=answer_timeout)
    async with create_connected_server_and_client_session(
        backend, elicitation_callback=router
    ) as remote:
        proxy = await create_proxy_server(remote, elicitation_router=router)
        routes, manager = create_single_instance_routes(
            proxy, stateless_instance=False, json_response=False
        )
        transport = httpx2.ASGITransport(app=Starlette(routes=routes))
        async with (
            manager.run(),
            httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http,
        ):
            ids = iter(range(1, 100))

            async def post(
                arguments: dict[str, t.Any] | None = None,
                *,
                name: str = "act",
                capabilities: dict[str, t.Any] | None = None,
                **retry: object,
            ) -> dict[str, t.Any]:
                meta = {
                    types.PROTOCOL_VERSION_META_KEY: "2026-07-28",
                    types.CLIENT_CAPABILITIES_META_KEY: {"elicitation": {"form": {}}}
                    if capabilities is None
                    else capabilities,
                }
                response = await http.post(
                    "/mcp/",
                    headers={
                        "accept": "application/json, text/event-stream",
                        "mcp-protocol-version": "2026-07-28",
                        "mcp-method": "tools/call",
                        "mcp-name": name,
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": next(ids),
                        "method": "tools/call",
                        "params": {
                            "name": name,
                            "arguments": arguments or {},
                            "_meta": meta,
                            **retry,
                        },
                    },
                )
                body = response.text
                if response.headers["content-type"].startswith("text/event-stream"):
                    body = body.strip().rsplit("data: ", 1)[1]
                return t.cast("dict[str, t.Any]", json.loads(body))

            with anyio.fail_after(10):
                yield post, http


def _paused(reply: dict[str, t.Any]) -> tuple[list[str], str]:
    result = reply["result"]
    assert result["resultType"] == "input_required"
    return list(result["inputRequests"]), result["requestState"]


def _text(reply: dict[str, t.Any]) -> str:
    return t.cast("str", reply["result"]["content"][0]["text"])


@pytest.mark.parametrize("mode", ["form", "url"])
async def test_client_answers_through_the_real_proxy(tmp_path: Path, mode: str) -> None:
    """A current client is asked and answers with a real stdio backend and real HTTP."""
    script = tmp_path / "backend.py"
    script.write_text(_ELICITATION_BACKEND)
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "mcp_proxy", "--port", "0", "--no-json-response", "--"),
        *(sys.executable, str(script)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    asked: list[str] = []

    async def answer(_context: object, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.mode)
        return types.ElicitResult(action="accept", content={})

    try:
        base, _ = await _wait_for_proxy_url(process)
        with anyio.fail_after(20):
            async with Client(base + "/mcp", elicitation_callback=answer) as client:
                assert client.protocol_version == "2026-07-28"
                result = await client.call_tool("approve", {"mode": mode})
        assert not result.is_error
        assert result.content[0].text == "accept"
        assert asked == [mode]
    finally:
        await _stop_stdio_proxy(process)


async def test_tool_runs_once_and_other_calls_continue_while_the_user_decides() -> None:
    """The retry resumes the running tool, and a paused call does not block another one."""
    runs: list[dict[str, t.Any]] = []

    async def tool(ctx: t.Any, arguments: dict[str, t.Any]) -> str:  # noqa: ANN401
        runs.append(arguments)
        return "no question" if arguments.get("quiet") else await _ask(ctx)

    async with _proxy(tool) as (post, _):
        (key,), state = _paused(await post())
        assert _text(await post({"quiet": True})) == "no question"
        reply = await post(requestState=state, inputResponses={key: ACCEPT})

    assert _text(reply) == 'accept {"ok": true}'
    assert runs == [{}, {"quiet": True}]


async def test_a_call_can_ask_again() -> None:
    """Each round has its own state and question key."""

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        return await _ask(ctx, "first") + " " + await _ask(ctx, "second")

    async with _proxy(tool) as (post, _):
        (first,), state = _paused(await post())
        reply = await post(requestState=state, inputResponses={first: ACCEPT})
        (second,), next_state = _paused(reply)
        assert reply["result"]["inputRequests"][second]["params"]["message"] == "second"
        assert (second, next_state) != (first, state)
        decline = {second: {"action": "decline"}}
        reply = await post(requestState=next_state, inputResponses=decline)

    assert _text(reply) == 'accept {"ok": true} decline null'


async def test_question_left_open_by_a_retry_is_repeated() -> None:
    """Of two questions asked at once, a retry may answer only one, or none."""

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        return " | ".join(await asyncio.gather(_ask(ctx, "one"), _ask(ctx, "two")))

    async with _proxy(tool) as (post, _):
        _, state = _paused(await post())
        keys, state = _paused(await post(requestState=state, inputResponses={}))
        assert len(keys) == 2  # noqa: PLR2004
        responses = {keys[0]: ACCEPT, "unknown": ACCEPT}
        left, state = _paused(await post(requestState=state, inputResponses=responses))
        assert left == keys[1:]
        reply = await post(requestState=state, inputResponses={keys[1]: ACCEPT})

    assert _text(reply) == 'accept {"ok": true} | accept {"ok": true}'


@pytest.mark.parametrize("attempt", ["replayed", "forged", "other arguments", "other tool"])
async def test_state_is_single_use_and_bound_to_its_call(attempt: str) -> None:
    """A state that does not belong to this retry is refused and never starts the tool."""
    runs = 0

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        nonlocal runs
        runs += 1
        return await _ask(ctx)

    async with _proxy(tool) as (post, _):
        (key,), state = _paused(await post())
        retry = {"requestState": state, "inputResponses": {key: ACCEPT}}
        if attempt == "replayed":
            assert _text(await post(**retry)) == 'accept {"ok": true}'
            refused = await post(**retry)
        elif attempt == "forged":
            refused = await post(**{**retry, "requestState": state[:-1] + "_"})
        elif attempt == "other arguments":
            refused = await post({"path": "/"}, **retry)
        else:
            refused = await post(name="b", **retry)
        assert refused["error"]["code"] == types.INVALID_PARAMS
        assert refused["error"]["message"] == INVALID_STATE
        if attempt != "replayed":
            assert _text(await post(**retry)) == 'accept {"ok": true}'

    assert runs == 1


async def test_resumed_call_has_no_deadline_and_its_state_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the answer the tool may run on, and a second retry cannot join it."""
    monkeypatch.setattr(input_required, "_UNCLAIMED_GRACE", 0.05)
    resumed = anyio.Event()

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        answer = await _ask(ctx)
        resumed.set()
        await anyio.sleep(0.5)
        return answer

    async with _proxy(tool, answer_timeout=0.2) as (post, _):
        (key,), state = _paused(await post())
        retry = {"requestState": state, "inputResponses": {key: ACCEPT}}
        first = asyncio.create_task(post(**retry))
        await resumed.wait()
        assert (await post(**retry))["error"]["message"] == INVALID_STATE
        assert _text(await first) == 'accept {"ok": true}'


async def test_finished_calls_leave_no_task_behind() -> None:
    """Each call runs in its own task, which ends once the client has the result."""

    async def tool(_ctx: object, _arguments: object) -> str:
        return "done"

    async with _proxy(tool) as (post, _):
        await post()
        await anyio.wait_all_tasks_blocked()
        before = len(asyncio.all_tasks())
        for _ in range(5):
            assert _text(await post()) == "done"
        await anyio.wait_all_tasks_blocked()
        assert len(asyncio.all_tasks()) == before


@pytest.mark.parametrize("capabilities", [{}, {"elicitation": {"url": {}}}])
async def test_client_is_not_asked_what_it_cannot_answer(capabilities: dict[str, t.Any]) -> None:
    """The tool gets an error when the client did not declare form elicitation."""

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        with pytest.raises(MCPError, match="did not declare form elicitation"):
            await _ask(ctx)
        return "fallback"

    async with _proxy(tool) as (post, _):
        assert _text(await post(capabilities=capabilities)) == "fallback"


async def test_late_client_gets_the_outcome_after_the_question_timed_out() -> None:
    """The tool goes on without an answer, and the retry reports what it did."""
    finished = anyio.Event()

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        with pytest.raises(MCPError, match="timed out"):
            await _ask(ctx)
        finished.set()
        return "fallback"

    async with _proxy(tool, answer_timeout=0.05) as (post, _):
        (key,), state = _paused(await post())
        await finished.wait()
        assert _text(await post(requestState=state, inputResponses={key: ACCEPT})) == "fallback"


async def test_retry_is_checked_while_another_listing_is_stuck() -> None:
    """A server that waits for the answer cannot list its second page, so it is remembered."""
    listed = anyio.Event()
    stuck = anyio.Event()

    async def second_page() -> None:
        if listed.is_set():
            stuck.set()
            await anyio.sleep_forever()
        listed.set()

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        await stuck.wait()
        return await _ask(ctx)

    async with _proxy(tool, second_page=second_page) as (post, _):
        first = asyncio.create_task(post({"path": "/"}))
        await listed.wait()
        other = asyncio.create_task(post({"path": "/"}))
        (key,), state = _paused(await first)
        reply = await post({"path": "/"}, requestState=state, inputResponses={key: ACCEPT})
        other.cancel()

    assert _text(reply) == 'accept {"ok": true}'


async def test_abandoned_call_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call whose client never returns does not keep running or block later questions."""
    monkeypatch.setattr(input_required, "_UNCLAIMED_GRACE", 0.05)

    async def tool(ctx: t.Any, arguments: dict[str, t.Any]) -> str:  # noqa: ANN401
        try:
            return await _ask(ctx)
        except MCPError:
            if arguments:
                await anyio.sleep_forever()
            raise

    async with _proxy(tool, answer_timeout=0.05) as (post, _):
        (key,), state = _paused(await post({"hang": True}))
        await anyio.sleep(0.2)
        late = await post({"hang": True}, requestState=state, inputResponses={key: ACCEPT})
        assert late["error"]["message"] == INVALID_STATE
        (key,), state = _paused(await post())
        reply = await post(requestState=state, inputResponses={key: ACCEPT})

    assert _text(reply) == 'accept {"ok": true}'


async def test_disconnect_while_the_tool_runs_cancels_the_call() -> None:
    """Closing the request that waits for the tool frees the tool, as it did before."""
    started = anyio.Event()

    async def tool(ctx: t.Any, arguments: dict[str, t.Any]) -> str:  # noqa: ANN401
        answer = await _ask(ctx)
        if arguments:
            started.set()
            await anyio.sleep_forever()
        return answer

    async with _proxy(tool) as (post, _):
        (key,), state = _paused(await post({"slow": True}))
        async with anyio.create_task_group() as tasks:

            async def retry() -> None:
                await post({"slow": True}, requestState=state, inputResponses={key: ACCEPT})

            tasks.start_soon(retry)
            await started.wait()
            tasks.cancel_scope.cancel()
        (key,), state = _paused(await post())
        reply = await post(requestState=state, inputResponses={key: ACCEPT})

    assert _text(reply) == 'accept {"ok": true}'


async def test_progress_and_errors_reach_the_retry() -> None:
    """After the answer, the client's retry is the request that hears from the tool."""

    async def tool(ctx: t.Any, _arguments: object) -> str:  # noqa: ANN401
        await _ask(ctx)
        await ctx.session.send_progress_notification(ctx.meta["progress_token"], 1, 2, "deleting")
        raise MCPError(-32001, "disk is gone")

    progress: list[tuple[float, float | None, str | None]] = []

    async def on_progress(value: float, total: float | None, message: str | None) -> None:
        progress.append((value, total, message))

    async def answer(_context: object, _params: object) -> types.ElicitResult:
        return types.ElicitResult(action="accept", content={})

    async with _proxy(tool) as (_, http):
        transport = streamable_http_client("http://127.0.0.1/mcp/", http_client=http)
        async with Client(transport, elicitation_callback=answer) as client:
            with pytest.raises(MCPError, match="disk is gone"):
                await client.call_tool("act", {}, progress_callback=on_progress)

    assert progress == [(1, 2, "deleting")]
