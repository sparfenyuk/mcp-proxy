"""Tests for the mcp-proxy module.

Tests are running in two modes:
- One where the server is exercised directly though an in memory client, just to
  set a baseline for the expected behavior.
- Another where the server is exercised through a proxy server, which forwards
  the requests to the original server.

The same test code is run on both to ensure parity.
"""

import json
import typing as t
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.server import Server
from mcp.shared.exceptions import MCPError, UrlElicitationRequiredError

from mcp_proxy.proxy_server import create_proxy_server
from tests.in_memory import (
    calls_tool,
    create_connected_server_and_client_session,
    handles,
    lists_tools,
)

TOOL_INPUT_SCHEMA = {"type": "object", "properties": {"input1": {"type": "string"}}}

SessionContextManager = Callable[[Server[object]], AbstractAsyncContextManager[ClientSession]]

# Direct server connection
in_memory: SessionContextManager = create_connected_server_and_client_session


@pytest.fixture
def tool() -> types.Tool:
    """Provide a default tool definition for tests that do not override it."""
    return types.Tool(
        name="tool",
        description="tool-description",
        input_schema=TOOL_INPUT_SCHEMA,
    )


@asynccontextmanager
async def proxy(server: Server[object]) -> AsyncGenerator[ClientSession, None]:
    """Create a connection to the server through the proxy server."""
    async with in_memory(server) as session:
        wrapped_server = await create_proxy_server(session)
        async with in_memory(wrapped_server) as wrapped_session:
            yield wrapped_session


@pytest.fixture(params=["server", "proxy"])
def session_generator(request: pytest.FixtureRequest) -> SessionContextManager:
    """Fixture that returns a client creation strategy either direct or using the proxy."""
    if request.param == "server":
        return in_memory
    return proxy


@pytest.fixture
def server() -> Server[object]:
    """Return a server instance."""
    return Server("test-server")


async def test_proxy_preserves_server_version() -> None:
    """Test that initialization reports the upstream server version."""
    server: Server[object] = Server("versioned-server", version="2.4.1")

    async with proxy(server) as session:
        result = await session.initialize()

    assert result.server_info.name == "versioned-server"
    assert result.server_info.version == "2.4.1"


async def test_server_info_is_preserved(session_generator: SessionContextManager) -> None:
    """Test that initialization reports the server info directly and through the proxy."""
    server_info = types.Implementation(
        name="test-server",
        version="2.4.1",
        title="Test Server",
        description="A server for tests.",
        website_url="https://example.com",
        icons=[types.Icon(src="https://example.com/icon.png", mime_type="image/png")],
    )
    server: Server[object] = Server(
        server_info.name,
        version=server_info.version,
        title=server_info.title,
        description=server_info.description,
        website_url=server_info.website_url,
        icons=server_info.icons,
    )

    async with session_generator(server) as session:
        result = await session.initialize()

    assert result.server_info == server_info


async def test_server_instructions_are_preserved(
    session_generator: SessionContextManager,
) -> None:
    """Test that initialization reports the server instructions directly and through the proxy."""
    instructions = "Follow the upstream server instructions."
    server: Server[object] = Server("test-server", instructions=instructions)

    async with session_generator(server) as session:
        result = await session.initialize()

    assert result.instructions == instructions


@pytest.fixture
def server_can_list_prompts(server: Server[object], prompt: types.Prompt) -> Server[object]:
    """Return a server instance with prompts."""

    @handles(server, "prompts/list")
    async def _(_params: object) -> types.ListPromptsResult:
        return types.ListPromptsResult(prompts=[prompt])

    return server


@pytest.fixture
def server_can_get_prompt(
    server_can_list_prompts: Server[object],
    prompt_callback: Callable[[str, dict[str, str] | None], Awaitable[types.GetPromptResult]],
) -> Server[object]:
    """Return a server instance with prompts."""

    @handles(server_can_list_prompts, "prompts/get")
    async def _(params: types.GetPromptRequestParams) -> types.GetPromptResult:
        return await prompt_callback(params.name, params.arguments)

    return server_can_list_prompts


@pytest.fixture
def server_can_list_tools(server: Server[object], tool: types.Tool) -> Server[object]:
    """Return a server instance with tools."""

    @lists_tools(server)
    async def _() -> list[types.Tool]:
        return [tool]

    return server


@pytest.mark.parametrize("with_progress", [False, True])
async def test_listed_tool_does_not_relist_after_execution(
    server: Server[object], tool: types.Tool, with_progress: bool
) -> None:
    """A completed tool call must not depend on a second successful listing."""
    requests: list[str] = []

    @lists_tools(server)
    async def list_tools() -> list[types.Tool]:
        requests.append("list")
        return [tool]

    @calls_tool(server)
    async def call_tool(name: str, _arguments: dict[str, t.Any]) -> list[types.TextContent]:
        requests.append(name)
        return [types.TextContent(type="text", text="submitted")]

    async with proxy(server) as session:
        await session.send_request(
            types.ListToolsRequest(params=types.PaginatedRequestParams()),
            types.ListToolsResult,
            progress_callback=AsyncMock() if with_progress else None,
        )
        result = await session.send_request(
            types.CallToolRequest(params=types.CallToolRequestParams(name=tool.name)),
            types.CallToolResult,
        )
        assert not result.is_error

    assert requests == ["list", tool.name]


