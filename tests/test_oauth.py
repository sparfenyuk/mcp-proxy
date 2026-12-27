"""Tests for the OAuth2 client credentials flow against a real token endpoint."""

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_proxy.oauth import OAuth2ClientCredentials
from tests.test_mcp_server import BackgroundServer

CLIENT_SECRET = "client-secret-value"  # noqa: S105


@asynccontextmanager
async def token_server(
    *,
    status: int = 200,
    **fields: Any,  # noqa: ANN401
) -> AsyncIterator[tuple[OAuth2ClientCredentials, list[tuple[str, bytes]]]]:
    """Serve tokens and yield the auth object with the token requests received."""
    calls: list[tuple[str, bytes]] = []

    async def issue(request: Request) -> JSONResponse:
        calls.append((request.headers["authorization"], await request.body()))
        await anyio.sleep(0.02)
        return JSONResponse({"access_token": f"token-{len(calls)}", **fields}, status_code=status)

    app = Starlette(routes=[Route("/token", issue, methods=["POST"])])
    server = BackgroundServer(uvicorn.Config(app, port=0, log_level="error"))
    async with server.run_in_background():
        yield OAuth2ClientCredentials(f"{server.url}/token", "client", CLIENT_SECRET), calls


def upstream_client(auth: httpx2.Auth) -> httpx2.AsyncClient:
    """Echo the upstream Authorization header."""

    async def echo(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=request.headers["authorization"])

    return httpx2.AsyncClient(transport=httpx2.MockTransport(echo), auth=auth)


async def test_concurrent_requests_share_one_cached_token() -> None:
    """Fetch one token with Basic credentials, then reuse it."""
    async with token_server(expires_in=3600) as (auth, calls), upstream_client(auth) as client:
        seen: list[str] = []

        async def request() -> None:
            seen.append((await client.get("https://upstream.invalid/mcp")).text)

        async with anyio.create_task_group() as tasks:
            for _ in range(5):
                tasks.start_soon(request)

    assert seen == ["Bearer token-1"] * 5
    expected = base64.b64encode(f"client:{CLIENT_SECRET}".encode()).decode()
    assert calls == [(f"Basic {expected}", b"grant_type=client_credentials")]


@pytest.mark.parametrize("fields", [{"expires_in": 30}, {}])
async def test_token_near_or_without_expiry_is_replaced(fields: dict[str, int]) -> None:
    """Never reuse a token that is about to expire or has an unknown lifetime."""
    async with token_server(**fields) as (auth, _), upstream_client(auth) as client:
        assert (await client.get("https://upstream.invalid/mcp")).text == "Bearer token-1"
        assert (await client.get("https://upstream.invalid/mcp")).text == "Bearer token-2"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"status": 401}, "failed with HTTP 401"),
        ({"access_token": None}, "response is invalid"),
        ({"expires_in": "soon"}, "response is invalid"),
        ({"expires_in": "NaN"}, "response is invalid"),
        ({"expires_in": "Infinity"}, "response is invalid"),
    ],
)
async def test_token_failure_stops_the_request(options: dict[str, Any], message: str) -> None:
    """Report a rejected token request without the secret or an unauthenticated retry."""
    async with token_server(**options) as (auth, _), upstream_client(auth) as client:
        with pytest.raises(httpx2.RequestError, match=message) as error:
            await client.get("https://upstream.invalid/mcp")
    assert CLIENT_SECRET not in str(error.value)


def test_synchronous_client_is_refused() -> None:
    """A synchronous client must not send the request without a token."""
    auth = OAuth2ClientCredentials("https://tokens.invalid", "client", CLIENT_SECRET)
    with (
        httpx2.Client(auth=auth) as client,
        pytest.raises(RuntimeError, match="needs an httpx2"),
    ):
        client.get("https://upstream.invalid/mcp")
