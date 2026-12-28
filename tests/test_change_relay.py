"""Tests that the client of a stdio proxy hears about changes on the remote server."""

from typing import Any

import anyio
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from mcp.server import NotificationOptions, Server, ServerRequestContext

from mcp_proxy.proxy_server import ChangeRelay, create_proxy_server
from tests.in_memory import create_connected_server_and_client_session, handles
from tests.test_reverse_client_cli import PATHS, Upstream, cli_parameters

URI = "memo://note"
CHANGES = [
    types.ResourceUpdatedNotification(params=types.ResourceUpdatedNotificationParams(uri=URI)),
    types.ResourceListChangedNotification(),
    types.ToolListChangedNotification(),
    types.PromptListChangedNotification(),
]


class ChangingServer(Server[Any]):
    """A server that sends `CHANGES` whenever its tool is called."""

    def __init__(self, options: NotificationOptions) -> None:
        """Create the server, which announces the list changes in `options`."""
        super().__init__("changing", version="1")
        self.options = options
        self.subscriptions: list[str] = []

        @handles(self, "tools/list")
        async def list_tools(_params: object) -> types.ListToolsResult:
            return types.ListToolsResult(
                tools=[types.Tool(name="change", input_schema={"type": "object"})]
            )

        @handles(self, "prompts/list")
        async def list_prompts(_params: object) -> types.ListPromptsResult:
            return types.ListPromptsResult(prompts=[])

        @handles(self, "resources/list")
        async def list_resources(_params: object) -> types.ListResourcesResult:
            return types.ListResourcesResult(resources=[types.Resource(uri=URI, name="note")])

        @handles(self, "resources/subscribe")
        async def subscribe(params: types.SubscribeRequestParams) -> types.EmptyResult:
            self.subscriptions.append(str(params.uri))
            return types.EmptyResult()

        async def change(
            ctx: ServerRequestContext[Any], _params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            for notification in CHANGES:
                await ctx.session.send_notification(notification)
            return types.CallToolResult(content=[])

        self.add_request_handler("tools/call", types.CallToolRequestParams, change)

    def create_initialization_options(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        """Announce the list changes, which transports leave out by default."""
        return super().create_initialization_options(self.options)


class Received:
    """The notifications that a client got."""

    def __init__(self) -> None:
        """Start without messages."""
        self.messages: list[object] = []
        self._arrived = anyio.Event()

    async def __call__(self, message: object) -> None:
        """Record one message."""
        self.messages.append(message)
        self._arrived.set()

    async def wait_for(self, count: int) -> list[object]:
        """Return the messages as soon as there are `count` of them."""
        while len(self.messages) < count:
            self._arrived = anyio.Event()
            await self._arrived.wait()
        return self.messages


@pytest.mark.parametrize("transport", PATHS)
async def test_changes_reach_the_stdio_client(transport: str) -> None:
    """A subscription through the CLI gets its updates, and lists that change are announced."""
    server = ChangingServer(NotificationOptions(True, True, True))  # noqa: FBT003
    received = Received()
    async with Upstream(server).serve() as url:
        with anyio.fail_after(20):
            async with (
                stdio_client(cli_parameters(url, transport)) as (read, write),
                ClientSession(read, write, message_handler=received) as session,
            ):
                capabilities = (await session.initialize()).capabilities
                await session.send_request(
                    types.SubscribeRequest(params=types.SubscribeRequestParams(uri=URI)),
                    types.EmptyResult,
                )
                await session.call_tool("change", {})
                messages = await received.wait_for(len(CHANGES))

    assert server.subscriptions == [URI]
    assert messages == CHANGES
    assert capabilities.resources == types.ResourcesCapability(subscribe=True, list_changed=True)
    assert capabilities.tools == types.ToolsCapability(list_changed=True)
    assert capabilities.prompts == types.PromptsCapability(list_changed=True)


@pytest.mark.parametrize("changed", ["prompts", "resources", "tools"])
async def test_only_the_changes_of_the_remote_server_are_announced(changed: str) -> None:
    """The proxy must not promise a notification that the remote server never sends."""
    server = ChangingServer(NotificationOptions(**{f"{changed}_changed": True}))
    relay = ChangeRelay()
    async with create_connected_server_and_client_session(server) as remote:
        app = await create_proxy_server(remote, change_relay=relay)

    capabilities = app.create_initialization_options(relay.notification_options).capabilities
    for name in ("prompts", "resources", "tools"):
        assert getattr(capabilities, name).list_changed is (name == changed)


async def test_only_changes_after_the_handshake_are_relayed() -> None:
    """Before it, the client has no lists. A log message could belong to another request."""
    log = types.LoggingMessageNotification(
        params=types.LoggingMessageNotificationParams(level="info", data="x")
    )
    relay = ChangeRelay()
    received = Received()
    async with create_connected_server_and_client_session(
        ChangingServer(NotificationOptions())
    ) as remote:
        app = await create_proxy_server(remote, change_relay=relay)
        await relay(CHANGES[0])
        async with create_connected_server_and_client_session(
            app, message_handler=received
        ) as client:
            await client.list_tools()
            for message in (log, ValueError("broken stream"), CHANGES[1]):
                await relay(message)
            with anyio.fail_after(5):
                assert await received.wait_for(1) == [CHANGES[1]]