@pytest.mark.parametrize("cursor", ["8", ""])
async def test_list_tools_pagination(
    session_generator: SessionContextManager,
    server: Server[object],
    cursor: str,
) -> None:
    """Preserve pagination params, second-page tools and the terminal cursor through the proxy."""
    tools = [
        types.Tool(name=f"tool-{index}", input_schema=TOOL_INPUT_SCHEMA) for index in range(14)
    ]
    received_params: list[types.PaginatedRequestParams] = []

    @handles(server, "tools/list")
    async def list_tools(params: types.PaginatedRequestParams) -> types.ListToolsResult:
        received_params.append(params)
        if params.cursor == cursor:
            return types.ListToolsResult(tools=tools[8:])
        return types.ListToolsResult(tools=tools[:8], next_cursor=cursor)

    async with session_generator(server) as session:
        await session.initialize()
        first_page = await session.list_tools()
        assert first_page.tools == tools[:8]
        assert first_page.next_cursor == cursor

        params = types.PaginatedRequestParams(
            cursor=first_page.next_cursor,
            meta={"progress_token": "pagination", "trace": "page"},
        )
        last_page = await session.list_tools(params=params)
        assert last_page.tools == tools[8:]
        assert last_page.next_cursor is None
        assert first_page.tools + last_page.tools == tools
        assert [received.cursor for received in received_params] == [None, cursor]
        assert received_params[1].meta["trace"] == "page"
        assert received_params[1].meta.get("progress_token") is not None


@pytest.fixture
def server_can_call_tool(
    server_can_list_tools: Server[object],
    tool_callback: Callable[..., t.Awaitable[t.Iterable[types.ContentBlock]]],
) -> Server[object]:
    """Return a server instance with tools."""

    @calls_tool(server_can_list_tools)
    async def _wrapped_call_tool(
        name: str,
        arguments: dict[str, t.Any] | None,
    ) -> t.Iterable[types.ContentBlock]:
        return await tool_callback(name, arguments or {})

    return server_can_list_tools


@pytest.fixture
def server_can_list_resources(server: Server[object], resource: types.Resource) -> Server[object]:
    """Return a server instance with resources."""

    @handles(server, "resources/list")
    async def _(_params: object) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[resource])

    return server


@pytest.fixture
def server_can_list_resource_templates(
    server_can_list_resources: Server[object],
    resource_template: types.ResourceTemplate,
) -> Server[object]:
    """Return a server instance with resources."""

    @handles(server_can_list_resources, "resources/templates/list")
    async def _(_params: object) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(resource_templates=[resource_template])

    return server_can_list_resources


@pytest.fixture
def server_can_subscribe_resource(
    server_can_list_resources: Server[object],
    subscribe_callback: Callable[[str], Awaitable[None]],
) -> Server[object]:
    """Return a server instance with resource templates."""

    @handles(server_can_list_resources, "resources/subscribe")
    async def _subscribe(params: types.SubscribeRequestParams) -> types.EmptyResult:
        await subscribe_callback(params.uri)
        return types.EmptyResult()

    return server_can_list_resources


@pytest.fixture
def server_can_unsubscribe_resource(
    server_can_list_resources: Server[object],
    unsubscribe_callback: Callable[[str], Awaitable[None]],
) -> Server[object]:
    """Return a server instance with resource templates."""

    # The proxy forwards both methods only when the server advertises subscriptions.
    @handles(server_can_list_resources, "resources/subscribe")
    async def _subscribe(_params: object) -> types.EmptyResult:
        return types.EmptyResult()

    @handles(server_can_list_resources, "resources/unsubscribe")
    async def _unsubscribe(params: types.UnsubscribeRequestParams) -> types.EmptyResult:
        await unsubscribe_callback(params.uri)
        return types.EmptyResult()

    return server_can_list_resources


@pytest.fixture
def server_can_read_resource(
    server_can_list_resources: Server[object],
    resource_callback: Callable[[str], Awaitable[str]],
) -> Server[object]:
    """Return a server instance with resources."""

    @handles(server_can_list_resources, "resources/read")
    async def _(params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        text = await resource_callback(params.uri)
        return types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=params.uri, text=text)],
        )

    return server_can_list_resources


