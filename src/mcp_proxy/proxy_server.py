"""Create an MCP server that proxies requests through an MCP client.

This server is created independent of any transport mechanism.
"""

import contextlib
import json
import logging
import math
import os
import typing as t

import anyio
from mcp import server, types
from mcp.client.session import ClientSession
from mcp.server import ServerRequestContext
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from .input_required import AskClient, PausableCalls, pausable_calls
from .reconnecting_session import list_tools_with_progress

logger = logging.getLogger(__name__)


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

    def __init__(self, timeout: float | None = None) -> None:
        """Build a router that waits `timeout` seconds for each client answer."""
        if timeout is None:
            timeout = float(os.environ.get("MCP_PROXY_ELICITATION_TIMEOUT", "300"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Elicitation timeout must be finite and positive")
        self._timeout = timeout
        self._inflight: list[tuple[t.Any, AskClient | None]] = []

    @property
    def timeout(self) -> float:
        """Seconds to wait for each client answer."""
        return self._timeout

    @contextlib.contextmanager
    def track(
        self,
        ctx: t.Any,  # noqa: ANN401
        ask: AskClient | None = None,
    ) -> t.Iterator[None]:
        """Record one server request context for as long as its tool call runs.

        `ask` replaces the request to the client where the client cannot receive one.
        """
        call = (ctx, ask)
        self._inflight.append(call)
        try:
            yield
        finally:
            self._inflight.remove(call)

    async def __call__(  # noqa: PLR0911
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
        ctx, ask = self._inflight[0]
        related = str(ctx.request_id)
        logger.info("Forwarding elicitation to the client, related request %s", related)
        try:
            with anyio.fail_after(self._timeout):
                if ask is not None:
                    return await ask(params)
                if isinstance(params, types.ElicitRequestFormParams):
                    schema = params.requested_schema
                    if hasattr(schema, "model_dump"):
                        schema = schema.model_dump(by_alias=True, exclude_none=True)
                    form_result: types.ElicitResult = await ctx.session.elicit_form(
                        message=params.message,
                        requested_schema=schema,
                        related_request_id=related,
                    )
                    return form_result
                if isinstance(params, types.ElicitRequestURLParams):
                    url_result: types.ElicitResult = await ctx.session.elicit_url(
                        message=params.message,
                        url=params.url,
                        elicitation_id=params.elicitation_id,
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


_CONNECTION_META_KEYS = frozenset(
    {
        types.PROTOCOL_VERSION_META_KEY,
        types.CLIENT_INFO_META_KEY,
        types.CLIENT_CAPABILITIES_META_KEY,
        types.LOG_LEVEL_META_KEY,
    }
)


def _remote_meta(meta: types.RequestParamsMeta | None) -> types.RequestParamsMeta | None:
    if meta is None:
        return None
    return t.cast(
        "types.RequestParamsMeta",
        {key: value for key, value in meta.items() if key not in _CONNECTION_META_KEYS},
    )


def _progress_forwarder(
    ctx: ServerRequestContext[t.Any],
    progress_token: str | int | None,
) -> ProgressFnT | None:
    if progress_token is None:
        return None

    async def forward_progress(progress: float, total: float | None, message: str | None) -> None:
        await ctx.session.send_progress_notification(
            progress_token=progress_token,
            progress=progress,
            total=total,
            message=message,
            related_request_id=str(ctx.request_id),
        )

    return forward_progress


_ResultT = t.TypeVar("_ResultT", bound=types.Result)


async def _forward_request(
    remote_app: ClientSession,
    ctx: ServerRequestContext[t.Any],
    request: types.ClientRequest,
    result_type: type[_ResultT],
) -> _ResultT:
    """Keep user metadata and forward progress while removing connection-only metadata."""
    params = request.params
    meta = _remote_meta(params.meta if params else None)
    if params is not None:
        request = request.model_copy(update={"params": params.model_copy(update={"meta": meta})})
    return await remote_app.send_request(
        request,
        result_type,
        progress_callback=_progress_forwarder(ctx, meta.get("progress_token") if meta else None),
    )


async def create_proxy_server(  # noqa: C901, PLR0915
    remote_app: ClientSession,
    *,
    elicitation_router: ElicitationRouter | None = None,
) -> server.Server[object]:
    """Adapt SDK v2 handlers while retaining handshake-era forwarding semantics.

    Based on AlexRobsonAngstrom's SDK v2 migration in PR #374.
    """
    response = await remote_app.initialize()
    capabilities = response.capabilities
    server_info = response.server_info

    @contextlib.asynccontextmanager
    async def _lifespan(_app: server.Server[object]) -> t.AsyncIterator[object]:
        if elicitation_router is None:
            yield None
            return
        async with pausable_calls(elicitation_router.timeout) as calls:
            yield calls

    app: server.Server[object] = server.Server(
        name=server_info.name,
        version=server_info.version,
        title=server_info.title,
        description=server_info.description,
        website_url=server_info.website_url,
        icons=server_info.icons,
        instructions=response.instructions,
        lifespan=_lifespan,
    )

    if capabilities.prompts:

        async def _list_prompts(
            ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListPromptsResult:
            return await _forward_request(
                remote_app, ctx, types.ListPromptsRequest(params=params), types.ListPromptsResult
            )

        app.add_request_handler("prompts/list", types.PaginatedRequestParams, _list_prompts)

        async def _get_prompt(
            ctx: ServerRequestContext[t.Any],
            params: types.GetPromptRequestParams,
        ) -> types.GetPromptResult:
            return await _forward_request(
                remote_app, ctx, types.GetPromptRequest(params=params), types.GetPromptResult
            )

        app.add_request_handler("prompts/get", types.GetPromptRequestParams, _get_prompt)

    if capabilities.resources:

        async def _list_resources(
            ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListResourcesResult:
            return await _forward_request(
                remote_app,
                ctx,
                types.ListResourcesRequest(params=params),
                types.ListResourcesResult,
            )

        app.add_request_handler("resources/list", types.PaginatedRequestParams, _list_resources)

        async def _list_resource_templates(
            ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams,
        ) -> types.ListResourceTemplatesResult:
            return await _forward_request(
                remote_app,
                ctx,
                types.ListResourceTemplatesRequest(params=params),
                types.ListResourceTemplatesResult,
            )

        app.add_request_handler(
            "resources/templates/list", types.PaginatedRequestParams, _list_resource_templates
        )

        async def _read_resource(
            ctx: ServerRequestContext[t.Any],
            params: types.ReadResourceRequestParams,
        ) -> types.ReadResourceResult:
            return await _forward_request(
                remote_app, ctx, types.ReadResourceRequest(params=params), types.ReadResourceResult
            )

        app.add_request_handler("resources/read", types.ReadResourceRequestParams, _read_resource)

    if capabilities.logging:

        async def _set_logging_level(
            ctx: ServerRequestContext[t.Any],
            params: types.SetLevelRequestParams,
        ) -> types.EmptyResult:
            return await _forward_request(
                remote_app, ctx, types.SetLevelRequest(params=params), types.EmptyResult
            )

        app.add_request_handler("logging/setLevel", types.SetLevelRequestParams, _set_logging_level)

    if capabilities.resources and capabilities.resources.subscribe:

        async def _subscribe_resource(
            ctx: ServerRequestContext[t.Any],
            params: types.SubscribeRequestParams,
        ) -> types.EmptyResult:
            return await _forward_request(
                remote_app, ctx, types.SubscribeRequest(params=params), types.EmptyResult
            )

        app.add_request_handler(
            "resources/subscribe", types.SubscribeRequestParams, _subscribe_resource
        )

        async def _unsubscribe_resource(
            ctx: ServerRequestContext[t.Any],
            params: types.UnsubscribeRequestParams,
        ) -> types.EmptyResult:
            return await _forward_request(
                remote_app, ctx, types.UnsubscribeRequest(params=params), types.EmptyResult
            )

        app.add_request_handler(
            "resources/unsubscribe", types.UnsubscribeRequestParams, _unsubscribe_resource
        )

    if capabilities.tools:

        async def _list_tools(
            ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams | None,
        ) -> types.ListToolsResult:
            if params is None:
                return await remote_app.list_tools()
            meta = _remote_meta(params.meta)
            params = params.model_copy(update={"meta": meta})
            callback = _progress_forwarder(ctx, meta.get("progress_token") if meta else None)
            if callback is None:
                return await remote_app.list_tools(params=params)
            return await list_tools_with_progress(remote_app, params, callback)

        async def _list_tools_while_paused(
            ctx: ServerRequestContext[t.Any],
            params: types.PaginatedRequestParams | None,
        ) -> types.ListToolsResult:
            calls: PausableCalls = ctx.lifespan_context
            return await calls.list_tools(ctx, params, _list_tools)

        app.add_request_handler(
            "tools/list",
            types.PaginatedRequestParams,
            _list_tools_while_paused if elicitation_router else _list_tools,
        )

        async def _call_tool(
            ctx: ServerRequestContext[t.Any],
            params: types.CallToolRequestParams,
        ) -> types.CallToolResult | types.InputRequiredResult:
            meta = _remote_meta(params.meta)

            async def run(
                ask: AskClient | None, progress: ProgressFnT | None
            ) -> types.CallToolResult:
                try:
                    tracked = (
                        elicitation_router.track(ctx, ask)
                        if elicitation_router
                        else contextlib.nullcontext()
                    )
                    with tracked:
                        result = await remote_app.call_tool(
                            params.name,
                            params.arguments or {},
                            meta=meta,
                            progress_callback=progress,
                        )
                    return _with_structured_content_text(result)
                except MCPError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    text = str(exc) or type(exc).__name__
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=text)],
                        is_error=True,
                    )

            progress = _progress_forwarder(ctx, meta.get("progress_token") if meta else None)
            if elicitation_router and ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
                calls: PausableCalls = ctx.lifespan_context
                return await calls.handle(ctx, params, run, progress)
            return await run(None, progress)

        app.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)

    if capabilities.completions is not None:

        async def _complete(
            ctx: ServerRequestContext[t.Any],
            params: types.CompleteRequestParams,
        ) -> types.CompleteResult:
            return await _forward_request(
                remote_app, ctx, types.CompleteRequest(params=params), types.CompleteResult
            )

        app.add_request_handler("completion/complete", types.CompleteRequestParams, _complete)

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
    return app
