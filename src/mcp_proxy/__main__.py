"""The entry point for the mcp-proxy application. It sets up the logging and runs the main function.

Two ways to run the application:
1. Run the application as a module `uv run -m mcp_proxy`
2. Run the application as a package `uv run mcp-proxy`

"""

import argparse
import asyncio
import json
import logging
import math
import os
import shlex
import signal
import sys
import typing as t
from decimal import Decimal, InvalidOperation
from importlib.metadata import version

from httpx2 import Auth, BasicAuth, DigestAuth
from mcp.client.stdio import StdioServerParameters

from .config_loader import (
    is_valid_named_server_name,
    load_named_server_configs_from_file,
    load_proxy_options_from_file,
)
from .mcp_server import DEFAULT_EXPOSE_HEADERS, MCPServerSettings, run_mcp_server
from .oauth import OAuth2ClientCredentials
from .sse_client import run_sse_client
from .streamablehttp_client import run_streamablehttp_client

# Deprecated env var. Here for backwards compatibility.
SSE_URL: t.Final[str | None] = os.getenv(
    "SSE_URL",
    None,
)


def _normalize_verify_ssl(value: str | bool | None) -> bool | str | None:
    """Normalize the verify_ssl argument into bool, str path, or None."""
    if isinstance(value, bool) or value is None:
        return value

    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False

    return value


def _positive_timeout(value: str) -> float:
    """Parse a finite, positive timeout in seconds."""
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite number greater than zero")
    return timeout


_MAX_TCP_PORT: t.Final = 65535


def _valid_port(value: str) -> int:
    """Parse a TCP port number (0 selects a random port)."""
    port = int(value)
    if port < 0 or port > _MAX_TCP_PORT:
        msg = f"port must be between 0 and {_MAX_TCP_PORT}"
        raise argparse.ArgumentTypeError(msg)
    return port


