"""Create an MCP server that proxies requests through an MCP client.

This server is created independent of any transport mechanism.
"""

import json
import logging
import typing as t

from mcp import server, types
from mcp.client.session import ClientSession
from mcp.server import ServerRequestContext
from mcp.shared.exceptions import MCPError

logger = logging.getLogger(__name__)


def _with_structured_content_text(result: types.CallToolResult) -> types.CallToolResult:
    if result.structured_content is not None and not any(
        isinstance(content, types.TextContent) and content.text.strip()
        for content in result.content
    ):
        return result.model_copy(
            update={
                "content": [
                    *result.content,
                    types.TextContent(
                        type="text",
                        text=json.dumps(result.structured_content, indent=2),
                    ),
                ],
            },
        )
    return result


# A 2026-07-28 client describes its own connection in every request. Remote connections use the
# initialize handshake, and such servers reject requests that carry these keys.
_CONNECTION_META_KEYS = frozenset(
    {
        types.PROTOCOL_VERSION_META_KEY,
        types.CLIENT_INFO_META_KEY,
        types.CLIENT_CAPABILITIES_META_KEY,
        types.LOG_LEVEL_META_KEY,
    },
)


def _remote_meta(meta: types.RequestParamsMeta | None) -> types.RequestParamsMeta | None:
    """Return the request metadata without the keys that describe the client's connection."""
    if meta is None:
        return None
    return t.cast(
        "types.RequestParamsMeta",
        {key: value for key, value in meta.items() if key not in _CONNECTION_META_KEYS},
    )


def _remote_page(params: types.PaginatedRequestParams) -> types.PaginatedRequestParams:
    return params.model_copy(update={"meta": _remote_meta(params.meta)})


async def create_proxy_server(remote_app: ClientSession) -> server.Server[object]:  # noqa: C901, PLR0915
    """Create a server instance from a remote app."""
    logger.debug("Sending initialization request to remote MCP server...")
    response = await remote_app.initialize()
    capabilities = response.capabilities

    logger.debug("Configuring proxied MCP server...")
    app: server.Server[object] = server.Server(
        name=response.server_info.name,
        version=response.server_info.version,
        instructions=response.instructions,
    )

    if capabilities.prompts:
        logger.debug("Capabilities: adding Prompts...")

        async def _list_prompts(
            _ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListPromptsResult:
            return await remote_app.list_prompts(params=_remote_page(params))

        app.add_request_handler("prompts/list", types.PaginatedRequestParams, _list_prompts)

        async def _get_prompt(
            _ctx: ServerRequestContext[t.Any],
            params: types.GetPromptRequestParams,
        ) -> types.GetPromptResult:
            return await remote_app.get_prompt(params.name, params.arguments)

        app.add_request_handler("prompts/get", types.GetPromptRequestParams, _get_prompt)

    if capabilities.resources:
        logger.debug("Capabilities: adding Resources...")

        async def _list_resources(
            _ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListResourcesResult:
            return await remote_app.list_resources(params=_remote_page(params))

        app.add_request_handler("resources/list", types.PaginatedRequestParams, _list_resources)

        async def _list_resource_templates(
            _ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListResourceTemplatesResult:
            return await remote_app.list_resource_templates(params=_remote_page(params))

        app.add_request_handler(
            "resources/templates/list", types.PaginatedRequestParams, _list_resource_templates
        )

        async def _read_resource(
            _ctx: ServerRequestContext[t.Any],
            params: types.ReadResourceRequestParams,
        ) -> types.ReadResourceResult:
            return await remote_app.read_resource(params.uri)

        app.add_request_handler("resources/read", types.ReadResourceRequestParams, _read_resource)

    if capabilities.logging:
        logger.debug("Capabilities: adding Logging...")

        async def _set_logging_level(
            _ctx: ServerRequestContext[t.Any],
            params: types.SetLevelRequestParams,
        ) -> types.EmptyResult:
            await remote_app.set_logging_level(params.level)
            return types.EmptyResult()

        app.add_request_handler("logging/setLevel", types.SetLevelRequestParams, _set_logging_level)

    # The SDK advertises `subscribe` whenever a handler exists, so mirror the remote server.
    if capabilities.resources and capabilities.resources.subscribe:
        logger.debug("Capabilities: adding Resource subscriptions...")

        async def _subscribe_resource(
            _ctx: ServerRequestContext[t.Any],
            params: types.SubscribeRequestParams,
        ) -> types.EmptyResult:
            await remote_app.subscribe_resource(params.uri)
            return types.EmptyResult()

        app.add_request_handler(
            "resources/subscribe", types.SubscribeRequestParams, _subscribe_resource
        )

        async def _unsubscribe_resource(
            _ctx: ServerRequestContext[t.Any],
            params: types.UnsubscribeRequestParams,
        ) -> types.EmptyResult:
            await remote_app.unsubscribe_resource(params.uri)
            return types.EmptyResult()

        app.add_request_handler(
            "resources/unsubscribe", types.UnsubscribeRequestParams, _unsubscribe_resource
        )

    if capabilities.tools:
        logger.debug("Capabilities: adding Tools...")

        async def _list_tools(
            _ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListToolsResult:
            return await remote_app.list_tools(params=_remote_page(params))

        app.add_request_handler("tools/list", types.PaginatedRequestParams, _list_tools)

        async def _call_tool(
            ctx: ServerRequestContext[t.Any],
            params: types.CallToolRequestParams,
        ) -> types.CallToolResult:
            try:
                # Only set up progress forwarding if a progress token is present
                progress_token = params.meta.get("progress_token") if params.meta else None
                progress_callback = None

                if progress_token is not None:
                    # Create progress forwarder callback
                    # Note: The callback receives individual parameters, not a
                    # ProgressNotificationParams object
                    async def progress_forwarder(
                        progress: float,
                        total: float | None,
                        message: str | None,
                    ) -> None:
                        # Forward progress notification back to parent via server session
                        await ctx.session.send_progress_notification(
                            progress_token=progress_token,
                            progress=progress,
                            total=total,
                            message=message,
                            related_request_id=str(ctx.request_id),
                        )

                    progress_callback = progress_forwarder

                result = await remote_app.call_tool(
                    params.name,
                    (params.arguments or {}),
                    meta=_remote_meta(params.meta),
                    progress_callback=progress_callback,
                )
                return _with_structured_content_text(result)
            except MCPError:
                raise
            except Exception as e:  # noqa: BLE001
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(e) or type(e).__name__)],
                    is_error=True,
                )

        app.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)

    async def _send_progress_notification(
        _ctx: ServerRequestContext[t.Any],
        params: types.ProgressNotificationParams,
    ) -> None:
        await remote_app.send_progress_notification(
            params.progress_token,
            params.progress,
            params.total,
            message=params.message,
        )

    app.add_notification_handler(
        "notifications/progress",
        types.ProgressNotificationParams,
        _send_progress_notification,
    )

    if capabilities.completions is not None:

        async def _complete(
            _ctx: ServerRequestContext[t.Any],
            params: types.CompleteRequestParams,
        ) -> types.CompleteResult:
            return await remote_app.complete(
                params.ref,
                params.argument.model_dump(),
                context_arguments=params.context.arguments if params.context else None,
            )

        app.add_request_handler("completion/complete", types.CompleteRequestParams, _complete)

    return app
