"""Bind Streamable HTTP session handles to the verified OAuth principal."""

import hmac
import json
import re
import time
from collections.abc import Awaitable, Callable

import anyio
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_HEADER = b"mcp-session-id"
# MCP IDs consist of visible ASCII. The SDK currently issues 32-character UUIDs.
_SESSION_ID = re.compile(rb"[!-~]{1,256}")
_DIGEST_LENGTH = 64  # SHA-256 in hex
_REVOCATION_INTERVAL = 5.0  # Seconds between checks on an idle API-key stream.


async def _serve_while_authorized(
    app: ASGIApp,
    scope: Scope,
    receive: Receive,
    send: Send,
    expires_at: float,
    is_active: Callable[[], Awaitable[bool]] | None,
) -> None:
    """Close expired or revoked streams and let previously authorized POSTs finish."""
    streaming = False
    finished = False
    authorization_ended = False
    lock = anyio.Lock()

    async def authorized() -> bool:
        remaining = expires_at - time.time()
        if remaining <= 0:
            return False
        if is_active is None:
            return True
        # API-key storage is shared across workers. A failed or stalled lookup
        # cannot authorize another event, even if admission succeeded earlier.
        try:
            with anyio.fail_after(min(remaining, _REVOCATION_INTERVAL)):
                active = await is_active()
        except Exception:
            return False
        return active and time.time() < expires_at

    async with anyio.create_task_group() as timers:
        with anyio.CancelScope() as request_scope:

            async def stream_body(message: Message | None) -> bool:
                """Check access and optionally send a body. Return whether the stream is open."""
                nonlocal finished, authorization_ended
                async with lock:
                    if finished:
                        return False
                    if not await authorized():
                        authorization_ended = True
                        message = {"type": "http.response.body", "body": b""}
                    if message is not None:
                        finished = not message.get("more_body", False)
                        await send(message)
                if authorization_ended and scope["method"] == "GET":
                    request_scope.cancel()  # Release the SDK's standalone event subscription.
                return not finished

            async def watch_authorization() -> None:
                while True:
                    delay = max(0, expires_at - time.time())
                    await anyio.sleep(
                        delay if is_active is None else min(delay, _REVOCATION_INTERVAL)
                    )
                    if not await stream_body(None):
                        return

            async def send_limited(message: Message) -> None:
                nonlocal streaming
                if message["type"] == "http.response.start":
                    streaming = any(
                        name.lower() == b"content-type"
                        and value.split(b";", 1)[0].strip().lower() == b"text/event-stream"
                        for name, value in message.get("headers", [])
                    )
                    await send(message)
                    if streaming:
                        timers.start_soon(watch_authorization)
                elif streaming and message["type"] == "http.response.body":
                    await stream_body(message)
                else:
                    await send(message)

            async def receive_while_active() -> Message:
                message = await receive()
                if (
                    message["type"] == "http.disconnect"
                    and authorization_ended
                    and scope["method"] == "POST"
                ):
                    # ASGI servers report disconnect as soon as our EOF is sent.
                    # Leave the SDK's POST handler running until the tool call finishes.
                    await anyio.sleep_forever()
                return message

            try:
                await app(scope, receive_while_active, send_limited)
            finally:
                timers.cancel_scope.cancel()


class BoundMCPSessions:
    """Authenticate SDK-generated IDs without keeping a second session registry.

    Use only after validating the bearer token. The SDK retains responsibility
    for session creation and expiry. Stateless transports only limit SSE lifetime.
    """

    def __init__(self, secret: str) -> None:
        self._key = hmac.digest(secret.encode(), b"stash-mcp/oauth/session-id/v1", "sha256")

    async def handle(
        self,
        app: ASGIApp,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        issuer: str,
        subject: str,
        expires_at: float,
        client_id: str | None = None,
        stateful: bool = True,
        is_active: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        if not stateful:
            await _serve_while_authorized(app, scope, receive, send, expires_at, is_active)
            return

        # A refreshed token for this subject and OAuth client keeps the handle.
        # JSON framing keeps even arbitrary Unicode claim values unambiguous.
        principal = json.dumps([issuer, subject, client_id], separators=(",", ":")).encode()

        def bind(session_id: bytes) -> bytes:
            signature = hmac.digest(self._key, principal + b"\0" + session_id, "sha256")
            return session_id + b"." + signature.hex().encode("ascii")

        headers = scope["headers"]
        presented = [value for name, value in headers if name.lower() == _HEADER]
        if presented:
            handle = presented[0]
            session_id = b""
            if len(presented) == 1 and len(handle) <= 256 + 1 + _DIGEST_LENGTH:
                session_id, _, _ = handle.rpartition(b".")
            if not _SESSION_ID.fullmatch(session_id) or not hmac.compare_digest(
                handle, bind(session_id)
            ):
                # Match the SDK's response for an unknown or expired session.
                response = JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": "server-error",
                        "error": {"code": -32600, "message": "Session not found"},
                    },
                    status_code=404,
                    headers={"Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
            scope = {
                **scope,
                "headers": [
                    (_HEADER, session_id) if name.lower() == _HEADER else (name, value)
                    for name, value in headers
                ],
            }

        async def send_bound(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if name.lower() == _HEADER:
                        if not _SESSION_ID.fullmatch(value):
                            raise ValueError("Invalid MCP session ID from transport.")
                        value = bind(value)
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await _serve_while_authorized(app, scope, receive, send_bound, expires_at, is_active)
