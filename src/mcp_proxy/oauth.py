"""OAuth2 client credentials authentication for a configured token endpoint."""

import math
import time
from collections.abc import AsyncGenerator
from http import HTTPStatus
from typing import NoReturn, TypeGuard

import anyio
import httpx2

from .httpx_client import custom_httpx_client

_EARLY_EXPIRY_SECONDS = 30
_TOKEN_TIMEOUT_SECONDS = 60


def _is_bearer_token(token: object) -> TypeGuard[str]:
    """Accept only visible ASCII, which is always safe in an Authorization header."""
    return isinstance(token, str) and token != "" and all("!" <= char <= "~" for char in token)


class OAuth2ClientCredentials(httpx2.Auth):
    """Fetch and cache a Bearer token with the client credentials grant.

    The SDK's own provider needs the authorization server's issuer, while the CLI takes its
    token endpoint.
    """

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        verify_ssl: bool | str | None = None,
    ) -> None:
        """Store the credentials without connecting."""
        self._verify_ssl = verify_ssl
        self._token_url = token_url
        self._credentials = httpx2.BasicAuth(client_id, client_secret)
        self._lock = anyio.Lock()
        self._token = ""
        self._expires_at = 0.0

    def sync_auth_flow(self, request: httpx2.Request) -> NoReturn:  # noqa: ARG002
        """Refuse synchronous clients instead of sending an unauthenticated request."""
        raise RuntimeError("OAuth2ClientCredentials needs an httpx2.AsyncClient")

    async def async_auth_flow(
        self,
        request: httpx2.Request,
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        """Add a current token to the request and forget the token if the server rejects it."""
        async with self._lock:
            if not time.monotonic() < self._expires_at:
                await self._fetch_token()
            token = self._token
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            # The rejected request is not replayed, because it may not be idempotent. Another
            # request may have fetched a newer token in the meantime, which must stay cached.
            async with self._lock:
                if self._token == token:
                    self._token = ""
                    self._expires_at = 0.0

    async def _fetch_token(self) -> None:
        # Token and resource requests share the CLI trust setting, including custom CAs.
        async with custom_httpx_client(
            timeout=httpx2.Timeout(_TOKEN_TIMEOUT_SECONDS),
            verify_ssl=self._verify_ssl,
        ) as client:
            response = await client.post(
                self._token_url,
                data={"grant_type": "client_credentials"},
                auth=self._credentials,
            )
        if not response.is_success:
            message = f"OAuth2 token request failed with HTTP {response.status_code}"
            raise httpx2.RequestError(message, request=response.request)
        try:
            body = response.json()
            token = body["access_token"]
            # Without expires_in the lifetime is unknown, so the next request fetches a new token.
            lifetime = float(body.get("expires_in") or 0)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            token = None
        if not _is_bearer_token(token) or not math.isfinite(lifetime):
            message = "OAuth2 token response is invalid"
            raise httpx2.RequestError(message, request=response.request)
        self._token = token
        self._expires_at = time.monotonic() + lifetime - _EARLY_EXPIRY_SECONDS