def _parse_idle_timeout(value: str) -> float | None:
    """Parse finite positive seconds; accept only genuine numeric zero or none to disable."""
    normalized = value.strip().lower()
    if normalized == "none":
        return None
    try:
        timeout = float(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Expected positive seconds or 'none'") from exc
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("Idle timeout must be finite and positive, or 'none'")
    if timeout == 0:
        # float('1e-10000') underflows to zero, but must not disable cleanup.
        try:
            if Decimal(normalized) == 0:
                return None
        except InvalidOperation as exc:
            raise argparse.ArgumentTypeError("Invalid idle timeout") from exc
        raise argparse.ArgumentTypeError("Idle timeout underflows floating-point precision")
    if timeout < 0:
        raise argparse.ArgumentTypeError("Idle timeout must be finite and positive, or 'none'")
    return timeout


def _parse_max_sessions(value: str) -> int | None:
    """Parse a positive maximum or 'none' for no cap."""
    if value.strip().lower() == "none":
        return None
    try:
        maximum = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Expected a positive integer or 'none'") from exc
    if maximum <= 0:
        raise argparse.ArgumentTypeError("Maximum sessions must be positive or 'none'")
    return maximum


def _setup_argument_parser() -> argparse.ArgumentParser:
    """Set up and return the argument parser for the MCP proxy."""
    parser = argparse.ArgumentParser(
        description=("Start the MCP proxy in one of two possible modes: as a client or a server."),
        epilog=(
            "Examples:\n"
            "  mcp-proxy http://localhost:8080/sse\n"
            "  mcp-proxy --no-verify-ssl https://server.local/sse\n"
            "  mcp-proxy --transport streamablehttp http://localhost:8080/mcp\n"
            "  mcp-proxy --transport streamablehttp --username user --password pass "
            "https://server.local/mcp\n"
            "  mcp-proxy --headers Authorization 'Bearer YOUR_TOKEN' http://localhost:8080/sse\n"
            "  mcp-proxy --port 8080 -- your-command --arg1 value1 --arg2 value2\n"
            "  mcp-proxy --named-server fetch 'uvx mcp-server-fetch' --port 8080\n"
            "  mcp-proxy your-command --port 8080 -e KEY VALUE -e ANOTHER_KEY ANOTHER_VALUE\n"
            "  mcp-proxy your-command --port 8080 --allow-origin='*'\n"
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )

    _add_arguments_to_parser(parser)
    return parser


def _add_arguments_to_parser(parser: argparse.ArgumentParser) -> None:
    """Add all arguments to the argument parser."""
    try:
        package_version = version("mcp-proxy")
    except Exception:  # noqa: BLE001
        package_version = "unknown"

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {package_version}",
        help="Show the version and exit",
    )

    parser.add_argument(
        "command_or_url",
        help=(
            "Command or URL to connect to. When a URL, will run an SSE/StreamableHTTP client. "
            "Otherwise, if --named-server is not used, this will be the command "
            "for the default stdio client. If --named-server is used, this argument "
            "is ignored for stdio mode unless no default server is desired. "
            "See corresponding options for more details."
        ),
        nargs="?",
        default=SSE_URL,
    )

    client_group = parser.add_argument_group("SSE/StreamableHTTP client options")
    client_group.add_argument(
        "-H",
        "--headers",
        nargs=2,
        action="append",
        metavar=("KEY", "VALUE"),
        help="Headers to pass to the SSE server. Can be used multiple times.",
        default=[],
    )
    client_group.add_argument(
        "--transport",
        choices=["sse", "streamablehttp"],
        default="sse",  # For backwards compatibility
        help="The transport to use for the client. Default is SSE.",
    )
    client_group.add_argument(
        "--client-id",
        type=str,
        help="OAuth2 client ID for authentication",
    )
    client_group.add_argument(
        "--client-secret",
        type=str,
        help="OAuth2 client secret for authentication",
    )
    client_group.add_argument(
        "--token-url",
        type=str,
        help="OAuth2 token URL for authentication",
    )
    client_group.add_argument(
        "--username",
        type=str,
        help="Username for authentication",
    )
    client_group.add_argument(
        "--password",
        type=str,
        help="Password for authentication",
    )
    client_group.add_argument(
        "--digest",
        action="store_true",
        help="Use digest authentication",
    )
    client_group.add_argument(
        "--verify-ssl",
        nargs="?",
        const=True,
        default=None,
        metavar="VALUE",
        dest="verify_ssl",
        help=(
            "Control SSL verification when acting as a client. Use without a value to "
            "force verification, pass 'false' to disable, or provide a path to a PEM bundle."
        ),
    )
    client_group.add_argument(
        "--no-verify-ssl",
        dest="verify_ssl",
        action="store_const",
        const=False,
        help=("Disable SSL verification (alias for --verify-ssl false)."),
    )

    stdio_client_options = parser.add_argument_group("stdio client options")
    stdio_client_options.add_argument(
        "args",
        nargs="*",
        help=(
            "Any extra arguments to the command to spawn the default server. "
            "Ignored if only named servers are defined."
        ),
    )
    stdio_client_options.add_argument(
        "-e",
        "--env",
        nargs=2,
        action="append",
        metavar=("KEY", "VALUE"),
        help=(
            "Environment variables used when spawning the default server. Can be "
            "used multiple times. For named servers, environment is inherited or "
            "passed via --pass-environment."
        ),
        default=[],
    )
    stdio_client_options.add_argument(
        "--cwd",
        default=None,
        help=(
            "The working directory to use when spawning the default server process. "
            "Named servers inherit the proxy's CWD."
        ),
    )
    stdio_client_options.add_argument(
        "--pass-environment",
        action=argparse.BooleanOptionalAction,
        help="Pass through all environment variables when spawning all server processes.",
        default=False,
    )
    stdio_client_options.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        metavar="LEVEL",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Set the log level. Default is INFO.",
    )
    stdio_client_options.add_argument(
        "--debug",
        action=argparse.BooleanOptionalAction,
        help=(
            "Enable debug mode with detailed logging output. Equivalent to --log-level DEBUG. "
            "If both --debug and --log-level are provided, --debug takes precedence."
        ),
        default=False,
    )
    stdio_client_options.add_argument(
        "--named-server",
        action="append",
        nargs=2,
        metavar=("NAME", "COMMAND_STRING"),
        help=(
            "Define a named stdio server. NAME is for the URL path /servers/NAME/. "
            "COMMAND_STRING is a single string with the command and its arguments "
            "(e.g., 'uvx mcp-server-fetch --timeout 10'). "
            "These servers inherit the proxy's CWD and environment from --pass-environment."
        ),
        default=[],
        dest="named_server_definitions",
    )
    stdio_client_options.add_argument(
        "--named-server-config",
        type=str,
        default=None,
        metavar="FILE_PATH",
        help=(
            "Path to a JSON configuration file for named stdio servers. "
            "If provided, this will be the exclusive source for named server definitions, "
            "and any --named-server CLI arguments will be ignored."
        ),
    )

    mcp_server_group = parser.add_argument_group("SSE server options")
    mcp_server_group.add_argument(
        "--port",
        type=_valid_port,
        default=None,
        help="Port to expose an SSE server on. Default is a random port",
    )
    mcp_server_group.add_argument(
        "--host",
        default=None,
        help="Host to expose an SSE server on. Default is 127.0.0.1",
    )
    mcp_server_group.add_argument(
        "--auth-bearer-token",
        metavar="TOKEN",
        help=(
            "Require a shared Bearer token for inbound HTTP requests. "
            "Prefer MCP_PROXY_AUTH_TOKEN to keep it out of process arguments."
        ),
    )
    mcp_server_group.add_argument(
        "--initialization-timeout",
        type=_positive_timeout,
        metavar="SECONDS",
        help=(
            "Maximum time to initialize each stdio server. By default, wait indefinitely. "
            "A timeout fails proxy startup; it does not limit tool calls. "
            "Cleanup may take additional time."
        ),
    )
    mcp_server_group.add_argument(
        "--stateless",
        action=argparse.BooleanOptionalAction,
        help="Enable stateless mode for streamable http transports. Default is False",
        default=False,
    )
    mcp_server_group.add_argument(
        "--session-idle-timeout",
        type=_parse_idle_timeout,
        default=argparse.SUPPRESS,
        metavar="SECONDS|none",
        help="Stateful HTTP session idle timeout; 0/none disables reaping (default: SDK default).",
    )
    mcp_server_group.add_argument(
        "--max-sessions",
        type=_parse_max_sessions,
        default=argparse.SUPPRESS,
        metavar="COUNT|none",
        help="Maximum stateful HTTP sessions; none disables the cap (default: SDK default).",
    )
    mcp_server_group.add_argument(
        "--json-response",
        action=argparse.BooleanOptionalAction,
        help=(
            "Return a single buffered JSON body from the streamable HTTP endpoint instead "
            "of an SSE stream. Default is True. Use --no-json-response to keep the response "
            "stream open, which is what lets a proxied server send progress notifications, "
            "or ask the connected client for an elicitation, during a tool call."
        ),
        default=True,
    )
    mcp_server_group.add_argument(
        "--sse-port",
        type=_valid_port,
        default=None,
        help="(deprecated) Same as --port",
    )
    mcp_server_group.add_argument(
        "--sse-host",
        default=None,
        help="(deprecated) Same as --host",
    )
    mcp_server_group.add_argument(
        "--allow-origin",
        nargs="+",
        action="extend",
        default=[],
        help=(
            "Allowed origins for the SSE server. Can be used multiple times. "
            "Default is no CORS allowed."
        ),
    )
    mcp_server_group.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        metavar="HOST",
        help="Additional trusted Host authority. Can be used multiple times.",
    )
    mcp_server_group.add_argument(
        "--expose-header",
        action="append",
        dest="expose_headers",
        metavar="HEADER",
        default=None,
        help=(
            "Headers to expose via Access-Control-Expose-Headers. "
            "Defaults to 'Mcp-Session-Id'. Can be used multiple times."
        ),
    )


