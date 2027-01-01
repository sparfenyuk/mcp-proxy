"""Tests for CLI argument handling."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import typing as t
from http import HTTPStatus
from unittest.mock import Mock, patch

import certifi
import httpx2
import pytest
from httpx2 import ASGITransport, AsyncClient, BasicAuth, DigestAuth
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware

from mcp_proxy import __main__ as cli
from mcp_proxy.__main__ import (
    _configure_named_servers_from_cli,
    _create_mcp_settings,
    _handle_sse_client_mode,
    _normalize_verify_ssl,
    _setup_argument_parser,
)
from mcp_proxy.httpx_client import custom_httpx_client
from mcp_proxy.mcp_server import DEFAULT_EXPOSE_HEADERS
from mcp_proxy.oauth import OAuth2ClientCredentials

if t.TYPE_CHECKING:
    from argparse import ArgumentParser
    from pathlib import Path

    from mcp.client.stdio import StdioServerParameters

    from mcp_proxy.mcp_server import MCPServerSettings


_INBOUND_ENV_VALUE = "inbound-secret"
_CLI_CHILD_ENV_VALUE = "explicit-cli-token"
_CONFIG_CHILD_ENV_VALUE = "explicit-config-token"


@pytest.fixture
def parser() -> ArgumentParser:
    """Return a fresh argument parser for each test."""
    return _setup_argument_parser()


@pytest.mark.parametrize(
    "origin_flags",
    [
        ["--allow-origin", "https://first.example", "https://second.example"],
        ["--allow-origin", "https://first.example", "--allow-origin", "https://second.example"],
    ],
)
async def test_allow_origin_flags_preserve_all_origins(
    parser: ArgumentParser, origin_flags: list[str]
) -> None:
    """Every origin supplied in one or multiple flags passes CORS preflight."""
    args = parser.parse_args(["uvx", "mcp-server-fetch", *origin_flags])
    settings = _create_mcp_settings(args)
    origins = ["https://first.example", "https://second.example"]
    assert settings.allow_origins == origins

    app = CORSMiddleware(Starlette(), allow_origins=settings.allow_origins, allow_methods=["GET"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for origin in origins:
            response = await client.options(
                "/sse",
                headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
            )
            assert response.status_code == HTTPStatus.OK
            assert response.headers["Access-Control-Allow-Origin"] == origin


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_bare_verify_ssl_before_server_url(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    """A bare --verify-ssl must not consume the server URL as a CA file."""
    url = "https://example.com/MCP"
    monkeypatch.setattr(cli, "SSE_URL", None)
    monkeypatch.setattr(sys, "argv", ["mcp-proxy", "--transport", transport, "--verify-ssl", url])
    with patch.object(cli, f"run_{transport}_client") as run_client:
        cli.main()
    run_client.assert_awaited_once()
    assert run_client.await_args.args == (url,)
    assert run_client.await_args.kwargs["verify_ssl"] is True


def test_verify_ssl_after_separator_belongs_to_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preserve a child command's arguments even when it uses the same flag."""
    args = ["--verify-ssl", "https://example.com/MCP"]
    monkeypatch.setattr(sys, "argv", ["mcp-proxy", "--", "child", *args])
    with patch.object(cli, "run_mcp_server") as run_server:
        cli.main()
    run_server.assert_awaited_once()
    assert run_server.await_args.kwargs["default_server_params"].args == args


def test_verify_ssl_cli_false(parser: ArgumentParser) -> None:
    """Calling --verify-ssl false disables verification."""
    args = parser.parse_args(["--verify-ssl", "false", "https://example.com"])
    assert _normalize_verify_ssl(args.verify_ssl) is False


def test_verify_ssl_cli_true(parser: ArgumentParser) -> None:
    """Passing --verify-ssl true enforces verification."""
    args = parser.parse_args(["--verify-ssl", "true", "https://example.com"])
    assert _normalize_verify_ssl(args.verify_ssl) is True


def test_verify_ssl_cli_cert_path(parser: ArgumentParser) -> None:
    """Passing a certificate path keeps the string value."""
    args = parser.parse_args(["--verify-ssl", "certs.pem", "https://example.com"])
    assert _normalize_verify_ssl(args.verify_ssl) == "certs.pem"


