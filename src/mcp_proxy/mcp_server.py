"""Create a local SSE server that proxies requests to a stdio MCP server."""

import asyncio
import contextlib
import hmac
import logging
import math
import os
import signal
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import FrameType
from typing import Any, Final, Literal
from urllib.parse import SplitResult, urlsplit

import anyio
import uvicorn
from anyio.streams.memory import MemoryObjectSendStream
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server import Server as MCPServerSDK  # Renamed to avoid conflict
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.types import Receive, Scope, Send

from .proxy_server import ElicitationRouter, create_proxy_server

logger = logging.getLogger(__name__)

DEFAULT_EXPOSE_HEADERS: Final[tuple[str, ...]] = ("mcp-session-id",)
_LOOPBACK_HOSTS: Final[tuple[str, ...]] = ("localhost", "127.0.0.1", "[::1]")
# These identify bind values that must not imply trusted Host authorities.
_WILDCARD_BIND_HOSTS: Final[frozenset[str]] = frozenset({"0.0.0.0", "::"})  # noqa: S104
_CONTROL_CHAR_START: Final[int] = 32
_DELETE_CHAR: Final[int] = 127
_MAX_PORT: Final[int] = 65535
_HTTP_DEFAULT_PORT: Final[int] = 80
_HOST_REJECTION_STATUS: Final[int] = 421
_ORIGIN_REJECTION_STATUS: Final[int] = 403
_BEARER_TOKEN_CHARS: Final[bytes] = (
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~+/"
)


def _default_expose_headers() -> list[str]:
    return list(DEFAULT_EXPOSE_HEADERS)


@dataclass
class MCPServerSettings:
    """Settings for the MCP server."""

    bind_host: str
    port: int
    stateless: bool = False
    allow_origins: list[str] | None = None
    expose_headers: list[str] = field(default_factory=_default_expose_headers)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    allowed_hosts: list[str] | None = None
    initialization_timeout: float | None = None
    auth_bearer_token: str | None = None
    # Appended rather than placed next to `stateless` so that existing positional
    # construction of this dataclass keeps working.
    json_response: bool = True
    # "sdk" preserves the SDK's defaults; None explicitly disables a limit.
    session_idle_timeout: float | None | Literal["sdk"] = "sdk"
    max_sessions: int | None | Literal["sdk"] = "sdk"
    parallel_named_startup: bool = False


def _valid_bearer_token_bytes(token: bytes) -> bool:
    token_chars, separator, padding = token.partition(b"=")
    return (
        bool(token_chars)
        and all(character in _BEARER_TOKEN_CHARS for character in token_chars)
        and (not separator or all(character == ord("=") for character in padding))
    )


def _valid_bearer_token(token: str) -> bool:
    try:
        token_bytes = token.encode("ascii")
    except UnicodeEncodeError:
        return False
    return _valid_bearer_token_bytes(token_bytes)


def _has_whitespace_or_control(value: str) -> bool:
    return any(
        character.isspace()
        or ord(character) < _CONTROL_CHAR_START
        or ord(character) == _DELETE_CHAR
        for character in value
    )


def _valid_wildcard_port(value: str, allow_wildcard_port: bool) -> bool:
    if "*" not in value:
        return True
    return allow_wildcard_port and value.endswith(":*") and value.count("*") == 1


def _valid_authority_host(authority: str, hostname: str | None, netloc: str) -> bool:
    return hostname is not None and netloc == authority


def _valid_authority_port(port: int | None) -> bool:
    return port is None or 1 <= port <= _MAX_PORT


def _valid_parsed_authority(authority: str) -> bool:
    try:
        parsed = urlsplit(f"//{authority}")
        port = parsed.port
    except ValueError:
        return False
    return (
        _valid_authority_host(authority, parsed.hostname, parsed.netloc)
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
        and _valid_authority_port(port)
    )


def _valid_authority(value: str, *, allow_wildcard_port: bool = False) -> bool:
    """Accept one host authority, with an optional terminal wildcard port for policy entries."""
    if not value or value != value.strip() or _has_whitespace_or_control(value):
        return False
    wildcard_port = value.endswith(":*")
    if not _valid_wildcard_port(value, allow_wildcard_port):
        return False
    authority = value[:-2] if wildcard_port else value
    if (
        not authority
        or authority.endswith(":")
        or any(character in authority for character in ",/@?#\\")
    ):
        return False
    return _valid_parsed_authority(authority)


