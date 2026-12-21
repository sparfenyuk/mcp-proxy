"""Create an MCP server that proxies requests through an MCP client.

This server is created independent of any transport mechanism.
"""

import contextlib
import json
import logging
import os
import typing as t

import anyio
from mcp import server, types
from mcp.client.session import ClientSession
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.exceptions import McpError
from mcp.shared.session import ProgressFnT

logger = logging.getLogger(__name__)

_ResultT = t.TypeVar(
    "_ResultT", types.GetPromptResult, types.ReadResourceResult, types.CompleteResult
)

# A human has to read an elicitation prompt, so this is generous. It must still be
# finite: a client that never answers would otherwise leave the tool call hanging
# forever rather than failing.
ELICITATION_TIMEOUT = float(os.environ.get("MCP_PROXY_ELICITATION_TIMEOUT", "300"))


class ElicitationRouter:
    """Relay an elicitation from a proxied server out to the connected client.

    An `elicitation/create` from the proxied server is a fresh request on its own
    session and carries no reference to the tool call that triggered it, so there is
    nothing to correlate on. The only unambiguous case is exactly one tool call in
    flight on this backend; with none or with several, routing would mean guessing
    which caller to ask, so this fails closed instead.

    It fails closed rather than declining. A decline means a human said no, and
    reporting a transport gap that way would let a tool that could not ask look
    exactly like one that was refused.

    Use one instance per proxied server: pass it as `ClientSession`'s
    `elicitation_callback`, and to `create_proxy_server`, which records the tool
    calls in flight on it.
    """

    def __init__(self, timeout: float = ELICITATION_TIMEOUT) -> None:
        """Build a router that waits `timeout` seconds for each client answer."""
        self._timeout = timeout
        self._inflight: list[t.Any] = []

    @contextlib.contextmanager
    def track(self, ctx: t.Any) -> t.Iterator[None]:  # noqa: ANN401
        """Record one server request context for as long as its tool call runs."""
        self._inflight.append(ctx)
        try:
            yield
        finally:
            self._inflight.remove(ctx)

    async def __call__(
        self,
        context: t.Any,  # noqa: ANN401, ARG002
        params: types.ElicitRequestParams,
    ) -> types.ElicitResult | types.ErrorData:
        """Forward one elicitation, or report why it could not be forwarded."""
        if len(self._inflight) != 1:
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=(
                    "elicitation could not be routed: "
                    f"{len(self._inflight)} tool calls in flight, expected exactly one"
                ),
            )
        ctx = self._inflight[0]
        related = str(ctx.request_id)
        logger.info("Forwarding elicitation to the client, related request %s", related)
        try:
            with anyio.fail_after(self._timeout):
                if isinstance(params, types.ElicitRequestFormParams):
                    schema = params.requestedSchema
                    if hasattr(schema, "model_dump"):
                        schema = schema.model_dump(by_alias=True, exclude_none=True)
                    form_result: types.ElicitResult = await ctx.session.elicit_form(
                        message=params.message,
                        requestedSchema=schema,
                        related_request_id=related,
                    )
                    return form_result
                if isinstance(params, types.ElicitRequestURLParams):
                    url_result: types.ElicitResult = await ctx.session.elicit_url(
                        message=params.message,
                        url=params.url,
                        elicitation_id=params.elicitationId,
                        related_request_id=related,
                    )
                    return url_result
        except TimeoutError:
            logger.warning("Elicitation timed out waiting for the client to respond")
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message="elicitation timed out waiting for the client to respond",
            )
        except Exception as exc:  # noqa: BLE001
            # Most likely the connected client never declared the elicitation capability.
            logger.warning("Elicitation could not be delivered to the client: %s", exc)
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"elicitation could not be delivered to the client: {exc}",
            )
        # Unreachable against today's two-member union, kept so a mode added by a
        # later SDK is reported rather than returning None.
        return types.ErrorData(  # type: ignore[unreachable]
            code=types.INVALID_PARAMS,
            message=f"unsupported elicitation mode: {type(params).__name__}",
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


async def create_proxy_server(  # noqa: C901, PLR0915
    remote_app: ClientSession,
    *,
    elicitation_router: ElicitationRouter | None = None,
) -> server.Server[object]:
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

                # Elicitation can arrive on any call, not only on one that asked for
                # progress, so this needs its own context. Absent (a direct call with
                # no server request in scope) just means there is nobody to ask.
                tracked: t.ContextManager[None] = contextlib.nullcontext()
                elicit_ctx = request_ctx.get(None)
                if elicitation_router is not None and elicit_ctx is not None:
                    tracked = elicitation_router.track(elicit_ctx)
                with tracked:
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