def test_verify_ssl_cli_no_verify_alias(parser: ArgumentParser) -> None:
    """The --no-verify-ssl alias sets the value to False."""
    args = parser.parse_args(["--no-verify-ssl", "https://example.com"])
    assert args.verify_ssl is False
    assert _normalize_verify_ssl(args.verify_ssl) is False


def test_expose_header_argument(parser: ArgumentParser) -> None:
    """--expose-header collects header names."""
    args = parser.parse_args(["--expose-header", "Custom-Header", "uvx", "mcp-server-fetch"])
    assert args.expose_headers == ["Custom-Header"]


def test_expose_header_multiple(parser: ArgumentParser) -> None:
    """Multiple --expose-header flags accumulate headers."""
    args = parser.parse_args(
        [
            "--expose-header",
            "Header-One",
            "--expose-header",
            "Header-Two",
            "uvx",
            "mcp-server-fetch",
        ],
    )
    assert args.expose_headers == ["Header-One", "Header-Two"]


def test_create_mcp_settings_default_expose_headers(parser: ArgumentParser) -> None:
    """_create_mcp_settings uses default expose headers when not provided."""
    args = parser.parse_args(["uvx", "mcp-server-fetch", "--port", "8080"])
    settings = _create_mcp_settings(args)
    assert settings.expose_headers == list(DEFAULT_EXPOSE_HEADERS)


def test_create_mcp_settings_custom_expose_headers(parser: ArgumentParser) -> None:
    """_create_mcp_settings uses custom expose headers when provided."""
    args = parser.parse_args(
        [
            "--expose-header",
            "Custom-Header",
            "--expose-header",
            "Another-Header",
            "uvx",
            "mcp-server-fetch",
            "--port",
            "8080",
        ],
    )
    settings = _create_mcp_settings(args)
    assert settings.expose_headers == ["Custom-Header", "Another-Header"]


@pytest.mark.parametrize(
    ("cli_token", "env_token", "expected"),
    [
        (None, None, None),
        (None, "environment-token", "environment-token"),
        ("cli-token", "environment-token", "cli-token"),
        ("", "environment-token", ""),
        ("cli-token", "", "cli-token"),
    ],
)
def test_inbound_bearer_token_uses_explicit_cli_precedence(
    parser: ArgumentParser,
    monkeypatch: pytest.MonkeyPatch,
    cli_token: str | None,
    env_token: str | None,
    expected: str | None,
) -> None:
    """CLI presence, including an empty value, takes precedence over the inbound environment."""
    if env_token is None:
        monkeypatch.delenv("MCP_PROXY_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MCP_PROXY_AUTH_TOKEN", env_token)
    options = [] if cli_token is None else ["--auth-bearer-token", cli_token]
    args = parser.parse_args([*options, "stdio-server"])
    assert _create_mcp_settings(args).auth_bearer_token == expected