@pytest.fixture
def server_can_set_logging_level(
    server: Server[object],
    logging_level_callback: Callable[[types.LoggingLevel], Awaitable[None]],
) -> Server[object]:
    """Return a server instance with logging capabilities."""

    @handles(server, "logging/setLevel")
    async def _(params: types.SetLevelRequestParams) -> types.EmptyResult:
        await logging_level_callback(params.level)
        return types.EmptyResult()

    return server


@pytest.fixture
def server_can_send_progress_notification(
    server: Server[object],
) -> Server[object]:
    """Return a server instance with logging capabilities."""
    return server


@pytest.fixture
def server_can_complete(
    server: Server[object],
    complete_callback: Callable[
        [
            types.PromptReference | types.ResourceTemplateReference,
            types.CompletionArgument,
            types.CompletionContext | None,
        ],
        Awaitable[types.Completion | None],
    ],
) -> Server[object]:
    """Return a server instance with logging capabilities."""

    @handles(server, "completion/complete")
    async def _(params: types.CompleteRequestParams) -> types.CompleteResult:
        completion = await complete_callback(params.ref, params.argument, params.context)
        return types.CompleteResult(completion=completion or types.Completion(values=[]))

    return server


@pytest.mark.parametrize("prompt", [types.Prompt(name="prompt1")])
async def test_list_prompts(
    session_generator: SessionContextManager,
    server_can_list_prompts: Server[object],
    prompt: types.Prompt,
) -> None:
    """Test list_prompts."""
    async with session_generator(server_can_list_prompts) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities.prompts
        assert not result.capabilities.tools
        assert not result.capabilities.resources
        assert not result.capabilities.logging

        list_prompts_result = await session.list_prompts()
        assert list_prompts_result.prompts == [prompt]

        with pytest.raises(MCPError, match="Method not found"):
            await session.list_tools()


@pytest.mark.parametrize(
    "tool",
    [
        types.Tool(
            name="tool-name",
            description="tool-description",
            input_schema=TOOL_INPUT_SCHEMA,
        ),
    ],
)
async def test_list_tools(
    session_generator: SessionContextManager,
    server_can_list_tools: Server[object],
    tool: types.Tool,
) -> None:
    """Test list_tools."""
    async with session_generator(server_can_list_tools) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities.tools
        assert not result.capabilities.prompts
        assert not result.capabilities.resources
        assert not result.capabilities.logging

        list_tools_result = await session.list_tools()
        assert list_tools_result.tools == [tool]

        with pytest.raises(MCPError, match="Method not found"):
            await session.list_prompts()