def _valid_origin_components(parsed: SplitResult) -> bool:
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.netloc)
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
        and _valid_authority(parsed.netloc)
    )


def _valid_origin(value: str) -> bool:
    """Accept a serialized HTTP Origin value or the opaque ``null`` origin."""
    if value == "null":
        return True
    if "?" in value or "#" in value or value != value.strip() or _has_whitespace_or_control(value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return _valid_origin_components(parsed)


def _bracket_host(host: str) -> str:
    """Format raw IPv6 bind addresses for Host and Origin authorities."""
    return f"[{host}]" if ":" in host else host


def _configured_bind_authorities(
    settings: MCPServerSettings,
) -> tuple[list[str], list[str]]:
    """Return Host and Origin entries implied by one concrete bind address."""
    bind_host = settings.bind_host.strip("[]")
    if bind_host in _WILDCARD_BIND_HOSTS:
        return [], []

    formatted_host = _bracket_host(bind_host)
    bind_port = ":*" if settings.port == 0 else f":{settings.port}"
    if not _valid_authority(formatted_host) or not _valid_authority(
        f"{formatted_host}{bind_port}",
        allow_wildcard_port=True,
    ):
        message = f"Invalid server bind host: {settings.bind_host!r}"
        raise ValueError(message)

    allowed_hosts = [formatted_host, f"{formatted_host}{bind_port}"]
    allowed_origins = [f"http://{formatted_host}{bind_port}"]
    if settings.port == _HTTP_DEFAULT_PORT:
        allowed_origins.append(f"http://{formatted_host}")
    return allowed_hosts, allowed_origins


def _configured_allowed_hosts(hosts: list[str] | None) -> list[str]:
    allowed_hosts = []
    for host in hosts or []:
        if not _valid_authority(host, allow_wildcard_port=True):
            message = f"Invalid allowed Host authority: {host!r}"
            raise ValueError(message)
        allowed_hosts.append(host)
    return allowed_hosts


def _configured_allowed_origins(
    origins: list[str] | None,
    allowed_origins: list[str],
) -> list[str]:
    for origin in origins or []:
        if origin not in {"*", "null"} and not _valid_origin(origin):
            message = f"Invalid allowed Origin: {origin!r}"
            raise ValueError(message)
        if origin not in allowed_origins:
            allowed_origins.append(origin)
    return allowed_origins


def _create_transport_security_settings(
    settings: MCPServerSettings,
) -> TransportSecuritySettings:
    """Build and validate the authority policy before any backend process starts."""
    if not 0 <= settings.port <= _MAX_PORT:
        raise ValueError("Server port must be between 0 and 65535")

    allowed_hosts = [authority for host in _LOOPBACK_HOSTS for authority in (host, f"{host}:*")]
    allowed_origins = [
        f"{scheme}://{host}{port}"
        for host in _LOOPBACK_HOSTS
        for scheme in ("http", "https")
        for port in ("", ":*")
    ]

    bind_hosts, bind_origins = _configured_bind_authorities(settings)
    allowed_hosts.extend(bind_hosts)
    allowed_origins.extend(bind_origins)
    allowed_hosts.extend(_configured_allowed_hosts(settings.allowed_hosts))
    _configured_allowed_origins(settings.allow_origins, allowed_origins)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def _allows_any_origin(settings: MCPServerSettings) -> bool:
    return bool(settings.allow_origins and "*" in settings.allow_origins)


def _authority_headers(headers: list[tuple[bytes, bytes]]) -> tuple[list[str], list[str]]:
    hosts = [value.decode("latin-1") for name, value in headers if name.lower() == b"host"]
    origins = [value.decode("latin-1") for name, value in headers if name.lower() == b"origin"]
    return hosts, origins


def _authority_rejection_status(hosts: list[str], origins: list[str]) -> int | None:
    if len(hosts) != 1 or not _valid_authority(hosts[0]):
        return _HOST_REJECTION_STATUS
    if len(origins) > 1 or (origins and not _valid_origin(origins[0])):
        return _ORIGIN_REJECTION_STATUS
    return None


class _TransportSecurityAdapter:
    """Validate all HTTP authority headers before CORS, routing, or request reads."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        settings: TransportSecuritySettings,
        *,
        allow_any_origin: bool,
    ) -> None:
        self.app = app
        self.validator = TransportSecurityMiddleware(settings)
        self.allow_any_origin = allow_any_origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return None

        headers = scope.get("headers", [])
        hosts, origins = _authority_headers(headers)
        rejection_status = _authority_rejection_status(hosts, origins)
        if rejection_status == _HOST_REJECTION_STATUS:
            rejection = Response("Invalid Host header", status_code=_HOST_REJECTION_STATUS)
            return await rejection(scope, receive, send)
        if rejection_status == _ORIGIN_REJECTION_STATUS:
            rejection = Response("Invalid Origin header", status_code=_ORIGIN_REJECTION_STATUS)
            return await rejection(scope, receive, send)

        validation_scope = scope
        if self.allow_any_origin and origins:
            validation_scope = dict(scope)
            validation_scope["headers"] = [
                (name, value) for name, value in headers if name.lower() != b"origin"
            ]

        is_post = False
        response = await self.validator.validate_request(
            Request(validation_scope),
            is_post=is_post,
        )
        if response is not None:
            return await response(scope, receive, send)
        await self.app(scope, receive, send)
        return None


class _BearerAuthMiddleware:
    """Require one valid shared Bearer credential on every HTTP request."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        token: str,
    ) -> None:
        self.app = app
        self.token = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        authorization = [
            value for name, value in scope.get("headers", []) if name.lower() == b"authorization"
        ]
        if len(authorization) != 1 or not self._matches(authorization[0]):
            response = Response(
                "" if scope["method"] == "HEAD" else "Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="mcp-proxy"'},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _matches(self, authorization: bytes) -> bool:
        scheme, separator, token = authorization.partition(b" ")
        if scheme.lower() != b"bearer" or not separator:
            return False
        token = token.lstrip(b" ")
        return _valid_bearer_token_bytes(token) and hmac.compare_digest(token, self.token)


# To store last activity for multiple servers if needed, though status endpoint is global for now.
_global_status: dict[str, Any] = {
    "api_last_activity": datetime.now(UTC).isoformat(),
    "active_sse_connections": 0,
    "server_instances": {},  # Could be used to store per-instance status later
}


def _update_global_activity() -> None:
    _global_status["api_last_activity"] = datetime.now(UTC).isoformat()


class _ASGIEndpointAdapter:
    """Wrap a coroutine function into an ASGI application."""

    def __init__(self, endpoint: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self._endpoint = endpoint

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._endpoint(scope, receive, send)


HTTP_METHODS = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"]


async def _handle_status(_: Request) -> Response:
    """Global health check and service usage monitoring endpoint."""
    return JSONResponse(_global_status)


async def _handle_healthz(_: Request) -> Response:
    """Respond to a transport liveness probe without allocating an MCP session."""
    return Response(status_code=204)


def _session_manager_options(
    *,
    stateless_instance: bool,
    session_idle_timeout: float | None | Literal["sdk"],
    max_sessions: int | None | Literal["sdk"],
) -> dict[str, Any]:
    """Forward only explicit stateful session-limit overrides to the SDK."""
    if stateless_instance:
        if session_idle_timeout != "sdk" or max_sessions != "sdk":
            logger.warning("Session limits have no effect in stateless mode")
        return {}
    options: dict[str, Any] = {}
    if session_idle_timeout != "sdk":
        options["session_idle_timeout"] = session_idle_timeout
    if max_sessions != "sdk":
        options["max_sessions"] = max_sessions
    return options


def create_single_instance_routes(
    mcp_server_instance: MCPServerSDK[object],
    *,
    stateless_instance: bool,
    json_response: bool = True,
    session_idle_timeout: float | None | Literal["sdk"] = "sdk",
    max_sessions: int | None | Literal["sdk"] = "sdk",
) -> tuple[list[BaseRoute], StreamableHTTPSessionManager]:  # Return the manager itself
    """Create Starlette routes and the HTTP session manager for a single MCP server instance."""
    logger.debug(
        "Creating routes for a single MCP server instance (stateless: %s)",
        stateless_instance,
    )

    sse_transport = SseServerTransport("/messages/")
    manager_options = _session_manager_options(
        stateless_instance=stateless_instance,
        session_idle_timeout=session_idle_timeout,
        max_sessions=max_sessions,
    )
    http_session_manager = StreamableHTTPSessionManager(
        app=mcp_server_instance,
        event_store=None,
        json_response=json_response,
        stateless=stateless_instance,
        **manager_options,
    )

    async def handle_sse_instance(request: Request) -> Response:
        try:
            async with sse_transport.connect_sse(
                request.scope,
                request.receive,
                request._send,  # noqa: SLF001
            ) as (read_stream, write_stream):
                _update_global_activity()
                _global_status["active_sse_connections"] += 1
                try:
                    await mcp_server_instance.run(
                        read_stream,
                        write_stream,
                        mcp_server_instance.create_initialization_options(),
                    )
                finally:
                    _global_status["active_sse_connections"] -= 1
        except Exception:  # noqa: BLE001
            # SSE response already started — cannot send HTTP error response.
            # Log and let the connection close gracefully.
            logger.warning(
                "SSE connection for '%s' terminated with error (upstream disconnect?)",
                mcp_server_instance.name,
                exc_info=True,
            )
        return Response()

    async def handle_streamable_http_instance(scope: Scope, receive: Receive, send: Send) -> None:
        _update_global_activity()
        updated_scope = scope
        if scope.get("type") == "http":
            path = scope.get("path", "")
            if path and path.rstrip("/") == "/mcp" and not path.endswith("/"):
                updated_scope = dict(scope)
                normalized_path = path + "/"
                logger.debug(
                    "Normalized request path from '%s' to '%s' without redirect",
                    path,
                    normalized_path,
                )
                updated_scope["path"] = normalized_path

                raw_path = scope.get("raw_path")
                if raw_path:
                    if b"?" in raw_path:
                        path_part, query_part = raw_path.split(b"?", 1)
                        updated_scope["raw_path"] = path_part.rstrip(b"/") + b"/?" + query_part
                    else:
                        updated_scope["raw_path"] = raw_path.rstrip(b"/") + b"/"

        await http_session_manager.handle_request(updated_scope, receive, send)

    routes = [
        Route("/healthz", endpoint=_handle_healthz, methods=["GET", "HEAD"]),
        Route(
            "/mcp",
            endpoint=_ASGIEndpointAdapter(handle_streamable_http_instance),
            methods=HTTP_METHODS,
            include_in_schema=False,
        ),
        Mount("/mcp", app=handle_streamable_http_instance),
        Route("/sse", endpoint=handle_sse_instance),
        Mount("/messages/", app=sse_transport.handle_post_message),
    ]
    return routes, http_session_manager


class _StdioExitWatch:
    """Stop the proxy only when an active stdio server exits."""

    def __init__(self) -> None:
        self.http_server: uvicorn.Server | None = None
        self.exited: set[str | None] = set()
        self.starting: set[str | None] = set()
        self.startup_exited: set[str | None] = set()
        self.active: set[str | None] = set()
        self.closing: set[str | None] = set()
        self.startup_cancel_scope: anyio.CancelScope | None = None
        self.startup_stages: dict[str | None, str] = {}

    def begin(self, identity: str | None) -> None:
        self.starting.add(identity)
        self.startup_exited.discard(identity)
        self.startup_stages[identity] = "spawn"

    def set_stage(self, identity: str | None, stage: str) -> None:
        self.startup_stages[identity] = stage

    def stage(self, identity: str | None) -> str:
        return self.startup_stages.get(identity, "spawn")

    def activate(self, identity: str | None) -> None:
        if identity in self.startup_exited:
            raise _StdioCandidateExitedError
        self.starting.discard(identity)
        self.active.add(identity)

    def abandon(self, identity: str | None) -> None:
        self.starting.discard(identity)
        self.startup_exited.discard(identity)
        self.startup_stages.pop(identity, None)

    @contextlib.asynccontextmanager
    async def client(
        self, params: StdioServerParameters, identity: str | None
    ) -> AsyncIterator[tuple[Any, Any]]:
        """Like stdio_client, but notice when the server's stdout closes."""
        cancellation: BaseException | None = None
        with anyio.CancelScope() as cleanup_scope:
            async with stdio_client(params) as (read_stream, write_stream):
                send, receive = anyio.create_memory_object_stream[Any](0)

                async def forward() -> None:
                    async with send:
                        try:
                            async for message in read_stream:
                                await send.send(message)
                        except anyio.BrokenResourceError:
                            return  # the session stopped reading: we are shutting down
                    self._on_exit(identity)

                try:
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(forward)
                        try:
                            yield receive, write_stream
                        finally:
                            self.closing.add(identity)
                            tg.cancel_scope.cancel()
                except anyio.get_cancelled_exc_class() as exc:
                    if os.name != "posix":
                        raise
                    cancellation = exc
                    cleanup_scope.shield = True

        if cancellation is not None:
            raise cancellation

    def _on_exit(self, identity: str | None) -> None:
        if identity in self.closing or (
            self.http_server is not None and self.http_server.should_exit
        ):
            return  # already shutting down (e.g. Ctrl+C), which stops the stdio server too
        if identity in self.starting:
            self.startup_exited.add(identity)
            return
        if identity not in self.active:
            return
        display_name = "default" if identity is None else identity
        logger.error("Stdio server '%s' exited, shutting down", display_name)
        self.exited.add(identity)
        if self.http_server is not None:
            self.http_server.should_exit = True
            # Don't let a client's open connection keep a proxy with a dead server running.
            self.http_server.config.timeout_graceful_shutdown = 5
        elif self.startup_cancel_scope is not None:
            self.startup_cancel_scope.cancel()

    def attach(self, http_server: uvicorn.Server) -> None:
        """Stop this server when a stdio server exits, or right away if one already has."""
        self.http_server = http_server
        http_server.should_exit = bool(self.exited)

    def exit_if_exited(self) -> None:
        """Exit non-zero if a stdio server exited, so a supervisor restarts the proxy."""
        if self.exited:
            sys.exit(1)


async def _prepare_stdio_server_routes(
    stack: contextlib.AsyncExitStack,
    stdio_exit: _StdioExitWatch,
    params: StdioServerParameters,
    settings: MCPServerSettings,
    identity: str | None,
) -> list[BaseRoute]:
    """Prepare one stdio backend and register its lifetimes on the supplied stack."""
    stdio_exit.begin(identity)
    stdio_streams = await stack.enter_async_context(stdio_exit.client(params, identity))
    stdio_exit.set_stage(identity, "session")
    # Only wire elicitation when the response stream stays open. In json_response
    # mode the POST returns one buffered body, so a request the proxied server makes
    # mid-tool-call cannot reach the client; advertising a capability that cannot be
    # delivered would turn a server's non-interactive fallback into a hang.
    elicitation_router = ElicitationRouter() if not settings.json_response else None
    session = await stack.enter_async_context(
        ClientSession(*stdio_streams, elicitation_callback=elicitation_router),
    )
    stdio_exit.set_stage(identity, "initialize")
    with anyio.fail_after(settings.initialization_timeout):
        proxy = await create_proxy_server(session, elicitation_router=elicitation_router)

    stdio_exit.set_stage(identity, "routes")
    instance_routes, http_manager = create_single_instance_routes(
        proxy,
        stateless_instance=settings.stateless,
        json_response=settings.json_response,
        session_idle_timeout=settings.session_idle_timeout,
        max_sessions=settings.max_sessions,
    )
    stdio_exit.set_stage(identity, "manager")
    await stack.enter_async_context(http_manager.run())
    stdio_exit.activate(identity)
    return instance_routes


class _StdioCandidateExitedError(Exception):
    """A stdio process closed before its startup attempt was activated."""


class _StdioStartupFailureError(Exception):
    """A named stdio backend failed at a supported startup boundary."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def _named_startup_failure_category(error: BaseException, stage: str) -> str | None:
    if isinstance(error, _StdioCandidateExitedError):
        return "child exited during startup"
    if stage == "spawn" and isinstance(error, OSError) and not isinstance(error, TimeoutError):
        return "spawn"
    if stage == "initialize":
        if isinstance(error, TimeoutError):
            return "initialization timeout"
        if isinstance(error, MCPError):
            return "initialization"
    return None


async def _prepare_named_stdio_server_routes(
    stack: contextlib.AsyncExitStack,
    stdio_exit: _StdioExitWatch,
    params: StdioServerParameters,
    settings: MCPServerSettings,
    name: str,
) -> list[BaseRoute]:
    """Prepare a named backend privately and transfer its exits only on success."""
    attempt_stack = contextlib.AsyncExitStack()
    try:
        instance_routes = await _prepare_stdio_server_routes(
            attempt_stack,
            stdio_exit,
            params,
            settings,
            name,
        )
    except BaseException as error:
        stage = stdio_exit.stage(name)
        try:
            await attempt_stack.aclose()
        finally:
            stdio_exit.abandon(name)
        category = _named_startup_failure_category(error, stage)
        if category is not None:
            raise _StdioStartupFailureError(category) from None
        raise
    stack.push_async_exit(attempt_stack.pop_all())
    return instance_routes


def _log_server_urls(
    settings: MCPServerSettings,
    default_server_params: StdioServerParameters | None,
    active_named_server_params: dict[str, StdioServerParameters],
) -> None:
    """Log the SSE and StreamableHTTP endpoints for active backends."""
    dynamic_port = settings.port == 0
    base_url = (
        ""
        if dynamic_port
        else f"http://{_bracket_host(settings.bind_host.strip('[]'))}:{settings.port}"
    )
    prefixes = [""] if default_server_params else []
    prefixes.extend(f"/servers/{name}" for name in active_named_server_params)
    if not prefixes:
        return

    if dynamic_port:
        logger.info(
            "The server is using an ephemeral port; combine these endpoint paths "
            "with the Uvicorn listening address."
        )

    for header, path in (
        ("Serving MCP Servers via SSE:", "/sse"),
        ("Serving MCP Servers via StreamableHTTP:", "/mcp"),
    ):
        logger.info(header)
        for prefix in prefixes:
            logger.info("  - %s", f"{base_url}{prefix}{path}")


def _server_status_key(identity: str | None, has_default_name_collision: bool) -> str:
    if has_default_name_collision:
        return "/" if identity is None else f"/servers/{identity}"
    return "default" if identity is None else identity


@contextlib.contextmanager
def _capture_sigterm(on_signal: Callable[[], None]) -> Iterator[None]:
    """Keep SIGTERM from killing the process before its stdio children close.

    Uvicorn restores the original SIGTERM handler and re-raises the signal
    from ``serve()``. The default action would kill the process while the
    transport exit stack is still unwinding, so the stdio children never
    receive their termination. The installed handler only records the signal
    (and stops startup), leaving the exit stack to close the children first.
    """
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        yield
        return

    previous = signal.getsignal(signal.SIGTERM)

    def handle(_signum: int, _frame: FrameType | None) -> None:
        on_signal()

    signal.signal(signal.SIGTERM, handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _log_named_server_start(name: str, params: StdioServerParameters) -> None:
    logger.info(
        "Setting up named server '%s': %s %s",
        name,
        params.command,
        " ".join(params.args),
    )


def _mount_parallel_outcomes(
    named_items: list[tuple[str, StdioServerParameters]],
    outcomes: dict[str, list[BaseRoute] | BaseException],
    has_default_name_collision: bool,
) -> tuple[list[BaseRoute], dict[str, StdioServerParameters]]:
    routes: list[BaseRoute] = []
    active_params: dict[str, StdioServerParameters] = {}
    for name, params in named_items:
        status_key = _server_status_key(name, has_default_name_collision)
        outcome = outcomes[name]
        if isinstance(outcome, BaseException):
            assert isinstance(outcome, _StdioStartupFailureError)  # noqa: S101
            _global_status["server_instances"][status_key] = "failed"
            logger.warning("Skipping named server '%s' after %s", name, outcome.category)
            continue
        routes.append(Mount(f"/servers/{name}", routes=outcome))
        active_params[name] = params
        _global_status["server_instances"][status_key] = "configured"
    return routes, active_params


async def _run_parallel_named_backend(
    name: str,
    params: StdioServerParameters,
    stdio_exit: _StdioExitWatch,
    mcp_settings: MCPServerSettings,
    send: MemoryObjectSendStream[tuple[str, list[BaseRoute] | BaseException]],
) -> None:
    """Own one named backend's lifetimes inside its worker task."""
    ready = False
    try:
        async with contextlib.AsyncExitStack() as worker_stack:
            routes = await _prepare_named_stdio_server_routes(
                worker_stack,
                stdio_exit,
                params,
                mcp_settings,
                name,
            )
            send.send_nowait((name, routes))
            ready = True
            await anyio.sleep_forever()
    except anyio.get_cancelled_exc_class():
        raise
    except BaseException as error:
        if ready:
            raise
        send.send_nowait((name, error))


@contextlib.asynccontextmanager
async def _run_parallel_named_servers(
    stdio_exit: _StdioExitWatch,
    named_items: list[tuple[str, StdioServerParameters]],
    mcp_settings: MCPServerSettings,
    has_default_name_collision: bool,
) -> AsyncIterator[tuple[list[BaseRoute], dict[str, StdioServerParameters]]]:
    """Prepare named backends concurrently; each worker owns its backends' lifetimes."""
    for name, params in named_items:
        _log_named_server_start(name, params)
    send, receive = anyio.create_memory_object_stream[
        tuple[str, list[BaseRoute] | BaseException]
    ](len(named_items))

    fatal_error: BaseException | None = None
    async with anyio.create_task_group() as task_group:
        for name, params in named_items:
            task_group.start_soon(
                _run_parallel_named_backend,
                name,
                params,
                stdio_exit,
                mcp_settings,
                send,
            )

        outcomes: dict[str, list[BaseRoute] | BaseException] = {}
        for _ in named_items:
            name, outcome = await receive.receive()
            outcomes[name] = outcome
            if isinstance(outcome, BaseException) and not isinstance(
                outcome,
                _StdioStartupFailureError,
            ):
                fatal_error = outcome

        if fatal_error is None:
            routes, active_params = _mount_parallel_outcomes(
                named_items,
                outcomes,
                has_default_name_collision,
            )
            try:
                yield routes, active_params
            finally:
                task_group.cancel_scope.cancel()
        else:
            task_group.cancel_scope.cancel()

    if fatal_error is not None:
        raise fatal_error


async def _setup_named_servers_sequential(
    stack: contextlib.AsyncExitStack,
    stdio_exit: _StdioExitWatch,
    named_items: list[tuple[str, StdioServerParameters]],
    mcp_settings: MCPServerSettings,
    has_default_name_collision: bool,
) -> tuple[list[BaseRoute], dict[str, StdioServerParameters]]:
    """Prepare named backends one at a time in configuration order."""
    routes: list[BaseRoute] = []
    active_params: dict[str, StdioServerParameters] = {}
    for name, params in named_items:
        status_key = _server_status_key(name, has_default_name_collision)
        _log_named_server_start(name, params)
        try:
            instance_routes = await _prepare_named_stdio_server_routes(
                stack,
                stdio_exit,
                params,
                mcp_settings,
                name,
            )
        except _StdioStartupFailureError as error:
            _global_status["server_instances"][status_key] = "failed"
            logger.warning("Skipping named server '%s' after %s", name, error.category)
            continue
        routes.append(Mount(f"/servers/{name}", routes=instance_routes))
        active_params[name] = params
        _global_status["server_instances"][status_key] = "configured"
    return routes, active_params


async def _setup_named_servers(
    stack: contextlib.AsyncExitStack,
    stdio_exit: _StdioExitWatch,
    named_server_params: dict[str, StdioServerParameters],
    mcp_settings: MCPServerSettings,
    has_default_name_collision: bool,
) -> tuple[list[BaseRoute], dict[str, StdioServerParameters]]:
    named_items = list(named_server_params.items())
    if not named_items:
        return [], {}
    if mcp_settings.parallel_named_startup:
        return await stack.enter_async_context(
            _run_parallel_named_servers(
                stdio_exit,
                named_items,
                mcp_settings,
                has_default_name_collision,
            )
        )
    return await _setup_named_servers_sequential(
        stack,
        stdio_exit,
        named_items,
        mcp_settings,
        has_default_name_collision,
    )


async def _serve_mcp_server(
    mcp_settings: MCPServerSettings,
    default_server_params: StdioServerParameters | None,
    named_server_params: dict[str, StdioServerParameters],
    security_settings: TransportSecuritySettings,
    stdio_exit: _StdioExitWatch,
) -> KeyboardInterrupt | None:
    """Acquire backends, then serve only routes for successfully prepared instances."""
    all_routes: list[BaseRoute] = [
        Route("/status", endpoint=_handle_status),  # Global status endpoint
    ]
    active_named_server_params: dict[str, StdioServerParameters] = {}
    has_default_name_collision = (
        default_server_params is not None and "default" in named_server_params
    )
    # Use AsyncExitStack to manage lifecycles of multiple components
    async with contextlib.AsyncExitStack() as stack:
        # Manage lifespans of all StreamableHTTPSessionManagers
        @contextlib.asynccontextmanager
        async def combined_lifespan(_app: Starlette) -> AsyncIterator[None]:
            logger.info("Main application lifespan starting...")
            # All http_session_managers' .run() are already entered into the stack
            yield
            logger.info("Main application lifespan shutting down...")

        # Setup default server if configured
        if default_server_params:
            logger.info(
                "Setting up default server: %s %s",
                default_server_params.command,
                " ".join(default_server_params.args),
            )
            instance_routes = await _prepare_stdio_server_routes(
                stack,
                stdio_exit,
                default_server_params,
                mcp_settings,
                None,
            )
            all_routes.extend(instance_routes)
            default_status_key = _server_status_key(None, has_default_name_collision)
            _global_status["server_instances"][default_status_key] = "configured"

        # Setup named servers
        named_routes, active_named_server_params = await _setup_named_servers(
            stack,
            stdio_exit,
            named_server_params,
            mcp_settings,
            has_default_name_collision,
        )
        all_routes.extend(named_routes)

        if not default_server_params and not named_server_params:
            logger.error("No servers configured to run.")
            return None
        if not default_server_params and not active_named_server_params:
            logger.error("No named servers could be started.")
            sys.exit(1)

        middleware: list[Middleware] = []
        if mcp_settings.allow_origins:
            middleware.append(
                Middleware(
                    CORSMiddleware,
                    allow_origins=mcp_settings.allow_origins,
                    allow_methods=["*"],
                    allow_headers=["*"],
                    expose_headers=mcp_settings.expose_headers,
                ),
            )
        if mcp_settings.auth_bearer_token is not None:
            middleware.append(
                Middleware(_BearerAuthMiddleware, token=mcp_settings.auth_bearer_token),
            )

        starlette_app = Starlette(
            debug=(mcp_settings.log_level == "DEBUG"),
            routes=all_routes,
            middleware=middleware,
            lifespan=combined_lifespan,
        )

        starlette_app.router.redirect_slashes = False

        server_app = _TransportSecurityAdapter(
            starlette_app,
            security_settings,
            allow_any_origin=_allows_any_origin(mcp_settings),
        )

        config = uvicorn.Config(
            server_app,
            host=mcp_settings.bind_host,
            port=mcp_settings.port,
            log_level=mcp_settings.log_level.lower(),
            access_log=False,
            timeout_graceful_shutdown=5,
        )
        http_server = uvicorn.Server(config)
        stdio_exit.attach(http_server)

        _log_server_urls(mcp_settings, default_server_params, active_named_server_params)

        logger.debug(
            "Serving incoming MCP requests on %s:%s",
            mcp_settings.bind_host,
            mcp_settings.port,
        )
        try:
            await http_server.serve()
        except KeyboardInterrupt as exc:
            # Uvicorn can re-raise SIGINT directly on Python 3.10. Let the task
            # groups close before propagating it, so they do not wrap the interrupt.
            return exc

    return None


async def run_mcp_server(
    mcp_settings: MCPServerSettings,
    default_server_params: StdioServerParameters | None = None,
    named_server_params: dict[str, StdioServerParameters] | None = None,
) -> None:
    """Run stdio client(s) and expose an MCP server with multiple possible backends."""
    if mcp_settings.auth_bearer_token is not None and not _valid_bearer_token(
        mcp_settings.auth_bearer_token,
    ):
        raise ValueError("auth_bearer_token must be a valid non-empty RFC 6750 b64token")

    if mcp_settings.initialization_timeout is not None and (
        not math.isfinite(mcp_settings.initialization_timeout)
        or mcp_settings.initialization_timeout <= 0
    ):
        raise ValueError("initialization_timeout must be a finite number greater than zero")

    security_settings = _create_transport_security_settings(mcp_settings)
    named_server_params = {} if named_server_params is None else named_server_params
    stdio_exit = _StdioExitWatch()
    sigterm_received = False

    def on_sigterm() -> None:
        nonlocal sigterm_received
        sigterm_received = True
        # Uvicorn owns the signal once serve() starts; only interrupt startup here.
        if stdio_exit.http_server is None and stdio_exit.startup_cancel_scope is not None:
            # Wake the selector as well as scheduling cancellation from the signal handler.
            asyncio.get_running_loop().call_soon_threadsafe(stdio_exit.startup_cancel_scope.cancel)

    with _capture_sigterm(on_sigterm):
        with anyio.CancelScope() as startup_cancel_scope:
            stdio_exit.startup_cancel_scope = startup_cancel_scope
            interrupt = await _serve_mcp_server(
                mcp_settings,
                default_server_params,
                named_server_params,
                security_settings,
                stdio_exit,
            )
            if interrupt is not None:
                raise interrupt

    if sigterm_received:
        raise SystemExit(128 + int(signal.SIGTERM))

    stdio_exit.exit_if_exited()
