"""Create an MCP server that proxies requests through an MCP client.

This server is created independent of any transport mechanism.
"""

import json
import logging
import typing as t

from mcp import server, types
from mcp.client.session import ClientSession
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.exceptions import McpError
from mcp.shared.session import ProgressFnT

logger = logging.getLogger(__name__)

_ResultT = t.TypeVar(
    "_ResultT", types.GetPromptResult, types.ReadResourceResult, types.CompleteResult
)


def _with_structured_content_text(result: types.CallToolResult) -> types.CallToolResult:
    if result.structuredContent is not None and not any(
        isinstance(content, types.TextContent) and content.text.strip()
        for content in result.content
    ):
        return result.model_copy(
            update={
                "content": [
                    *result.content,
                    types.TextContent(
                        type="text",
                        text=json.dumps(result.structuredContent, indent=2),
                    ),
                ],
            },
        )
    return result


def _progress_forwarder(progress_token: str | int | None) -> ProgressFnT | None:
    """Return a callback relaying upstream progress to the client that sent ``progress_token``."""
    if progress_token is None:
        return None

    # Get request context to access server session for progress forwarding
    ctx = request_ctx.get()

    # Note: The callback receives individual parameters, not a
    # ProgressNotificationParams object
    async def forward_progress(progress: float, total: float | None, message: str | None) -> None:
        # Forward progress notification back to parent via server session
        await ctx.session.send_progress_notification(
            progress_token=progress_token,
            progress=progress,
            total=total,
            message=message,
            related_request_id=str(ctx.request_id),
        )

    return forward_progress


async def _forward_request(
    remote_app: ClientSession,
    req: types.GetPromptRequest | types.ReadResourceRequest | types.CompleteRequest,
    result_type: type[_ResultT],
) -> types.ServerResult:
    """Forward a request with its ``_meta``, which the typed ``ClientSession`` methods drop.

    ``req`` must be built from the received params: the received request itself also holds the
    client's JSON-RPC id.
    """
    meta = req.params.meta
    result = await remote_app.send_request(
        types.ClientRequest(req),
        result_type,
        # The SDK replaces the client's progress token with one unique to the upstream session
        progress_callback=_progress_forwarder(meta.progressToken if meta else None),
    )
    return types.ServerResult(result)


async def create_proxy_server(remote_app: ClientSession) -> server.Server[object]:  # noqa: C901, PLR0915
    """Create a server instance from a remote app."""
    logger.debug("Sending initialization request to remote MCP server...")
    response = await remote_app.initialize()
    capabilities = response.capabilities

    logger.debug("Configuring proxied MCP server...")
    app: server.Server[object] = server.Server(
        name=response.serverInfo.name,
        version=response.serverInfo.version,
        instructions=response.instructions,
    )

    if capabilities.prompts:
        logger.debug("Capabilities: adding Prompts...")

        async def _list_prompts(req: types.ListPromptsRequest) -> types.ServerResult:
            result = await remote_app.list_prompts(params=req.params)
            return types.ServerResult(result)

        app.request_handlers[types.ListPromptsRequest] = _list_prompts

        async def _get_prompt(req: types.GetPromptRequest) -> types.ServerResult:
            return await _forward_request(
                remote_app, types.GetPromptRequest(params=req.params), types.GetPromptResult
            )

        app.request_handlers[types.GetPromptRequest] = _get_prompt

    if capabilities.resources:
        logger.debug("Capabilities: adding Resources...")

        async def _list_resources(req: types.ListResourcesRequest) -> types.ServerResult:
            result = await remote_app.list_resources(params=req.params)
            return types.ServerResult(result)

        app.request_handlers[types.ListResourcesRequest] = _list_resources

        async def _list_resource_templates(
            req: types.ListResourceTemplatesRequest,
        ) -> types.ServerResult:
            result = await remote_app.list_resource_templates(params=req.params)
            return types.ServerResult(result)

        app.request_handlers[types.ListResourceTemplatesRequest] = _list_resource_templates

        async def _read_resource(req: types.ReadResourceRequest) -> types.ServerResult:
            return await _forward_request(
                remote_app, types.ReadResourceRequest(params=req.params), types.ReadResourceResult
            )

        app.request_handlers[types.ReadResourceRequest] = _read_resource

    if capabilities.logging:
        logger.debug("Capabilities: adding Logging...")

        async def _set_logging_level(req: types.SetLevelRequest) -> types.ServerResult:
            await remote_app.set_logging_level(req.params.level)
            return types.ServerResult(types.EmptyResult())

        app.request_handlers[types.SetLevelRequest] = _set_logging_level

    if capabilities.resources:
        logger.debug("Capabilities: adding Resources...")

        async def _subscribe_resource(req: types.SubscribeRequest) -> types.ServerResult:
            await remote_app.subscribe_resource(req.params.uri)
            return types.ServerResult(types.EmptyResult())

        app.request_handlers[types.SubscribeRequest] = _subscribe_resource

        async def _unsubscribe_resource(req: types.UnsubscribeRequest) -> types.ServerResult:
            await remote_app.unsubscribe_resource(req.params.uri)
            return types.ServerResult(types.EmptyResult())

        app.request_handlers[types.UnsubscribeRequest] = _unsubscribe_resource

    if capabilities.tools:
        logger.debug("Capabilities: adding Tools...")

        async def _list_tools(req: t.Any) -> types.ServerResult:  # noqa: ANN401
            tools = await remote_app.list_tools(
                params=req.params if req is not None else None,
            )
            return types.ServerResult(tools)

        app.request_handlers[types.ListToolsRequest] = _list_tools

        async def _call_tool(req: types.CallToolRequest) -> types.ServerResult:
            try:
                # Convert meta to dict if present (required for TypedDict compatibility)
                meta_dict = dict(req.params.meta) if req.params.meta else None

                # Only set up progress forwarding if progressToken is present
                progress_token = meta_dict.get("progressToken") if meta_dict else None

                result = await remote_app.call_tool(
                    req.params.name,
                    (req.params.arguments or {}),
                    meta=meta_dict,
                    progress_callback=_progress_forwarder(progress_token),
                )
                return types.ServerResult(_with_structured_content_text(result))
            except McpError:
                raise
            except Exception as e:  # noqa: BLE001
                return types.ServerResult(
                    types.CallToolResult(
                        content=[types.TextContent(type="text", text=str(e) or type(e).__name__)],
                        isError=True,
                    ),
                )

        app.request_handlers[types.CallToolRequest] = _call_tool

    async def _send_progress_notification(req: types.ProgressNotification) -> None:
        await remote_app.send_progress_notification(
            req.params.progressToken,
            req.params.progress,
            req.params.total,
            message=req.params.message,
        )

    app.notification_handlers[types.ProgressNotification] = _send_progress_notification

    if capabilities.completions is not None:

        async def _complete(req: types.CompleteRequest) -> types.ServerResult:
            return await _forward_request(
                remote_app, types.CompleteRequest(params=req.params), types.CompleteResult
            )

        app.request_handlers[types.CompleteRequest] = _complete

    return app