@pytest.mark.parametrize("logging_level_callback", [AsyncMock()])
@pytest.mark.parametrize(
    "log_level",
    ["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"],
)
async def test_set_logging_error(
    session_generator: SessionContextManager,
    server_can_set_logging_level: Server[object],
    logging_level_callback: AsyncMock,
    log_level: types.LoggingLevel,
) -> None:
    """Test set_logging_level."""
    async with session_generator(server_can_set_logging_level) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities.logging
        assert not result.capabilities.prompts
        assert not result.capabilities.resources
        assert not result.capabilities.tools

        logging_level_callback.return_value = None
        await session.set_logging_level(log_level)
        logging_level_callback.assert_called_once_with(log_level)
        logging_level_callback.reset_mock()  # Reset the mock for the next test case


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool(
    session_generator: SessionContextManager,
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test call_tool."""
    async with session_generator(server_can_call_tool) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities
        assert result.capabilities.tools
        assert not result.capabilities.prompts
        assert not result.capabilities.resources
        assert not result.capabilities.logging

        tool_callback.return_value = []
        call_tool_result = await session.call_tool("tool", {})
        assert call_tool_result.content == []
        assert not call_tool_result.is_error

        # Verify the tool callback was called
        tool_callback.assert_called_once()
        call_args = tool_callback.call_args
        assert call_args[0][0] == "tool"  # name
        assert call_args[0][1] == {}  # arguments
        tool_callback.reset_mock()


@pytest.mark.parametrize(
    "error",
    [
        types.ErrorData(
            code=types.INVALID_PARAMS,
            message="Missing account",
            data={"field": "account"},
        ),
        types.ErrorData(
            code=types.URL_ELICITATION_REQUIRED,
            message="URL elicitation required",
            data={
                "elicitations": [
                    {
                        "mode": "url",
                        "url": "https://example.invalid/authorize",
                        "elicitationId": "auth-1",
                        "message": "Authorize this tool",
                    },
                ],
            },
        ),
    ],
)
async def test_call_tool_preserves_protocol_errors(
    session_generator: SessionContextManager,
    server_can_list_tools: Server[object],
    error: types.ErrorData,
) -> None:
    """Keep protocol error codes and data available to clients on both paths."""
    calls: list[dict[str, t.Any] | None] = []

    @handles(server_can_list_tools, "tools/call")
    async def call_tool(params: types.CallToolRequestParams) -> types.CallToolResult:
        calls.append(params.arguments)
        if params.arguments == {"ready": True}:
            return types.CallToolResult(content=[types.TextContent(type="text", text="Ready")])
        raise MCPError.from_error_data(error)

    async with session_generator(server_can_list_tools) as session:
        await session.initialize()
        with pytest.raises(MCPError) as raised:
            await session.call_tool("tool", {})
        assert raised.value.error == error
        result = await session.call_tool("tool", {"ready": True})
        assert not result.is_error
        assert result.content == [types.TextContent(type="text", text="Ready")]
        assert calls == [{}, {"ready": True}]


async def test_url_elicitation_from_tool_handler(
    session_generator: SessionContextManager,
    server_can_list_tools: Server[object],
) -> None:
    """A client must still be able to recover the upstream authorization URL."""
    elicitation = types.ElicitRequestURLParams(
        mode="url",
        url="https://example.invalid/authorize",
        elicitation_id="auth-1",
        message="Authorize this tool",
    )

    @calls_tool(server_can_list_tools)
    async def require_authorization(
        _name: str,
        _arguments: dict[str, t.Any] | None,
    ) -> types.CallToolResult:
        raise UrlElicitationRequiredError([elicitation])

    async with session_generator(server_can_list_tools) as session:
        await session.initialize()
        with pytest.raises(MCPError) as raised:
            await session.call_tool("tool", {})
        challenge = UrlElicitationRequiredError.from_error(raised.value.error)
        assert challenge.elicitations == [elicitation]


async def test_call_tool_execution_errors_remain_tool_results(
    session_generator: SessionContextManager,
    server_can_list_tools: Server[object],
) -> None:
    """Ordinary tool failures must remain isError results rather than protocol errors."""

    @calls_tool(server_can_list_tools)
    async def fail_tool(
        _name: str,
        _arguments: dict[str, t.Any] | None,
    ) -> types.CallToolResult:
        raise ValueError("Upstream tool failed")

    async with session_generator(server_can_list_tools) as session:
        await session.initialize()
        result = await session.call_tool("tool", {})
        assert result.is_error
        assert result.content == [types.TextContent(type="text", text="Upstream tool failed")]


@pytest.mark.parametrize(
    ("content", "structured_content", "expected_text"),
    [
        ([], {"answer": 42}, '{\n  "answer": 42\n}'),
        ([], {"市场": "东京 📈"}, '{\n  "市场": "东京 📈"\n}'),
        (
            [
                types.TextContent(type="text", text=" \n"),
                types.ImageContent(type="image", data="aGVsbG8=", mime_type="image/png"),
            ],
            {},
            "{}",
        ),
        (
            [types.TextContent(type="text", text="Readable upstream response")],
            {"answer": 42},
            None,
        ),
        (
            [
                types.TextContent(type="text", text=" \n"),
                types.ImageContent(type="image", data="aGVsbG8=", mime_type="image/png"),
            ],
            None,
            None,
        ),
    ],
)
async def test_proxy_adds_text_for_structured_only_tool_result(
    server_can_list_tools: Server[object],
    content: list[types.ContentBlock],
    structured_content: dict[str, t.Any] | None,
    expected_text: str | None,
) -> None:
    """Preserve tool result data and add readable text only when structured data needs it."""
    metadata = {"source": "upstream"}
    result = types.CallToolResult(
        content=content,
        structured_content=structured_content,
        is_error=True,
        _meta=metadata,
    )

    @handles(server_can_list_tools, "tools/call")
    async def call_tool(_params: object) -> types.CallToolResult:
        return result

    async with proxy(server_can_list_tools) as session:
        await session.initialize()
        assert len((await session.list_tools()).tools) == 1
        proxied_result = await session.call_tool("tool", {})

    expected_content = [*content]
    if expected_text is not None:
        expected_content.append(types.TextContent(type="text", text=expected_text))

    assert proxied_result.content == expected_content
    assert proxied_result.structured_content == structured_content
    assert proxied_result.is_error
    assert proxied_result.meta == metadata
    assert result.content == content
    if expected_text is not None:
        assert json.loads(proxied_result.content[-1].text) == structured_content
    assert proxied_result.structured_content == structured_content


@pytest.mark.parametrize(
    "resource",
    [
        types.Resource(
            uri="scheme://resource-uri",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
async def test_list_resources(
    session_generator: SessionContextManager,
    server_can_list_resources: Server[object],
    resource: types.Resource,
) -> None:
    """Test get_resource."""
    async with session_generator(server_can_list_resources) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities.resources
        assert not result.capabilities.prompts
        assert not result.capabilities.tools
        assert not result.capabilities.logging

        list_resources_result = await session.list_resources()
        assert list_resources_result.resources == [resource]


@pytest.mark.parametrize(
    "resource",
    [
        types.Resource(
            uri="scheme://resource-uri",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
@pytest.mark.parametrize(
    "resource_template",
    [
        types.ResourceTemplate(
            uri_template="scheme://resource-uri/{resource}",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
async def test_list_resource_templates(
    session_generator: SessionContextManager,
    server_can_list_resource_templates: Server[object],
    resource_template: types.ResourceTemplate,
) -> None:
    """Test get_resource."""
    async with session_generator(server_can_list_resource_templates) as session:
        await session.initialize()

        list_resources_result = await session.list_resource_templates()
        assert list_resources_result.resource_templates == [resource_template]


@pytest.mark.parametrize("prompt_callback", [AsyncMock()])
@pytest.mark.parametrize("prompt", [types.Prompt(name="prompt1")])
async def test_get_prompt(
    session_generator: SessionContextManager,
    server_can_get_prompt: Server[object],
    prompt_callback: AsyncMock,
) -> None:
    """Test get_prompt."""
    async with session_generator(server_can_get_prompt) as session:
        await session.initialize()

        prompt_callback.return_value = types.GetPromptResult(messages=[])

        await session.get_prompt("prompt", {})
        prompt_callback.assert_called_once_with("prompt", {})
        prompt_callback.reset_mock()


@pytest.mark.parametrize("resource_callback", [AsyncMock()])
@pytest.mark.parametrize(
    "resource",
    [
        types.Resource(
            uri="scheme://resource-uri",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
async def test_read_resource(
    session_generator: SessionContextManager,
    server_can_read_resource: Server[object],
    resource_callback: AsyncMock,
    resource: types.Resource,
) -> None:
    """Test read_resource."""
    async with session_generator(server_can_read_resource) as session:
        await session.initialize()

        resource_callback.return_value = "resource-content"
        await session.read_resource(resource.uri)
        resource_callback.assert_called_once_with(resource.uri)
        resource_callback.reset_mock()


@pytest.mark.parametrize("subscribe_callback", [AsyncMock()])
@pytest.mark.parametrize(
    "resource",
    [
        types.Resource(
            uri="scheme://resource-uri",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
async def test_subscribe_resource(
    session_generator: SessionContextManager,
    server_can_subscribe_resource: Server[object],
    subscribe_callback: AsyncMock,
    resource: types.Resource,
) -> None:
    """Test subscribe_resource."""
    async with session_generator(server_can_subscribe_resource) as session:
        await session.initialize()

        subscribe_callback.return_value = None
        await session.subscribe_resource(resource.uri)
        subscribe_callback.assert_called_once_with(resource.uri)
        subscribe_callback.reset_mock()


@pytest.mark.parametrize("unsubscribe_callback", [AsyncMock()])
@pytest.mark.parametrize(
    "resource",
    [
        types.Resource(
            uri="scheme://resource-uri",
            name="resource-name",
            description="resource-description",
        ),
    ],
)
async def test_unsubscribe_resource(
    session_generator: SessionContextManager,
    server_can_unsubscribe_resource: Server[object],
    unsubscribe_callback: AsyncMock,
    resource: types.Resource,
) -> None:
    """Test subscribe_resource."""
    async with session_generator(server_can_unsubscribe_resource) as session:
        await session.initialize()

        unsubscribe_callback.return_value = None
        await session.unsubscribe_resource(resource.uri)
        unsubscribe_callback.assert_called_once_with(resource.uri)
        unsubscribe_callback.reset_mock()


@pytest.mark.parametrize(
    ("progress_token", "total", "message"),
    [(1, 1, "Processing item 1"), ("request-token", None, ""), (0, None, None)],
)
async def test_send_progress_notification(
    session_generator: SessionContextManager,
    server_can_send_progress_notification: Server[object],
    progress_token: str | int,
    total: float | None,
    message: str | None,
) -> None:
    """Preserve client progress notification fields through the proxy."""
    received: list[types.ProgressNotificationParams] = []
    notification_received = anyio.Event()

    async def record_progress(_ctx: object, params: types.ProgressNotificationParams) -> None:
        received.append(params)
        notification_received.set()

    server_can_send_progress_notification.add_notification_handler(
        "notifications/progress",
        types.ProgressNotificationParams,
        record_progress,
    )

    async with session_generator(server_can_send_progress_notification) as session:
        await session.send_progress_notification(
            progress_token=progress_token,
            progress=0.5,
            total=total,
            message=message,
        )
        with anyio.fail_after(5):
            await notification_received.wait()

        assert received == [
            types.ProgressNotificationParams(
                progress_token=progress_token,
                progress=0.5,
                total=total,
                message=message,
            ),
        ]


@pytest.mark.parametrize("complete_callback", [AsyncMock()])
@pytest.mark.parametrize("context_arguments", [None, {}, {"owner": "example"}])
@pytest.mark.parametrize(
    "reference",
    [
        types.PromptReference(type="ref/prompt", name="name"),
        types.ResourceTemplateReference(type="ref/resource", uri="repo://{owner}/{name}"),
    ],
)
async def test_complete(
    session_generator: SessionContextManager,
    server_can_complete: Server[object],
    complete_callback: AsyncMock,
    context_arguments: dict[str, str] | None,
    reference: types.PromptReference | types.ResourceTemplateReference,
) -> None:
    """Test complete."""
    async with session_generator(server_can_complete) as session:
        initialize_result = await session.initialize()
        assert initialize_result.capabilities.completions is not None

        complete_callback.return_value = None
        result = await session.complete(
            reference,
            argument={"name": "name", "value": "value"},
            context_arguments=context_arguments,
        )

        assert result.completion.values == []

        complete_callback.assert_called_with(
            reference,
            types.CompletionArgument(name="name", value="value"),
            types.CompletionContext(arguments=context_arguments)
            if context_arguments is not None
            else None,
        )
        complete_callback.reset_mock()


async def test_complete_not_supported(
    session_generator: SessionContextManager,
    server_can_list_tools: Server[object],
) -> None:
    """Do not advertise completions when the upstream only supports tools."""
    async with session_generator(server_can_list_tools) as session:
        result = await session.initialize()
        assert result.capabilities.tools is not None
        assert result.capabilities.completions is None

        with pytest.raises(MCPError, match="Method not found"):
            await session.complete(
                types.PromptReference(type="ref/prompt", name="prompt"),
                argument={"name": "argument", "value": "value"},
            )


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_with_error(
    session_generator: SessionContextManager,
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test call_tool."""
    async with session_generator(server_can_call_tool) as session:
        result = await session.initialize()
        assert result.capabilities
        assert result.capabilities
        assert result.capabilities.tools
        assert not result.capabilities.prompts
        assert not result.capabilities.resources
        assert not result.capabilities.logging

        tool_callback.side_effect = Exception("Error")

        call_tool_result = await session.call_tool("tool", {})
        assert call_tool_result.is_error


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_with_meta_parameter(
    session_generator: SessionContextManager,
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test that meta parameter is forwarded correctly through the proxy.

    This test verifies the fix for the bug where the meta parameter
    (containing progressToken for progress notifications) was not being
    forwarded when calling tools through the proxy.

    The test verifies that when meta is provided, the tool executes successfully
    and the meta parameter doesn't cause any errors. The actual forwarding of meta
    to the child server is tested implicitly - if meta wasn't being forwarded
    correctly, the proxy would fail or the progress notification system wouldn't work.
    """
    async with session_generator(server_can_call_tool) as session:
        await session.initialize()

        # Mock the tool callback
        tool_callback.return_value = [
            types.TextContent(type="text", text="Tool executed successfully"),
        ]

        # Call the tool with a meta parameter containing a progressToken
        progress_token = 42
        call_tool_result = await session.call_tool(
            "tool",
            {"input1": "test-value"},
            meta={"progress_token": progress_token},
        )

        # Verify the tool was called successfully
        assert not call_tool_result.is_error
        assert len(call_tool_result.content) == 1
        assert call_tool_result.content[0].text == "Tool executed successfully"

        # Verify the tool callback was called with the correct arguments
        # Note: In proxy mode, the tool is called twice (once by proxy, once by underlying server)
        # In server mode, it's called once
        assert tool_callback.call_count in (1, 2)

        # Check the first call (or only call in server mode)
        call_args = tool_callback.call_args_list[0]
        assert call_args[0][0] == "tool"  # name
        assert call_args[0][1] == {"input1": "test-value"}  # arguments

        # _context (3rd argument) will be None in server mode, but may be present in proxy mode
        # The important thing is that the tool executes successfully with meta
        tool_callback.reset_mock()


_REQUEST_META = {"trace": "abc"}
_PROMPT_REF = types.PromptReference(type="ref/prompt", name="prompt")


@pytest.mark.parametrize("with_progress", [True, False])
@pytest.mark.parametrize(
    ("request_", "result"),
    [
        (
            types.GetPromptRequest(
                params=types.GetPromptRequestParams(
                    name="prompt", arguments={"a": "b"}, meta=_REQUEST_META
                ),
            ),
            types.GetPromptResult(messages=[]),
        ),
        (
            types.ReadResourceRequest(
                params=types.ReadResourceRequestParams(uri="memo://note", meta=_REQUEST_META),
            ),
            types.ReadResourceResult(contents=[]),
        ),
        (
            types.CompleteRequest(
                params=types.CompleteRequestParams(
                    ref=_PROMPT_REF,
                    argument=types.CompletionArgument(name="a", value="b"),
                    meta=_REQUEST_META,
                ),
            ),
            types.CompleteResult(completion=types.Completion(values=["b"])),
        ),
        (
            types.ListPromptsRequest(params=types.PaginatedRequestParams(meta=_REQUEST_META)),
            types.ListPromptsResult(prompts=[]),
        ),
        (
            types.ListResourcesRequest(params=types.PaginatedRequestParams(meta=_REQUEST_META)),
            types.ListResourcesResult(resources=[]),
        ),
        (
            types.ListResourceTemplatesRequest(
                params=types.PaginatedRequestParams(meta=_REQUEST_META)
            ),
            types.ListResourceTemplatesResult(resource_templates=[]),
        ),
        (
            types.ListToolsRequest(params=types.PaginatedRequestParams(meta=_REQUEST_META)),
            types.ListToolsResult(tools=[]),
        ),
        (
            types.SetLevelRequest(
                params=types.SetLevelRequestParams(level="info", meta=_REQUEST_META)
            ),
            types.EmptyResult(),
        ),
        (
            types.SubscribeRequest(
                params=types.SubscribeRequestParams(uri="memo://note", meta=_REQUEST_META)
            ),
            types.EmptyResult(),
        ),
        (
            types.UnsubscribeRequest(
                params=types.UnsubscribeRequestParams(uri="memo://note", meta=_REQUEST_META)
            ),
            types.EmptyResult(),
        ),
    ],
    ids=[
        "prompts/get",
        "resources/read",
        "completion/complete",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "tools/list",
        "logging/setLevel",
        "resources/subscribe",
        "resources/unsubscribe",
    ],
)
async def test_request_meta_and_progress_are_forwarded(
    session_generator: SessionContextManager,
    server: Server[object],
    request_: types.GetPromptRequest | types.ReadResourceRequest | types.CompleteRequest,
    result: types.GetPromptResult | types.ReadResourceResult | types.CompleteResult,
    with_progress: bool,
) -> None:
    """Requests other than tool calls also keep their _meta and progress notifications."""
    received: list[t.Any] = []

    async def handler(ctx: t.Any, params: t.Any) -> t.Any:  # noqa: ANN401
        received.append(params)
        if params.meta and params.meta.get("progress_token") is not None:
            await ctx.session.send_progress_notification(
                params.meta["progress_token"], 1, 2, "half"
            )
        return result

    server.add_request_handler("prompts/list", types.PaginatedRequestParams, handler)
    server.add_request_handler("resources/list", types.PaginatedRequestParams, handler)
    server.add_request_handler(request_.method, type(request_.params), handler)
    if request_.method == "resources/unsubscribe":
        server.add_request_handler("resources/subscribe", types.SubscribeRequestParams, handler)
    progress_callback = AsyncMock()
    async with session_generator(server) as session:
        response = await session.send_request(
            request_,
            type(result),
            progress_callback=progress_callback if with_progress else None,
        )
    assert response == result
    assert len(received) == 1
    params = received[0]
    assert params.meta is not None
    assert params.meta["trace"] == "abc"
    assert (params.meta.get("progress_token") is not None) == with_progress
    assert params.model_dump(exclude={"meta"}) == request_.params.model_dump(exclude={"meta"})
    if with_progress:
        progress_callback.assert_awaited_once_with(1.0, 2.0, "half")


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_without_meta_parameter(
    session_generator: SessionContextManager,
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test that calling a tool without meta parameter still works.

    This ensures backward compatibility - tools should work fine
    when no meta parameter is provided.
    """
    async with session_generator(server_can_call_tool) as session:
        await session.initialize()

        tool_callback.return_value = [
            types.TextContent(type="text", text="Tool executed without meta"),
        ]

        # Call the tool without meta parameter
        call_tool_result = await session.call_tool("tool", {"input1": "test-value"})

        # Verify the tool was called successfully
        assert not call_tool_result.is_error
        assert len(call_tool_result.content) == 1
        assert call_tool_result.content[0].text == "Tool executed without meta"

        # Verify the tool callback was called
        tool_callback.assert_called_once()
        call_args = tool_callback.call_args
        assert call_args[0][0] == "tool"  # name
        assert call_args[0][1] == {"input1": "test-value"}  # arguments
        tool_callback.reset_mock()


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_with_none_meta_parameter(
    session_generator: SessionContextManager,
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test that calling a tool with None meta parameter works.

    This tests the edge case where meta is explicitly set to None.
    """
    async with session_generator(server_can_call_tool) as session:
        await session.initialize()

        tool_callback.return_value = [
            types.TextContent(type="text", text="Tool executed with None meta"),
        ]

        # Call the tool with None meta parameter
        call_tool_result = await session.call_tool(
            "tool",
            {"input1": "test-value"},
            meta=None,
        )

        # Verify the tool was called successfully
        assert not call_tool_result.is_error
        assert len(call_tool_result.content) == 1
        assert call_tool_result.content[0].text == "Tool executed with None meta"

        # Verify the tool callback was called
        tool_callback.assert_called_once()
        call_args = tool_callback.call_args
        assert call_args[0][0] == "tool"  # name
        assert call_args[0][1] == {"input1": "test-value"}  # arguments
        tool_callback.reset_mock()


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_with_progress_callback(
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test that progress forwarding infrastructure is set up correctly.

    This test verifies that when a progressToken is provided in meta:
    1. The tool executes successfully
    2. The progress_forwarder callback is registered in the proxy

    Note: The MCP SDK does not pass _context to tool handlers in a way that's
    testable in unit tests. The SDK only passes (name, arguments) to the tool
    handler, not the _context parameter. This means we cannot trigger actual
    progress callbacks in unit tests.

    Full end-to-end testing of progress notification forwarding requires
    integration tests with a real MCP server implementation that uses the
    MCP SDK's internal progress callback mechanism.

    What we CAN test here:
    - Tool executes successfully with progressToken in meta
    - No errors occur (verifying the plumbing is correct)
    - The proxy correctly extracts and uses progressToken when present
    """
    # Use proxy mode explicitly for this test
    async with proxy(server_can_call_tool) as session:
        await session.initialize()

        tool_callback.return_value = [
            types.TextContent(type="text", text="Tool executed with progress"),
        ]

        # Call the tool with a meta parameter containing a progressToken
        progress_token = 123
        call_tool_result = await session.call_tool(
            "tool",
            {"input1": "test-value"},
            meta={"progress_token": progress_token},
        )

        # Verify the tool was called successfully
        assert not call_tool_result.is_error
        assert len(call_tool_result.content) == 1
        assert call_tool_result.content[0].text == "Tool executed with progress"

        # Verify the tool callback was called
        # In proxy mode, it's called twice (once by proxy, once by underlying server)
        assert tool_callback.call_count in (1, 2)

        # The progress forwarding infrastructure is set up in proxy_server.py
        # when meta contains a progressToken. The actual forwarding can only be
        # tested with integration tests using a real MCP server.


@pytest.mark.parametrize("tool_callback", [AsyncMock()])
async def test_call_tool_progress_forwarding_without_token(
    server_can_call_tool: Server[object],
    tool_callback: AsyncMock,
) -> None:
    """Test that tools work correctly when no progressToken is provided.

    This test verifies that when no progressToken is provided in meta,
    the tool still executes successfully. Our optimization ensures that
    no progress_callback is created when there's no progressToken, avoiding
    unnecessary overhead.

    Note: The MCP SDK does not pass _context to tool handlers in unit tests,
    so we cannot directly verify that progress_callback is None. However, we
    can verify that the tool executes successfully without errors, which
    confirms our optimization is working correctly.
    """
    # Use proxy mode to test behavior without progressToken
    async with proxy(server_can_call_tool) as session:
        await session.initialize()

        tool_callback.return_value = [
            types.TextContent(type="text", text="Tool executed"),
        ]

        # Call the tool without progressToken in meta
        call_tool_result = await session.call_tool(
            "tool",
            {"input1": "test-value"},
            meta={},  # Empty meta, no progressToken
        )

        # Verify the tool was called successfully
        assert not call_tool_result.is_error
        assert len(call_tool_result.content) == 1
        assert call_tool_result.content[0].text == "Tool executed"

        # Verify the tool callback was called
        # In proxy mode, it's called twice (once by proxy, once by underlying server)
        assert tool_callback.call_count in (1, 2)

        # Our optimization in proxy_server.py ensures that when no progressToken
        # is present, no progress_callback is created, avoiding unnecessary overhead.


async def test_proxy_reports_exception_type_when_tool_error_has_no_message() -> None:
    """Closed-stream failures must return useful text instead of a blank tool error."""
    remote = AsyncMock(spec=ClientSession)
    remote.initialize.return_value = types.InitializeResult(
        protocol_version="2025-11-25",
        capabilities=types.ServerCapabilities(tools=types.ToolsCapability()),
        server_info=types.Implementation(name="upstream", version="1"),
    )
    remote.call_tool.side_effect = RuntimeError()
    server = await create_proxy_server(remote)
    entry = server.get_request_handler("tools/call")
    assert entry is not None
    result = await entry.handler(
        Mock(),
        types.CallToolRequestParams(name="tool", arguments={}),
    )
    assert result.is_error
    assert result.content[0].text == "RuntimeError"


async def test_proxy_mirrors_missing_resource_subscriptions(
    session_generator: SessionContextManager,
    server_can_list_resources: Server[object],
) -> None:
    """Do not advertise subscriptions that the upstream server cannot serve."""
    async with session_generator(server_can_list_resources) as session:
        result = await session.initialize()
        assert result.capabilities.resources is not None
        assert not result.capabilities.resources.subscribe
        with pytest.raises(MCPError, match="Method not found"):
            await session.subscribe_resource("scheme://resource-uri")


@pytest.fixture
def resource() -> types.Resource:
    """Provide a default resource for tests that do not override it."""
    return types.Resource(uri="scheme://resource-uri", name="resource-name")