def test_inbound_bearer_token_help_does_not_show_configured_value(
    parser: ArgumentParser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Help documents the safer environment input without rendering its current value."""
    monkeypatch.setenv("MCP_PROXY_AUTH_TOKEN", "help-output-secret")
    help_text = parser.format_help()
    assert "MCP_PROXY_AUTH_TOKEN" in help_text
    assert "help-output-secret" not in help_text


def test_reverse_client_mode_does_not_read_inbound_auth_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The inbound token setting is only constructed after the reverse-client early return."""
    monkeypatch.setenv("MCP_PROXY_AUTH_TOKEN", "inbound-secret")
    monkeypatch.setattr(sys, "argv", ["mcp-proxy", "https://upstream.example/sse"])
    captured: list[str] = []
    monkeypatch.setattr(
        cli,
        "_handle_sse_client_mode",
        lambda *args, **_: captured.append(args[0].command_or_url),
    )
    monkeypatch.setattr(
        cli,
        "_create_mcp_settings",
        lambda _args: pytest.fail("server settings built"),
    )
    cli.main()
    assert captured == ["https://upstream.example/sse"]


def test_pass_environment_filters_only_inbound_auth_and_preserves_explicit_overlays(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bulk child inheritance drops the gate secret before default/config overlays."""
    config_path = tmp_path / "servers.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "named": {
                        "command": "python",
                        "args": ["-c", "pass"],
                        "env": {"MCP_PROXY_AUTH_TOKEN": _CONFIG_CHILD_ENV_VALUE},
                    },
                },
            },
        ),
    )
    monkeypatch.setenv("MCP_PROXY_AUTH_TOKEN", _INBOUND_ENV_VALUE)
    monkeypatch.setenv("MCP_PROXY_KEEP", "keep-value")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mcp-proxy",
            "--pass-environment",
            "--named-server-config",
            str(config_path),
            "--env",
            "MCP_PROXY_AUTH_TOKEN",
            _CLI_CHILD_ENV_VALUE,
            "python",
        ],
    )

    async def capture_run_mcp_server(
        *,
        default_server_params: StdioServerParameters | None,
        named_server_params: dict[str, StdioServerParameters],
        mcp_settings: MCPServerSettings,
    ) -> None:
        assert default_server_params is not None
        assert default_server_params.env["MCP_PROXY_AUTH_TOKEN"] == _CLI_CHILD_ENV_VALUE
        assert default_server_params.env["MCP_PROXY_KEEP"] == "keep-value"
        assert named_server_params["named"].env["MCP_PROXY_AUTH_TOKEN"] == _CONFIG_CHILD_ENV_VALUE
        assert named_server_params["named"].env["MCP_PROXY_KEEP"] == "keep-value"
        assert mcp_settings.auth_bearer_token == _INBOUND_ENV_VALUE

    monkeypatch.setattr(cli, "run_mcp_server", capture_run_mcp_server)
    cli.main()

    assert _INBOUND_ENV_VALUE not in caplog.text
    assert _CLI_CHILD_ENV_VALUE not in caplog.text
    assert _CONFIG_CHILD_ENV_VALUE not in caplog.text


@pytest.mark.parametrize(
    ("flags", "expected_port", "expected_host"),
    [
        ([], 0, "127.0.0.1"),
        (["--port", "8080"], 8080, "127.0.0.1"),
        (["--host", "0.0.0.0"], 0, "0.0.0.0"),  # noqa: S104
        (["--sse-port", "8081"], 8081, "127.0.0.1"),
        (["--sse-host", "0.0.0.0"], 0, "0.0.0.0"),  # noqa: S104
        (["--port", "8080", "--sse-port", "8081"], 8080, "127.0.0.1"),
        (["--host", "192.168.1.5", "--sse-host", "0.0.0.0"], 0, "192.168.1.5"),  # noqa: S104
    ],
)
def test_deprecated_sse_port_and_host_still_configure_the_listener(
    parser: ArgumentParser,
    flags: list[str],
    expected_port: int,
    expected_host: str,
) -> None:
    """Deprecated --sse-port/--sse-host aliases bind the server when --port/--host are absent."""
    args = parser.parse_args([*flags, "uvx", "mcp-server-fetch"])
    settings = _create_mcp_settings(args)
    assert settings.port == expected_port
    assert settings.bind_host == expected_host


def test_allowed_host_argument_accumulates_trusted_authorities(parser: ArgumentParser) -> None:
    """Repeated --allowed-host flags are preserved for server settings."""
    args = parser.parse_args(
        [
            "--allowed-host",
            "mcp.example.com",
            "--allowed-host",
            "mcp.example.com:8443",
            "uvx",
            "mcp-server-fetch",
        ],
    )
    assert _create_mcp_settings(args).allowed_hosts == [
        "mcp.example.com",
        "mcp.example.com:8443",
    ]


@patch("mcp_proxy.httpx_client.httpx2.AsyncClient")
def test_custom_httpx_client_disable_ssl(mock_async_client: Mock) -> None:
    """custom_httpx_client passes verify=False to httpx2 when disabled."""
    custom_httpx_client(verify_ssl=False)
    kwargs = mock_async_client.call_args.kwargs
    assert kwargs["verify"] is False


@patch("mcp_proxy.httpx_client.httpx2.AsyncClient")
def test_custom_httpx_client_cert_path(mock_async_client: Mock) -> None:
    """custom_httpx_client trusts the certificates in a bundle path."""
    custom_httpx_client(verify_ssl=certifi.where())
    kwargs = mock_async_client.call_args.kwargs
    assert kwargs["verify"].cert_store_stats()["x509_ca"] > 0


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "invalid"])
def test_initialization_timeout_rejects_invalid_values(parser: ArgumentParser, value: str) -> None:
    """Initialization deadlines must be finite and positive."""
    with pytest.raises(SystemExit):
        parser.parse_args([f"--initialization-timeout={value}"])


@pytest.mark.parametrize("value", [None, "2.5"])
def test_initialization_timeout_settings(parser: ArgumentParser, value: str | None) -> None:
    """Propagate the deadline while preserving the unlimited default."""
    args = parser.parse_args([] if value is None else ["--initialization-timeout", value])
    assert _create_mcp_settings(args).initialization_timeout == (
        None if value is None else float(value)
    )


@pytest.mark.parametrize(
    "oauth_flags",
    [
        ["--client-id", "client-id-value"],
        ["--client-secret", "client-secret-value"],
        ["--token-url", "https://tokens.example/oauth"],
        ["--client-id", "client-id-value", "--token-url", "https://tokens.example/oauth"],
        ["--client-id", "client-id-value", "--client-secret", "client-secret-value"],
        ["--client-secret", "client-secret-value", "--token-url", "https://tokens.example/oauth"],
        ["--client-id", ""],
        ["--client-secret", ""],
        ["--token-url", ""],
        ["--client-id", "", "--client-secret", "", "--token-url", ""],
        [
            "--client-id",
            "",
            "--client-secret",
            "client-secret-value",
            "--token-url",
            "https://tokens.example/oauth",
        ],
        [
            "--client-id",
            "client-id-value",
            "--client-secret",
            "",
            "--token-url",
            "https://tokens.example/oauth",
        ],
        [
            "--client-id",
            "client-id-value",
            "--client-secret",
            "client-secret-value",
            "--token-url",
            "",
        ],
        ["--client-id", "", "--client-secret", "", "--token-url", "https://tokens.example/oauth"],
        ["--client-id", "", "--client-secret", "client-secret-value", "--token-url", ""],
        ["--client-id", "client-id-value", "--client-secret", "", "--token-url", ""],
    ],
)
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_partial_oauth2_flags_exit_without_connecting(
    parser: ArgumentParser,
    oauth_flags: list[str],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A partial OAuth2 trio must fail fast instead of connecting without auth."""

    async def must_not_connect(*_args: t.Any, **_kwargs: t.Any) -> None:  # noqa: ANN401
        pytest.fail("partial OAuth2 flags must not start a client connection")

    args = parser.parse_args(["--transport", transport, *oauth_flags, "https://example.com/mcp"])
    monkeypatch.setattr(cli, "run_sse_client", must_not_connect)
    monkeypatch.setattr(cli, "run_streamablehttp_client", must_not_connect)
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(SystemExit) as exc_info,
    ):
        _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert exc_info.value.code == 1
    assert "OAuth2 client credentials require all" in caplog.text
    assert "client-id-value" not in caplog.text
    assert "client-secret-value" not in caplog.text
    assert "https://tokens.example/oauth" not in caplog.text


@pytest.mark.parametrize(
    "auth_flags",
    [
        ["--username", "user-secret"],
        ["--password", "password-secret"],
        ["--username", ""],
        ["--password", ""],
        ["--username", "", "--password", ""],
        ["--username", "user-secret", "--password", ""],
        ["--username", "", "--password", "password-secret"],
        ["--digest"],
        ["--username", "user-secret", "--digest"],
        ["--password", "password-secret", "--digest"],
        ["--username", "", "--digest"],
        ["--password", "", "--digest"],
        ["--username", "", "--password", "", "--digest"],
        ["--username", "user-secret", "--password", "", "--digest"],
        ["--username", "", "--password", "password-secret", "--digest"],
    ],
)
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_partial_or_empty_basic_auth_flags_exit_without_connecting(
    parser: ArgumentParser,
    auth_flags: list[str],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Incomplete or empty Basic/Digest flags must fail fast instead of connecting without auth."""

    async def must_not_connect(*_args: t.Any, **_kwargs: t.Any) -> None:  # noqa: ANN401
        pytest.fail("partial/empty basic auth flags must not start a client connection")

    args = parser.parse_args(["--transport", transport, *auth_flags, "https://example.com/mcp"])
    monkeypatch.setattr(cli, "run_sse_client", must_not_connect)
    monkeypatch.setattr(cli, "run_streamablehttp_client", must_not_connect)
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(SystemExit) as exc_info,
    ):
        _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert exc_info.value.code == 1
    assert any(
        record.levelno == logging.ERROR
        and "Both --username and --password are required" in record.getMessage()
        for record in caplog.records
    )
    assert "user-secret" not in caplog.text
    assert "password-secret" not in caplog.text


@pytest.mark.parametrize(
    "oauth_flags",
    [
        ["--client-id", "client-id-value"],
        ["--client-secret", "client-secret-value"],
        ["--token-url", "https://tokens.example/oauth"],
        [
            "--client-id",
            "client-id-value",
            "--client-secret",
            "client-secret-value",
            "--token-url",
            "https://tokens.example/oauth",
        ],
    ],
)
@pytest.mark.parametrize(
    "basic_flags",
    [
        ["--username", "user-secret"],
        ["--username", ""],
        ["--password", "password-secret"],
        ["--digest"],
        ["--username", "user-secret", "--password", "password-secret"],
        ["--username", "user-secret", "--password", "password-secret", "--digest"],
    ],
)
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_oauth2_and_basic_auth_flags_together_exit_without_connecting(  # noqa: PLR0913
    parser: ArgumentParser,
    oauth_flags: list[str],
    basic_flags: list[str],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OAuth2 and Basic/Digest flags must fail fast instead of silently dropping one of them."""

    async def must_not_connect(*_args: t.Any, **_kwargs: t.Any) -> None:  # noqa: ANN401
        pytest.fail("conflicting auth flags must not start a client connection")

    args = parser.parse_args(
        ["--transport", transport, *oauth_flags, *basic_flags, "https://example.com/mcp"],
    )
    monkeypatch.setattr(cli, "run_sse_client", must_not_connect)
    monkeypatch.setattr(cli, "run_streamablehttp_client", must_not_connect)
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(SystemExit) as exc_info,
    ):
        _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert exc_info.value.code == 1
    assert any(
        record.levelno == logging.ERROR and "cannot be combined with" in record.getMessage()
        for record in caplog.records
    )
    for value in (*oauth_flags, *basic_flags):
        if value and not value.startswith("--"):
            assert value not in caplog.text


@pytest.mark.parametrize(
    ("auth_flags", "expected_auth"),
    [
        ([], None),
        (["--username", "user", "--password", "password"], BasicAuth),
        (["--username", "user", "--password", "password", "--digest"], DigestAuth),
        (
            [
                "--client-id",
                "client-id-value",
                "--client-secret",
                "client-secret-value",
                "--token-url",
                "https://tokens.example/oauth",
            ],
            OAuth2ClientCredentials,
        ),
    ],
)
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_client_auth_modes_dispatch_without_connecting(
    parser: ArgumentParser,
    auth_flags: list[str],
    expected_auth: type | None,
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supported auth modes retain their auth object and transport dispatch."""
    args = parser.parse_args(["--transport", transport, *auth_flags, "https://example.com/mcp"])
    captured: dict[str, t.Any] = {}

    async def capture_run(
        _url: str,
        _headers: t.Any = None,  # noqa: ANN401
        auth: t.Any = None,  # noqa: ANN401
        **_kwargs: t.Any,  # noqa: ANN401
    ) -> None:
        captured["auth"] = auth

    async def must_not_connect(*_args: t.Any, **_kwargs: t.Any) -> None:  # noqa: ANN401
        pytest.fail("the other transport must not start a client connection")

    monkeypatch.setattr(
        cli,
        "run_sse_client",
        capture_run if transport == "sse" else must_not_connect,
    )
    monkeypatch.setattr(
        cli,
        "run_streamablehttp_client",
        capture_run if transport == "streamablehttp" else must_not_connect,
    )
    _handle_sse_client_mode(args, logging.getLogger(__name__))
    if expected_auth is None:
        assert captured["auth"] is None
    else:
        assert isinstance(captured["auth"], expected_auth)


@pytest.mark.parametrize("verify_ssl", [None, True, False, "ca.pem"])
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
@pytest.mark.parametrize("failure", [None, RuntimeError, asyncio.CancelledError])
def test_oauth2_token_tls_and_client_lifetime(
    parser: ArgumentParser,
    verify_ssl: bool | str | None,
    transport: str,
    failure: type[BaseException] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Token requests use the configured TLS policy and clients close on every exit."""
    args = parser.parse_args(
        [
            "--transport",
            transport,
            "--client-id",
            "client-id-value",
            "--client-secret",
            "client-secret-value",
            "--token-url",
            "https://tokens.example/oauth",
            "https://example.com/mcp",
        ],
    )

    clients: list[httpx2.AsyncClient] = []

    def token_endpoint(request: httpx2.Request) -> httpx2.Response:
        assert request.url == "https://tokens.example/oauth"
        assert request.headers["Authorization"].startswith("Basic ")
        assert request.content == b"grant_type=client_credentials"
        return httpx2.Response(200, json={"access_token": "proof-token", "expires_in": 3600})

    def factory(**kwargs: t.Any) -> httpx2.AsyncClient:  # noqa: ANN401
        assert kwargs["verify_ssl"] == verify_ssl
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(token_endpoint))
        clients.append(client)
        return client

    async def connect(_url: str, *, auth: t.Any = None, **_kwargs: t.Any) -> None:  # noqa: ANN401
        assert isinstance(auth, OAuth2ClientCredentials)
        async with httpx2.AsyncClient(
            auth=auth,
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, text=request.headers["Authorization"])
            ),
        ) as client:
            assert (await client.get("https://example.com/mcp")).text == "Bearer proof-token"
        assert len(clients) == 1
        assert clients[0].is_closed
        if failure is not None:
            raise failure

    monkeypatch.setattr(cli, "run_sse_client", connect)
    monkeypatch.setattr(cli, "run_streamablehttp_client", connect)
    with (
        patch("mcp_proxy.oauth.custom_httpx_client", side_effect=factory),
        pytest.raises(failure) if failure is not None else contextlib.nullcontext(),
    ):
        _handle_sse_client_mode(args, logging.getLogger(__name__), verify_ssl=verify_ssl)
    assert clients[0].is_closed