def _setup_logging(*, level: str, debug: bool) -> logging.Logger:
    """Set up logging configuration and return the logger."""
    logging.basicConfig(
        level=logging.DEBUG if debug else level,
        format="[%(levelname)1.1s %(asctime)s.%(msecs)03d %(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for logger_name in (
        "httpx2",
        "httpcore2",
        "mcp.client.sse",
        "mcp.client.streamable_http",
        "mcp.server.lowlevel.server",
        "mcp.server.streamable_http_manager",
        "mcp.server.sse",
        "mcp.server.streamable_http",
        "sse_starlette.sse",
    ):
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    return logging.getLogger(__name__)


def _build_client_headers(
    cli_headers: list[tuple[str, str]],
    auth: Auth | None,
) -> dict[str, str]:
    """Merge --headers and API_ACCESS_TOKEN into one entry per case-insensitive name."""
    # The last value given for a name wins, whatever its casing.
    headers = {name.lower(): (name, value) for name, value in cli_headers}
    if api_access_token := os.getenv("API_ACCESS_TOKEN", None):
        headers["authorization"] = ("Authorization", f"Bearer {api_access_token}")
    if auth is not None:
        # The auth flags own this header. DigestAuth only sets it after a 401 challenge, so
        # anything left here would reach the upstream with the first request.
        headers.pop("authorization", None)
    return dict(headers.values())


