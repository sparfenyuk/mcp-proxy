"""The client session the proxy uses towards the server it proxies."""

import logging
import typing as t
from datetime import timedelta

import anyio
from mcp import types
from mcp.client.session import ClientSession
from mcp.shared.message import MessageMetadata
from mcp.shared.session import ProgressFnT
from pydantic import BaseModel

logger = logging.getLogger(__name__)

_ResultT = t.TypeVar("_ResultT", bound=BaseModel)

# How long a cancelled request may spend telling the server about it.
CANCEL_NOTIFICATION_TIMEOUT_SECONDS = 1.0


class ProxyClientSession(ClientSession):
    """Tell the proxied server when a request sent to it is cancelled.

    A client that cancels a request through the proxy cancels the proxy's handler for it,
    and with it the request this session sent upstream. The MCP Python SDK 1.x does not
    send ``notifications/cancelled`` when that happens, so the proxied server would go on
    running the request. This sends it.
    """

    async def send_request(
        self,
        request: types.ClientRequest,
        result_type: type[_ResultT],
        request_read_timeout_seconds: timedelta | None = None,
        metadata: MessageMetadata = None,
        progress_callback: ProgressFnT | None = None,
    ) -> _ResultT:
        """Send ``request``; if the caller is cancelled while it waits, cancel it upstream."""
        # BaseSession.send_request takes this id before its first await.
        request_id = self._request_id
        try:
            return await super().send_request(
                request,
                result_type,
                request_read_timeout_seconds,
                metadata,
                progress_callback,
            )
        except anyio.get_cancelled_exc_class():
            # The spec forbids cancelling initialize.
            if not isinstance(request.root, types.InitializeRequest):
                await self._notify_cancelled(request_id)
            raise

    async def _notify_cancelled(self, request_id: int) -> None:
        notification = types.ClientNotification(
            types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=request_id),
            ),
        )
        with anyio.move_on_after(CANCEL_NOTIFICATION_TIMEOUT_SECONDS, shield=True):
            try:
                await self.send_notification(notification)
            except Exception as exc:  # noqa: BLE001 - the transport may already be closed
                logger.debug("Could not cancel request %s upstream: %s", request_id, exc)
