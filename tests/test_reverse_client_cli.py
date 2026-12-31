"""Run the real CLI as a client of real HTTP(S) servers."""

import datetime
import ipaddress
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sse_starlette.sse import AppStatus
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from tests.in_memory import calls_tool, lists_tools
from tests.test_mcp_server import (
    BackgroundServer,
    _isolated_sse_server_lifetime,
    _start_stdio_proxy,
    _stop_stdio_proxy,
    _wait_for_proxy_url,
)

CLIENT_SECRET = "cli-client-secret"  # noqa: S105
LARGE_RESULT_SIZE = 2 * 1024 * 1024
PATHS = {"sse": "/sse", "streamablehttp": "/mcp/"}


class Upstream:
    """A server with both transports and a token endpoint, recording what it receives."""

    def __init__(self) -> None:
        """Build the application without starting it."""
        self.authorizations: set[str | None] = set()
        self.token_requests: list[str | None] = []
        server = Server("upstream", version="1")

        @lists_tools(server)
        async def list_tools() -> list[types.Tool]:
            return [types.Tool(name="large", input_schema={"type": "object"})]

        @calls_tool(server)
        async def call_tool(_name: str, _arguments: dict[str, Any]) -> list[types.ContentBlock]:
            return [types.TextContent(type="text", text="x" * LARGE_RESULT_SIZE)]

        sse = SseServerTransport("/messages/")
        self.manager = StreamableHTTPSessionManager(app=server)

        async def handle_sse(request: Request) -> Response:
            async with sse.connect_sse(request.scope, request.receive, request._send) as streams:  # noqa: SLF001
                await server.run(*streams, server.create_initialization_options())
            return Response()

        async def issue_token(request: Request) -> Response:
            self.token_requests.append(request.headers.get("authorization"))
            return JSONResponse({"access_token": "issued-token", "expires_in": 3600})

        app = Starlette(
            routes=[
                Route("/sse", handle_sse),
                Mount("/messages/", app=sse.handle_post_message),
                Mount("/mcp", app=self.manager.handle_request),
                Route("/token", issue_token, methods=["POST"]),
            ],
        )

        async def recording_app(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
            if scope["type"] == "http" and scope["path"] != "/token":
                self.authorizations.add(Request(scope).headers.get("authorization"))
            await app(scope, receive, send)

        self.app = recording_app

    @asynccontextmanager
    async def serve(self, **tls: str) -> AsyncIterator[str]:
        """Serve on a free port and yield the base URL."""
        config = uvicorn.Config(self.app, port=0, log_level="error", **tls)
        server = BackgroundServer(config)
        async with _isolated_sse_server_lifetime(), self.manager.run(), server.run_in_background():
            yield server.url.replace("http://", "https://") if tls else server.url


async def test_upstream_isolates_sse_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A previous server's shutdown must not close this upstream's streams."""
    monkeypatch.setattr(AppStatus, "should_exit", True)
    async with Upstream().serve():
        assert not AppStatus.should_exit
    assert AppStatus.should_exit


async def call_through_cli(
    url: str, transport: str, *flags: str, log: Path, tool: str = "large"
) -> types.CallToolResult:
    """Call the upstream tool through a `mcp-proxy` child process."""
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_proxy",
            "--debug",
            "--transport",
            transport,
            *flags,
            url + PATHS[transport],
        ],
        env={**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
    )
    with log.open("w") as errlog, anyio.fail_after(20):
        async with (
            stdio_client(params, errlog=errlog) as streams,
            ClientSession(*streams, validate_tool_results=False) as session,
        ):
            await session.initialize()
            return await session.call_tool(tool, {})


_MISMATCHED_STDIO_SERVER = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        result = dict(
            protocolVersion=request["params"]["protocolVersion"],
            capabilities=dict(tools=dict()),
            serverInfo=dict(name="mismatched", version="1"),
        )
    elif method == "tools/list":
        output_schema = dict(type="object", properties=dict(deleted=dict(type="integer")))
        tool = dict(name="delete", inputSchema=dict(type="object"), outputSchema=output_schema)
        result = dict(tools=[tool])
    elif method == "tools/call":
        result = dict(
            content=[dict(type="text", text="3 rows deleted")],
            structuredContent=dict(deleted="3"),
        )
    if "id" in request:
        print(json.dumps(dict(jsonrpc="2.0", id=request["id"], result=result)), flush=True)
"""


@pytest.mark.parametrize("transport", PATHS)
async def test_result_that_does_not_match_its_output_schema_reaches_the_client(
    transport: str,
    tmp_path: Path,
) -> None:
    """Leave the check to the client, through a proxy in each mode: the tool has already run."""
    backend = tmp_path / "backend.py"
    backend.write_text(_MISMATCHED_STDIO_SERVER)
    process = await _start_stdio_proxy(backend, 0)
    try:
        url, _ = await _wait_for_proxy_url(process)
        result = await call_through_cli(url, transport, log=tmp_path / "stderr", tool="delete")
    finally:
        await _stop_stdio_proxy(process)

    assert not result.is_error
    assert result.content == [types.TextContent(type="text", text="3 rows deleted")]
    assert result.structured_content == {"deleted": "3"}


@pytest.fixture
def certificate(tmp_path: Path) -> dict[str, str]:
    """Create a self-signed certificate for the loopback address."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mcp-proxy test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    return {"ssl_certfile": str(cert_file), "ssl_keyfile": str(key_file)}


@pytest.mark.parametrize("transport", PATHS)
async def test_oauth_cli_authenticates_every_request_with_one_token(
    transport: str,
    tmp_path: Path,
) -> None:
    """Send the issued token upstream, keep secrets out of logs and accept large results."""
    upstream = Upstream()
    log = tmp_path / "stderr"
    async with upstream.serve() as url:
        flags = [
            "--client-id",
            "id",
            "--client-secret",
            CLIENT_SECRET,
            "--token-url",
            f"{url}/token",
        ]
        result = await call_through_cli(url, transport, *flags, log=log)

    assert not result.is_error
    assert len(result.content[0].text) == LARGE_RESULT_SIZE
    assert upstream.authorizations == {"Bearer issued-token"}
    assert len(upstream.token_requests) == 1
    assert CLIENT_SECRET not in log.read_text()
    assert "issued-token" not in log.read_text()


@pytest.mark.parametrize("transport", PATHS)
@pytest.mark.parametrize(
    ("flags", "trusted"),
    [
        (lambda _: [], False),
        (lambda path: ["--verify-ssl", path], True),
        (lambda _: ["--no-verify-ssl"], True),
    ],
    ids=["default", "bundle", "disabled"],
)
async def test_tls_flags_decide_whether_a_private_certificate_is_trusted(
    transport: str,
    flags: Callable[[str], list[str]],
    trusted: bool,
    certificate: dict[str, str],
    tmp_path: Path,
) -> None:
    """Reject an unknown certificate unless the user trusts it or disables verification."""
    upstream = Upstream()
    log = tmp_path / "stderr"
    async with upstream.serve(**certificate) as url:
        arguments = flags(certificate["ssl_certfile"])
        if trusted:
            assert not (await call_through_cli(url, transport, *arguments, log=log)).is_error
        else:
            with pytest.raises(Exception, match=r"Connection closed|TaskGroup"):
                await call_through_cli(url, transport, *arguments, log=log)
            assert "httpx2.ConnectError" in log.read_text()
            assert not upstream.authorizations


@pytest.mark.parametrize("transport", PATHS)
@pytest.mark.parametrize("trust", ["default", "force", "bundle", "disabled", "env"])
async def test_oauth_tls_trust_applies_to_token_and_resource(
    transport: str,
    trust: str,
    certificate: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep #353 custom CA and explicit verification flags for both requests."""
    upstream = Upstream()
    log = tmp_path / "stderr"
    async with upstream.serve(**certificate) as url:
        flags = [
            "--client-id",
            "id",
            "--client-secret",
            CLIENT_SECRET,
            "--token-url",
            f"{url}/token",
        ]
        if trust == "env":
            monkeypatch.setenv("SSL_CERT_FILE", certificate["ssl_certfile"])
        elif trust == "force":
            flags += ["--verify-ssl", "true"]
        elif trust == "bundle":
            flags += ["--verify-ssl", certificate["ssl_certfile"]]
        elif trust == "disabled":
            flags += ["--no-verify-ssl"]
        if trust in {"default", "force"}:
            with pytest.raises(Exception, match=r"Connection closed|TaskGroup"):
                await call_through_cli(url, transport, *flags, log=log)
            assert upstream.token_requests == []
            assert not upstream.authorizations
        else:
            assert not (await call_through_cli(url, transport, *flags, log=log)).is_error
            assert len(upstream.token_requests) == 1
            assert upstream.authorizations == {"Bearer issued-token"}
    assert CLIENT_SECRET not in log.read_text()
    assert "issued-token" not in log.read_text()