def _handle_sse_client_mode(
    args_parsed: argparse.Namespace,
    logger: logging.Logger,
    verify_ssl: bool | str | None = None,
) -> None:
    """Handle SSE/StreamableHTTP client mode operation."""
    if args_parsed.named_server_definitions:
        logger.warning(
            "--named-server arguments are ignored when command_or_url is an HTTP/HTTPS URL "
            "(SSE/StreamableHTTP client mode).",
        )
    # Start a client connected to the SSE server, and expose as a stdio server
    logger.debug("Starting SSE/StreamableHTTP client and stdio server")

    # Collect client credentials if provided
    client_id = args_parsed.client_id
    client_secret = args_parsed.client_secret
    token_url = args_parsed.token_url
    username = args_parsed.username
    password = args_parsed.password
    digest = args_parsed.digest
    has_oauth2_flag = client_id is not None or client_secret is not None or token_url is not None
    has_basic_flag = username is not None or password is not None or digest

    auth: Auth | None = None
    if has_oauth2_flag and has_basic_flag:
        logger.error(
            "--client-id, --client-secret, and --token-url cannot be combined with "
            "--username, --password, or --digest",
        )
        sys.exit(1)
    elif client_id and client_secret and token_url:
        auth = OAuth2ClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            token_url=token_url,
            verify_ssl=verify_ssl,
        )
    elif has_oauth2_flag:
        logger.error(
            "OAuth2 client credentials require all of --client-id, --client-secret, "
            "and --token-url",
        )
        sys.exit(1)
    elif username and password:
        auth = DigestAuth(username, password) if digest else BasicAuth(username, password)
    elif has_basic_flag:
        logger.error("Both --username and --password are required")
        sys.exit(1)
    else:
        auth = None

    headers = _build_client_headers(args_parsed.headers, auth)
    run_client = (
        run_streamablehttp_client if args_parsed.transport == "streamablehttp" else run_sse_client
    )
    original_sigint = signal.getsignal(signal.SIGINT)

    async def run() -> None:
        # Route asyncio.run's own handler through the loop so SIGINT wakes an idle
        # selector even when the OS delivers the signal to a worker thread.
        handler = signal.getsignal(signal.SIGINT)
        if os.name == "posix" and handler is not original_sigint and callable(handler):
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGINT, handler, signal.SIGINT, None
            )

        await run_client(
            args_parsed.command_or_url,
            headers=headers,
            auth=auth,
            verify_ssl=verify_ssl,
        )

    asyncio.run(run())


def _configure_default_server(
    args_parsed: argparse.Namespace,
    base_env: dict[str, str],
    logger: logging.Logger,
) -> StdioServerParameters | None:
    """Configure the default server if applicable."""
    if not (
        args_parsed.command_or_url
        and not args_parsed.command_or_url.startswith(("http://", "https://"))
    ):
        return None

    default_server_env = base_env.copy()
    default_server_env.update(dict(args_parsed.env))  # Specific env vars for default server

    default_stdio_params = StdioServerParameters(
        command=args_parsed.command_or_url,
        args=args_parsed.args,
        env=default_server_env,
        cwd=args_parsed.cwd or None,
    )
    logger.info(
        "Configured default server: %s %s",
        args_parsed.command_or_url,
        " ".join(args_parsed.args),
    )
    return default_stdio_params


