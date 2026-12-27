"""In-memory client sessions for tests, replacing the helper removed in SDK v2."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
from mcp import types
from mcp.client.session import ClientSession
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams


@asynccontextmanager
async def create_connected_server_and_client_session(
    server: Server[Any],
    **session_kwargs: Any,  # noqa: ANN401
) -> AsyncIterator[ClientSession]:
    """Serve `server` in memory and yield an initialized client session."""
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(server.run, *server_streams, server.create_initialization_options())
        async with ClientSession(*client_streams, **session_kwargs) as session:
            await session.initialize()
            yield session
        tasks.cancel_scope.cancel()


_PARAMS: dict[str, type[Any]] = {
    "completion/complete": types.CompleteRequestParams,
    "logging/setLevel": types.SetLevelRequestParams,
    "prompts/get": types.GetPromptRequestParams,
    "resources/read": types.ReadResourceRequestParams,
    "resources/subscribe": types.SubscribeRequestParams,
    "resources/unsubscribe": types.UnsubscribeRequestParams,
    "tools/call": types.CallToolRequestParams,
}


def handles(server: Server[Any], method: str) -> Callable[[Any], Any]:
    """Register a `(params) -> result` test handler for one request method."""

    def register(handler: Callable[[Any], Awaitable[Any]]) -> Callable[[Any], Awaitable[Any]]:
        async def handle(_ctx: object, params: Any) -> Any:  # noqa: ANN401
            return await handler(params)

        params_type = _PARAMS.get(method, types.PaginatedRequestParams)
        server.add_request_handler(method, params_type, handle)
        return handler

    return register


def lists_tools(server: Server[Any]) -> Callable[[Any], Any]:
    """Register a `() -> list[Tool]` test handler."""

    def register(handler: Callable[[], Awaitable[list[types.Tool]]]) -> None:
        async def list_tools(_params: object) -> types.ListToolsResult:
            return types.ListToolsResult(tools=await handler())

        handles(server, "tools/list")(list_tools)

    return register


def calls_tool(server: Server[Any]) -> Callable[[Any], Any]:
    """Register a `(name, arguments) -> content` handler that reports failures as tool errors."""

    def register(handler: Callable[[str, dict[str, Any]], Awaitable[Any]]) -> None:
        async def call_tool(params: types.CallToolRequestParams) -> types.CallToolResult:
            try:
                content = await handler(params.name, params.arguments or {})
            except MCPError:
                raise
            except Exception as exc:  # noqa: BLE001
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(exc))],
                    is_error=True,
                )
            return types.CallToolResult(content=list(content))

        handles(server, "tools/call")(call_tool)

    return register
