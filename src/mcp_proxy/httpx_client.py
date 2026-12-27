"""HTTP request logging patch for MCP proxy.

This module patches the create_mcp_http_client function to add comprehensive
request and response logging capabilities.
"""

import logging
import ssl
from pathlib import Path
from typing import Any

import httpx2

logger = logging.getLogger(__name__)


def custom_httpx_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    verify_ssl: bool | str | None = None,
    *,
    client_class: type[httpx2.AsyncClient] | None = None,
) -> httpx2.AsyncClient:
    """Create a standardized httpx AsyncClient with MCP defaults and logging.

    This is a replacement for the original create_mcp_http_client that adds
    comprehensive request/response logging capabilities.

    Args:
        headers: Optional headers to include with all requests.
        timeout: Request timeout as httpx2.Timeout object.
        auth: Optional authentication handler.
        verify_ssl: Control SSL verification. Use False to disable
            or a path to a certificate bundle.
        client_class: Optional AsyncClient subclass for specialized transports.

    Returns:
        Configured httpx2.AsyncClient instance with MCP defaults and logging.
    """
    # Set MCP defaults (copied from original implementation). The read
    # timeout stays long (300s, like the SDK's MCP_DEFAULT_SSE_READ_TIMEOUT)
    # because a server may hold a response stream open; a plain 30s default
    # would kill an idle SSE stream after 30s of silence.
    kwargs: dict[str, Any] = {
        "timeout": timeout if timeout is not None else httpx2.Timeout(30.0, read=300.0),
        "headers": headers,
        "auth": auth,
    }
    kwargs["follow_redirects"] = False

    if verify_ssl is not None:
        normalized_verify: bool | str
        if isinstance(verify_ssl, str):
            lowered = verify_ssl.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                normalized_verify = True
            elif lowered in {"0", "false", "no", "off"}:
                normalized_verify = False
            else:
                normalized_verify = verify_ssl
        else:
            normalized_verify = verify_ssl

        if isinstance(normalized_verify, str):
            is_dir = Path(normalized_verify).is_dir()
            kwargs["verify"] = ssl.create_default_context(
                cafile=None if is_dir else normalized_verify,
                capath=normalized_verify if is_dir else None,
            )
        else:
            kwargs["verify"] = normalized_verify

        if isinstance(normalized_verify, bool):
            logger.debug(
                "Configured httpx2.AsyncClient verify=%s (SSL verification %s).",
                normalized_verify,
                "enabled" if normalized_verify else "disabled",
            )
        else:
            logger.debug("Configured httpx2.AsyncClient with a custom certificate bundle.")

    # Add logging event hooks
    async def log_request(request: httpx2.Request) -> None:
        """Log HTTP request details."""
        logger.info("HTTP Request: %s", request.method)

    async def log_response(response: httpx2.Response) -> None:
        """Log HTTP response details."""
        logger.info(
            "HTTP Response: %s - %d",
            response.request.method,
            response.status_code,
        )

    # Add event hooks
    kwargs["event_hooks"] = {
        "request": [log_request],
        "response": [log_response],
    }

    return (client_class or httpx2.AsyncClient)(**kwargs)