@pytest.mark.parametrize(
    "invalid_name",
    ["", " ", ".", "..", "a/b", "{x:path}", "bad?q=1", "bad#frag", "bad name"],
)
def test_cli_named_server_skips_empty_and_invalid_names(
    invalid_name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI --named-server skips empty and unsafe path-segment names while keeping valid ones."""
    with caplog.at_level(logging.WARNING):
        configured = cli._configure_named_servers_from_cli(  # noqa: SLF001
            [(invalid_name, "echo bad"), ("valid-server", "echo ok")],
            {},
            logging.getLogger(__name__),
        )

    assert invalid_name not in configured
    assert "valid-server" in configured
    assert configured["valid-server"].command == "echo"
    assert configured["valid-server"].args == ["ok"]
    assert "Skipping named server CLI argument" in caplog.text


@pytest.mark.parametrize("valid_name", ["server.v1", "server-good", "server_good", "café"])
def test_cli_named_server_accepts_safe_path_segment_names(valid_name: str) -> None:
    """Keep ordinary dotted, dashed, underscored, and Unicode names valid."""
    configured = cli._configure_named_servers_from_cli(  # noqa: SLF001
        [(valid_name, "echo ok")],
        {},
        logging.getLogger(__name__),
    )

    assert set(configured) == {valid_name}
    assert configured[valid_name].command == "echo"
    assert configured[valid_name].args == ["ok"]


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
@pytest.mark.parametrize(
    ("cli_headers", "expected"),
    [
        ([], {"Authorization": "Bearer from-env"}),
        (
            [("Authorization", "Bearer from-cli")],
            {"Authorization": "Bearer from-env"},
        ),
        (
            [("authorization", "Bearer from-cli")],
            {"Authorization": "Bearer from-env"},
        ),
        (
            [("AUTHORIZATION", "Bearer from-cli"), ("X-Other", "kept")],
            {"X-Other": "kept", "Authorization": "Bearer from-env"},
        ),
    ],
)
def test_api_access_token_replaces_authorization_header_in_any_case(
    parser: ArgumentParser,
    transport: str,
    cli_headers: list[tuple[str, str]],
    expected: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API_ACCESS_TOKEN leaves a single Authorization header, whatever its --headers casing."""
    monkeypatch.setenv("API_ACCESS_TOKEN", "from-env")
    argv = ["--transport", transport, "https://example.com/mcp"]
    for name, value in cli_headers:
        argv = ["--headers", name, value, *argv]
    args = parser.parse_args(argv)
    captured: dict[str, t.Any] = {}

    async def capture_run(
        _url: str,
        headers: dict[str, str] | None = None,
        **_kwargs: t.Any,  # noqa: ANN401
    ) -> None:
        captured["headers"] = headers

    monkeypatch.setattr(cli, "run_sse_client", capture_run)
    monkeypatch.setattr(cli, "run_streamablehttp_client", capture_run)
    _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert captured["headers"] == expected


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
@pytest.mark.parametrize(
    "auth_flags",
    [
        ["--username", "user", "--password", "password"],
        ["--username", "user", "--password", "password", "--digest"],
        [
            "--client-id",
            "client-id-value",
            "--client-secret",
            "client-secret-value",
            "--token-url",
            "https://tokens.example/oauth",
        ],
    ],
    ids=["basic", "digest", "oauth2"],
)
@pytest.mark.parametrize("header_name", [None, "Authorization", "authorization", "AUTHORIZATION"])
@pytest.mark.parametrize("env_token", [None, "from-env"])
def test_auth_flags_drop_other_authorization_headers(  # noqa: PLR0913
    parser: ArgumentParser,
    transport: str,
    auth_flags: list[str],
    header_name: str | None,
    env_token: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auth flags own Authorization, so neither --headers nor API_ACCESS_TOKEN may set it."""
    if env_token is None:
        monkeypatch.delenv("API_ACCESS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("API_ACCESS_TOKEN", env_token)
    header_flags = ["--headers", "X-Other", "kept"]
    if header_name is not None:
        header_flags += ["--headers", header_name, "Bearer from-cli"]
    args = parser.parse_args(
        ["--transport", transport, *auth_flags, *header_flags, "https://example.com/mcp"],
    )
    captured: dict[str, t.Any] = {}

    async def capture_run(_url: str, **kwargs: t.Any) -> None:  # noqa: ANN401
        captured.update(kwargs)

    monkeypatch.setattr(cli, "run_sse_client", capture_run)
    monkeypatch.setattr(cli, "run_streamablehttp_client", capture_run)
    _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert captured["auth"] is not None
    assert captured["headers"] == {"X-Other": "kept"}


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
def test_digest_auth_sends_no_token_before_the_challenge(
    parser: ArgumentParser,
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first Digest request carries no Authorization; the second answers the challenge."""
    monkeypatch.setenv("API_ACCESS_TOKEN", "from-env")
    args = parser.parse_args(
        [
            "--transport",
            transport,
            "--username",
            "user",
            "--password",
            "password",
            "--digest",
            "https://example.com/mcp",
        ],
    )
    sent: list[str | None] = []

    def upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers.get("Authorization"))
        if len(sent) == 1:
            challenge = 'Digest realm="mcp", nonce="abc", qop="auth", algorithm=SHA-256'
            return httpx2.Response(HTTPStatus.UNAUTHORIZED, headers={"WWW-Authenticate": challenge})
        return httpx2.Response(HTTPStatus.OK)

    async def connect(
        url: str,
        *,
        headers: dict[str, str],
        auth: httpx2.Auth,
        **_kwargs: t.Any,  # noqa: ANN401
    ) -> None:
        async with httpx2.AsyncClient(
            headers=headers,
            auth=auth,
            transport=httpx2.MockTransport(upstream),
        ) as client:
            assert (await client.get(url)).status_code == HTTPStatus.OK

    monkeypatch.setattr(cli, "run_sse_client", connect)
    monkeypatch.setattr(cli, "run_streamablehttp_client", connect)
    _handle_sse_client_mode(args, logging.getLogger(__name__))

    first, second = sent
    assert first is None
    assert second is not None
    assert second.startswith('Digest username="user"')


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
@pytest.mark.parametrize(
    ("cli_headers", "expected"),
    [
        (
            [("authorization", "Bearer a"), ("Authorization", "Bearer b")],
            {"Authorization": "Bearer b"},
        ),
        (
            [("X-Api-Key", "a"), ("X-Other", "kept"), ("x-api-key", "b"), ("X-API-KEY", "c")],
            {"X-API-KEY": "c", "X-Other": "kept"},
        ),
        ([("X-Api-Key", "a"), ("X-Api-Key", "b")], {"X-Api-Key": "b"}),
    ],
)
def test_repeated_headers_collapse_to_the_last_value_in_any_case(
    parser: ArgumentParser,
    transport: str,
    cli_headers: list[tuple[str, str]],
    expected: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated --headers names keep only the last one, whatever their casing."""
    monkeypatch.delenv("API_ACCESS_TOKEN", raising=False)
    header_flags = [flag for header in cli_headers for flag in ("--headers", *header)]
    args = parser.parse_args(["--transport", transport, *header_flags, "https://example.com/mcp"])
    captured: dict[str, t.Any] = {}

    async def capture_run(_url: str, **kwargs: t.Any) -> None:  # noqa: ANN401
        captured.update(kwargs)

    monkeypatch.setattr(cli, "run_sse_client", capture_run)
    monkeypatch.setattr(cli, "run_streamablehttp_client", capture_run)
    _handle_sse_client_mode(args, logging.getLogger(__name__))

    assert captured["headers"] == expected


@pytest.mark.parametrize("value", ["-1", "65536", "99999", "abc"])
def test_port_rejects_out_of_range_values(parser: ArgumentParser, value: str) -> None:
    """Ports outside 0-65535 must fail at argument parsing, not at bind time."""
    with pytest.raises(SystemExit):
        parser.parse_args(["--port", value, "uvx", "mcp-server-fetch"])


@pytest.mark.parametrize("value", ["0", "1", "8080", "65535"])
def test_port_accepts_valid_values(parser: ArgumentParser, value: str) -> None:
    """Ports in range, including 0 for a random port, reach the server settings."""
    args = parser.parse_args(["--port", value, "uvx", "mcp-server-fetch"])
    assert _create_mcp_settings(args).port == int(value)


@pytest.mark.parametrize("value", ["-1", "65536", "99999", "abc"])
def test_sse_port_rejects_out_of_range_values(parser: ArgumentParser, value: str) -> None:
    """The deprecated --sse-port alias feeds the same listener port, so it is validated too."""
    with pytest.raises(SystemExit):
        parser.parse_args(["--sse-port", value, "uvx", "mcp-server-fetch"])


@pytest.mark.parametrize("value", ["0", "8080", "65535"])
def test_sse_port_accepts_valid_values(parser: ArgumentParser, value: str) -> None:
    """In-range --sse-port values still parse and reach the server settings."""
    args = parser.parse_args(["--sse-port", value, "uvx", "mcp-server-fetch"])
    assert _create_mcp_settings(args).port == int(value)


def test_duplicate_named_server_name_exits() -> None:
    """A repeated --named-server NAME must fail fast instead of dropping a server."""
    with pytest.raises(SystemExit):
        _configure_named_servers_from_cli(
            [("fetch", "python -c pass"), ("fetch", "python -c pass2")],
            {},
            logging.getLogger(__name__),
        )


def test_distinct_named_server_names_are_all_configured() -> None:
    """Different --named-server NAMEs each get their own server parameters."""
    params = _configure_named_servers_from_cli(
        [("fetch", "python -c pass"), ("other", "python -c pass2")],
        {},
        logging.getLogger(__name__),
    )
    assert set(params) == {"fetch", "other"}
    assert params["fetch"].args == ["-c", "pass"]
    assert params["other"].args == ["-c", "pass2"]


def test_create_mcp_settings_json_response_defaults_true(parser: ArgumentParser) -> None:
    """_create_mcp_settings keeps the buffered JSON response by default."""
    args = parser.parse_args(["uvx", "mcp-server-fetch", "--port", "8080"])
    settings = _create_mcp_settings(args)
    assert settings.json_response is True


def test_create_mcp_settings_no_json_response(parser: ArgumentParser) -> None:
    """--no-json-response leaves the streamable HTTP response as an SSE stream."""
    args = parser.parse_args(["uvx", "mcp-server-fetch", "--port", "8080", "--no-json-response"])
    settings = _create_mcp_settings(args)
    assert settings.json_response is False
