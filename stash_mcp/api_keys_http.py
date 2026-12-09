"""API-key authentication for the HTTP MCP resource."""

import asyncio
from collections.abc import Sequence

from starlette._utils import get_route_path
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api_keys import APIKeyStore, APIKeyStoreError
from .oauth_mcp_sessions import BoundMCPSessions

MCP_PATHS = {"/mcp", "/mcp/"}
_KEY_REALM = 'Bearer realm="stash-mcp"'


def bearer_value(authorization: Sequence[str]) -> str | None:
    """Require exactly one Authorization header with one bearer credential."""
    if len(authorization) != 1:
        return None
    fields = authorization[0].split()
    if len(fields) != 2 or fields[0].lower() != "bearer":
        return None
    return fields[1]


class MCPKeyAuth:
    def __init__(self, store: APIKeyStore, *, read_only: bool):
        self.store = store
        self.stateful = not read_only
        self.sessions = BoundMCPSessions(store.session_secret)

    async def handle(
        self,
        token: str,
        app: ASGIApp,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        invalid_challenge: str,
    ) -> None:
        try:
            key = await asyncio.to_thread(self.store.verify, token)
        except APIKeyStoreError:
            await JSONResponse(
                {"detail": "API key store unavailable"},
                status_code=503,
                headers={"Retry-After": "5"},
            )(scope, receive, send)
            return
        if key is None:
            await JSONResponse(
                {"detail": "Authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": invalid_challenge},
            )(scope, receive, send)
            return

        # The transport and content tools only need the bound session, never the secret.
        downstream = {
            **scope,
            "headers": [
                (name, value)
                for name, value in scope["headers"]
                if name.lower() != b"authorization"
            ],
        }

        async def active() -> bool:
            return await asyncio.to_thread(self.store.is_active, key.id)

        await self.sessions.handle(
            app,
            downstream,
            receive,
            send,
            issuer="urn:stash-mcp:api-key",
            subject=key.id,
            expires_at=key.expires_at,
            stateful=self.stateful,
            is_active=active,
        )


class MCPKeyOnlyMiddleware:
    """Without an identity provider the HTTP service exposes MCP and the health probe."""

    def __init__(self, app: ASGIApp, *, keys: MCPKeyAuth):
        self.app = app
        self.keys = keys

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self.app(scope, receive, send)
            return

        path = get_route_path(scope)
        if path == "/api/health" and scope["method"] in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return

        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        if path not in MCP_PATHS:
            response = JSONResponse({"detail": "Not found"}, status_code=404)
        elif scope["scheme"] != "https":
            response = JSONResponse({"detail": "Use HTTPS for MCP API keys"}, status_code=400)
        else:
            authorization = Headers(scope=scope).getlist("authorization")
            token = bearer_value(authorization)
            invalid_challenge = _KEY_REALM + ', error="invalid_token"'
            if token is not None:
                await self.keys.handle(
                    token,
                    self.app,
                    scope,
                    receive,
                    send_private,
                    invalid_challenge=invalid_challenge,
                )
                return
            response = JSONResponse(
                {"detail": "Authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": invalid_challenge if authorization else _KEY_REALM},
            )
        await response(scope, receive, send_private)
