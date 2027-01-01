"""Tests for the OAuth2 client credentials flow against a real token endpoint."""
# ruff: noqa: PLR2004

import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import anyio.lowlevel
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
    first: dict[str, Any] | None = None,
    **fields: Any,  # noqa: ANN401
) -> AsyncIterator[tuple[OAuth2ClientCredentials, list[tuple[str, bytes]]]]:
    """Serve tokens and yield the auth object with the token requests received.

    The fields in ``first`` change only the first token response.
    """
    calls: list[tuple[str, bytes]] = []

    async def issue(request: Request) -> JSONResponse:
        calls.append((request.headers["authorization"], await request.body()))
        body = {"access_token": f"token-{len(calls)}", **fields}
        if first and len(calls) == 1:
            body |= first
        await anyio.sleep(0.02)
        return JSONResponse(body, status_code=status)

    app = Starlette(routes=[Route("/token", issue, methods=["POST"])])
    server = BackgroundServer(uvicorn.Config(app, port=0, log_level="error"))
    async with server.run_in_background():
        yield OAuth2ClientCredentials(f"{server.url}/token", "client", CLIENT_SECRET), calls


async def echo(request: httpx2.Request) -> httpx2.Response:
    """Echo the upstream Authorization header."""
    return httpx2.Response(200, text=request.headers["authorization"])


def upstream_client(
    auth: httpx2.Auth,
    handler: Callable[[httpx2.Request], Awaitable[httpx2.Response]] = echo,
) -> httpx2.AsyncClient:
    """Create a client whose upstream server is ``handler``."""
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=auth)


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


@pytest.mark.parametrize(
    "fields",
    [
        {"expires_in": 30},
        {"expires_in": "30"},
        {"expires_in": 0},
        {"expires_in": None},
        {"expires_in": True},
        {"expires_in": False},
        {"expires_in": -1},
        {"expires_in": "-100"},
        {"expires_in": ""},
        {},
    ],
)
async def test_token_near_or_without_expiry_is_replaced(fields: dict[str, Any]) -> None:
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


@pytest.mark.parametrize(
    "first",
    [
        {"access_token": ""},
        {"access_token": "bad\r\nX-Injected: 1"},
        {"access_token": "bad\n"},
        {"access_token": "bad "},
        {"access_token": "bad token"},
        {"access_token": "bad\ttoken"},
        {"access_token": "bad\x00token"},
        {"access_token": "bad\x7ftoken"},
        {"access_token": "t\u00f8k\u00ebn"},
        {"access_token": ["token"]},
        pytest.param({"expires_in": 10**400}, id="{'expires_in': 10**400}"),
        {"expires_in": [3600]},
    ],
    ids=ascii,
)
async def test_invalid_token_response_is_not_sent_or_cached(first: dict[str, Any]) -> None:
    """Fail only the request that fetched the invalid token, before it reaches the upstream."""
    sent: list[str] = []

    async def upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers["authorization"])
        return httpx2.Response(200)

    async with (
        token_server(first=first, expires_in=3600) as (auth, calls),
        upstream_client(auth, upstream) as client,
    ):
        with pytest.raises(httpx2.RequestError, match=r"^OAuth2 token response is invalid$"):
            await client.get("https://upstream.invalid/mcp")
        assert sent == []
        for _ in range(2):
            await client.get("https://upstream.invalid/mcp")

    assert sent == ["Bearer token-2"] * 2
    assert len(calls) == 2


async def test_token_may_use_all_visible_ascii() -> None:
    """Keep accepting every token that is safe in a header."""
    token = "".join(map(chr, range(0x21, 0x7F)))
    async with (
        token_server(access_token=token, expires_in=3600) as (auth, _),
        upstream_client(auth) as client,
    ):
        assert (await client.get("https://upstream.invalid/mcp")).text == f"Bearer {token}"


async def test_upstream_401_discards_the_token_without_a_replay() -> None:
    """Return the 401 to the caller and fetch a new token only for the next request."""
    sent: list[tuple[str, bytes]] = []

    async def upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.headers["authorization"], await request.aread()))
        return httpx2.Response(401 if sent[-1][0] == "Bearer token-1" else 200)

    async with (
        token_server(expires_in=3600) as (auth, calls),
        upstream_client(auth, upstream) as client,
    ):
        rejected = await client.post("https://upstream.invalid/mcp", content=b"first")
        assert rejected.status_code == 401
        assert sent == [("Bearer token-1", b"first")]
        assert len(calls) == 1

        for content in (b"second", b"third"):
            response = await client.post("https://upstream.invalid/mcp", content=content)
            assert response.status_code == 200

    assert sent[1:] == [("Bearer token-2", b"second"), ("Bearer token-2", b"third")]
    assert len(calls) == 2


@pytest.mark.parametrize("status", [400, 403, 404, 500])
async def test_other_upstream_errors_keep_the_token(status: int) -> None:
    """Only a 401 says that the token itself was rejected."""

    async def upstream(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status)

    async with (
        token_server(expires_in=3600) as (auth, calls),
        upstream_client(auth, upstream) as client,
    ):
        for _ in range(2):
            assert (await client.get("https://upstream.invalid/mcp")).status_code == status

    assert len(calls) == 1


@pytest.mark.parametrize("during_refresh", [False, True])
async def test_late_401_keeps_a_newer_token(during_refresh: bool) -> None:
    """A 401 for an old token must not discard the token that already replaced it."""
    slow_sent = anyio.Event()
    answer_slow = anyio.Event()
    seen: dict[str, tuple[int, str]] = {}

    async def upstream(request: httpx2.Request) -> httpx2.Response:
        authorization = request.headers["authorization"]
        if request.url.path == "/slow":
            slow_sent.set()
            await answer_slow.wait()
        status = 401 if authorization == "Bearer token-1" else 200
        return httpx2.Response(status, text=authorization)

    with anyio.fail_after(10):
        async with (
            token_server(expires_in=3600) as (auth, calls),
            upstream_client(auth, upstream) as client,
        ):

            async def request(name: str) -> None:
                response = await client.get(f"https://upstream.invalid/{name}")
                seen[name] = (response.status_code, response.text)

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(request, "slow")
                await slow_sent.wait()
                await request("revoked")
                tasks.start_soon(request, "refreshed")
                # Answer the slow request while the new token is being fetched, or after that.
                while len(calls) < 2 or not (during_refresh or "refreshed" in seen):
                    await anyio.lowlevel.checkpoint()
                answer_slow.set()
            await request("last")

    assert seen == {
        "slow": (401, "Bearer token-1"),
        "revoked": (401, "Bearer token-1"),
        "refreshed": (200, "Bearer token-2"),
        "last": (200, "Bearer token-2"),
    }
    assert len(calls) == 2


def test_synchronous_client_is_refused() -> None:
    """A synchronous client must not send the request without a token."""
    auth = OAuth2ClientCredentials("https://tokens.invalid", "client", CLIENT_SECRET)
    with (
        httpx2.Client(auth=auth) as client,
        pytest.raises(RuntimeError, match="needs an httpx2"),
    ):
        client.get("https://upstream.invalid/mcp")