def _load_named_servers_from_config(
    config_path: str,
    base_env: dict[str, str],
    logger: logging.Logger,
) -> dict[str, StdioServerParameters]:
    """Load named server configurations from a file."""
    try:
        return load_named_server_configs_from_file(config_path, base_env)
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        # Specific errors are already logged by the loader function
        # We log a generic message here before exiting
        logger.exception(
            "Failed to load server configurations from %s. Exiting.",
            config_path,
        )
        sys.exit(1)
    except Exception:  # Catch any other unexpected errors from loader
        logger.exception(
            "An unexpected error occurred while loading server configurations from %s. Exiting.",
            config_path,
        )
        sys.exit(1)


def _configure_named_servers_from_cli(
    named_server_definitions: list[tuple[str, str]],
    base_env: dict[str, str],
    logger: logging.Logger,
) -> dict[str, StdioServerParameters]:
    """Configure named servers from CLI arguments."""
    named_stdio_params: dict[str, StdioServerParameters] = {}

    for name, command_string in named_server_definitions:
        if not name:
            logger.warning("Skipping named server CLI argument with an empty name.")
            continue
        if not is_valid_named_server_name(name):
            logger.warning(
                "Skipping named server CLI argument '%s' with an invalid name "
                "(must be a single safe URL path segment).",
                name,
            )
            continue
        if name in named_stdio_params:
            logger.error(
                "Duplicate --named-server NAME '%s'. Each named server must "
                "have a unique name. Exiting.",
                name,
            )
            sys.exit(1)
        try:
            command_parts = shlex.split(command_string)
            if not command_parts:  # Handle empty command_string
                logger.error("Empty COMMAND_STRING for named server '%s'. Skipping.", name)
                continue

            command = command_parts[0]
            command_args = command_parts[1:]
            # Named servers inherit base_env (which includes passed-through env)
            # and use the proxy's CWD.
            named_stdio_params[name] = StdioServerParameters(
                command=command,
                args=command_args,
                env=base_env.copy(),  # Each named server gets a copy of the base env
                cwd=None,  # Named servers run in the proxy's CWD
            )
            logger.info("Configured named server '%s': %s", name, command_string)
        except IndexError:  # Should be caught by the check for empty command_parts
            logger.exception(
                "Invalid COMMAND_STRING for named server '%s': '%s'. Must include a command.",
                name,
                command_string,
            )
            sys.exit(1)
        except Exception:
            logger.exception("Error parsing COMMAND_STRING for named server '%s'", name)
            sys.exit(1)

    return named_stdio_params


def _create_mcp_settings(args_parsed: argparse.Namespace) -> MCPServerSettings:
    """Create MCP server settings from parsed arguments."""
    expose_headers = (
        list(DEFAULT_EXPOSE_HEADERS)
        if not args_parsed.expose_headers
        else list(args_parsed.expose_headers)
    )
    auth_bearer_token = args_parsed.auth_bearer_token
    if auth_bearer_token is None:
        auth_bearer_token = os.getenv("MCP_PROXY_AUTH_TOKEN")
    bind_host = args_parsed.host if args_parsed.host is not None else args_parsed.sse_host
    port = args_parsed.port if args_parsed.port is not None else args_parsed.sse_port
    idle_timeout: float | None | t.Literal["sdk"] = getattr(
        args_parsed, "session_idle_timeout", "sdk"
    )
    max_sessions: int | None | t.Literal["sdk"] = getattr(args_parsed, "max_sessions", "sdk")
    if args_parsed.named_server_config:
        options = load_proxy_options_from_file(args_parsed.named_server_config)
        for key, raw in options.items():
            if isinstance(raw, bool):
                message = f"Invalid mcpProxy.{key}: boolean values are not limits"
                raise TypeError(message)
            try:
                if key == "session_idle_timeout":
                    parsed_timeout = None if raw is None else _parse_idle_timeout(str(raw))
                    if idle_timeout == "sdk":
                        idle_timeout = parsed_timeout
                elif key == "max_sessions":
                    parsed_count = None if raw is None else _parse_max_sessions(str(raw))
                    if max_sessions == "sdk":
                        max_sessions = parsed_count
            except argparse.ArgumentTypeError as exc:
                message = f"Invalid mcpProxy.{key}: {exc}"
                raise ValueError(message) from exc
    return MCPServerSettings(
        session_idle_timeout=idle_timeout,
        max_sessions=max_sessions,
        bind_host=bind_host if bind_host is not None else "127.0.0.1",
        port=port if port is not None else 0,
        stateless=args_parsed.stateless,
        json_response=args_parsed.json_response,
        initialization_timeout=args_parsed.initialization_timeout,
        allow_origins=args_parsed.allow_origin if len(args_parsed.allow_origin) > 0 else None,
        allowed_hosts=args_parsed.allowed_host,
        expose_headers=expose_headers,
        log_level="DEBUG" if args_parsed.debug else args_parsed.log_level,
        auth_bearer_token=auth_bearer_token,
    )


def _parse_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Parse proxy options without mistaking a server URL for a CA path."""
    # argparse would take the URL as the optional CA path. Make the bare
    # flag explicit, leaving the child command after "--" untouched.
    argv = sys.argv[1:]
    for index, arg in enumerate(argv[:-1]):
        if arg == "--":
            break
        if arg == "--verify-ssl" and argv[index + 1].startswith(("http://", "https://")):
            argv[index] = "--verify-ssl=true"
    return parser.parse_args(argv)


def main() -> None:
    """Start the client using asyncio."""
    parser = _setup_argument_parser()
    args_parsed = _parse_args(parser)
    logger = _setup_logging(level=args_parsed.log_level, debug=args_parsed.debug)

    # Validate required arguments
    if (
        not args_parsed.command_or_url
        and not args_parsed.named_server_definitions
        and not args_parsed.named_server_config
    ):
        parser.print_help()
        logger.error(
            "Either a command_or_url for a default server or at least one --named-server "
            "(or --named-server-config) must be provided for stdio mode.",
        )
        sys.exit(1)

    # Handle SSE client mode if URL is provided
    if args_parsed.command_or_url and args_parsed.command_or_url.startswith(
        ("http://", "https://"),
    ):
        verify_ssl = _normalize_verify_ssl(getattr(args_parsed, "verify_ssl", None))
        _handle_sse_client_mode(args_parsed, logger, verify_ssl=verify_ssl)
        return

    # Start stdio client(s) and expose as an SSE server
    logger.debug("Configuring stdio client(s) and SSE server")

    # Base environment for all spawned processes
    base_env: dict[str, str] = {}
    if args_parsed.pass_environment:
        base_env.update(os.environ)
        base_env.pop("MCP_PROXY_AUTH_TOKEN", None)

    # Configure default server
    default_stdio_params = _configure_default_server(args_parsed, base_env, logger)

    # Configure named servers
    named_stdio_params: dict[str, StdioServerParameters] = {}
    if args_parsed.named_server_config:
        if args_parsed.named_server_definitions:
            logger.warning(
                "--named-server CLI arguments are ignored when --named-server-config is provided.",
            )
        named_stdio_params = _load_named_servers_from_config(
            args_parsed.named_server_config,
            base_env,
            logger,
        )
    elif args_parsed.named_server_definitions:
        named_stdio_params = _configure_named_servers_from_cli(
            args_parsed.named_server_definitions,
            base_env,
            logger,
        )

    # Ensure at least one server is configured
    if not default_stdio_params and not named_stdio_params:
        parser.print_help()
        logger.error(
            "No stdio servers configured. Provide a default command or use --named-server.",
        )
        sys.exit(1)

    # Create MCP server settings and run the server
    try:
        mcp_settings = _create_mcp_settings(args_parsed)
    except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    try:
        asyncio.run(
            run_mcp_server(
                default_server_params=default_stdio_params,
                named_server_params=named_stdio_params,
                mcp_settings=mcp_settings,
            ),
        )
    except KeyboardInterrupt:
        raise SystemExit(128 + signal.SIGINT) from None


if __name__ == "__main__":
    main()
