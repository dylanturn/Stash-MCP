"""Authentication boundary for the HTTP application, including the mounted MCP server."""

import logging
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI
from starlette._utils import get_route_path
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api import add_bearer_cors
from .api_keys import API_KEY_PREFIX, APIKeyStore
from .api_keys_http import MCP_PATHS, MCPKeyAuth, bearer_value
from .oauth_bearer import (
    BearerVerifier,
    InsufficientScope,
    InvalidBearerToken,
    IssuerUnavailable,
    OIDCProvider,
    bearer_challenge,
    install_resource_metadata,
)
from .oauth_mcp_sessions import BoundMCPSessions
from .oauth_settings import OAuthSettings
from .oauth_ui import BrowserOIDC

_METADATA = "/.well-known/oauth-protected-resource"
_PUBLIC_READS = {
    _METADATA,
    _METADATA + "/mcp",
    "/ui/mermaid-preview",
    "/static/mermaid-preview.js",
    "/static/vendor/mermaid.min.js",
}
_SAFE = {"GET", "HEAD"}


class _CallbackLogFilter(logging.Filter):
    """Uvicorn access records normally include the authorization code and state."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path, _, _ = args[2].partition("?")
            if path == "/auth/callback":
                record.args = (*args[:2], path, *args[3:])
        return True


def _same_origin_write(headers: Headers, origin: str) -> bool:
    origins = headers.getlist("origin")
    if origins:
        return origins == [origin]
    referers = headers.getlist("referer")
    if len(referers) != 1:
        return False
    try:
        parsed = urlsplit(referers[0])
    except ValueError:
        return False
    return f"{parsed.scheme}://{parsed.netloc}" == origin


class OAuthHTTPMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: OAuthSettings,
        browser: BrowserOIDC,
        verifier: BearerVerifier,
        stateful: bool,
        keys: MCPKeyAuth | None = None,
    ):
        self.app = app
        self.settings = settings
        self.browser = browser
        self.verifier = verifier
        self.sessions = BoundMCPSessions(settings.session_secret)
        self.stateful = stateful
        self.keys = keys
        self.challenge_url = settings.public_base_url + _METADATA + "/mcp"
        public = urlsplit(settings.public_base_url)
        self.hosts = {public.netloc}
        if public.port is None:
            self.hosts.add(public.netloc + ":443")

    def challenge(self, error: str | None = None) -> JSONResponse:
        insufficient = error == "insufficient_scope"
        return JSONResponse(
            {"detail": "Insufficient scope" if insufficient else "Authentication required"},
            status_code=403 if insufficient else 401,
            headers={
                "WWW-Authenticate": bearer_challenge(
                    self.challenge_url,
                    error=error,
                    scopes=self.settings.scopes,
                )
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return

        # Match Starlette's router even if the ASGI server supplies a root_path.
        path, method = get_route_path(scope), scope["method"]
        if path == "/api/health" and method in _SAFE:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        if scope["scheme"] != "https" or len(hosts) != 1 or hosts[0].lower() not in self.hosts:
            await JSONResponse({"detail": "Use the configured HTTPS origin"}, status_code=400)(
                scope, receive, send
            )
            return

        if method in _SAFE and path in _PUBLIC_READS:
            await self.app(scope, receive, send)
            return

        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["Cache-Control"] = "no-store"
                # A stricter referrer policy can produce an opaque Origin on form POSTs.
                response_headers.setdefault("Referrer-Policy", "same-origin")
            await send(message)

        if path in {"/auth/login", "/auth/callback", "/auth/logout"}:
            # The browser flow validates its own state, nonce and logout token.
            await self.app(scope, receive, send_private)
            return

        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        authorization = headers.getlist("authorization")
        if authorization:
            token = bearer_value(authorization)
            if token is None:
                response = self.challenge("invalid_token")
            elif token.startswith(API_KEY_PREFIX):
                if self.keys is not None and path in MCP_PATHS:
                    await self.keys.handle(
                        token, self.app, scope, receive, send_private,
                        invalid_challenge=bearer_challenge(
                            self.challenge_url, error="invalid_token", scopes=self.settings.scopes
                        ),
                    )
                    return
                response = self.challenge("invalid_token")
            else:
                try:
                    principal = await self.verifier.verify(token)
                except InvalidBearerToken:
                    response = self.challenge("invalid_token")
                except InsufficientScope:
                    response = self.challenge("insufficient_scope")
                except IssuerUnavailable:
                    response = JSONResponse(
                        {"detail": "Identity provider unavailable"},
                        status_code=503,
                        headers={"Retry-After": "30"},
                    )
                else:
                    if is_mcp:
                        await self.sessions.handle(
                            self.app,
                            scope,
                            receive,
                            send_private,
                            issuer=principal.issuer,
                            subject=principal.subject,
                            client_id=principal.client_id,
                            expires_at=principal.expires_at,
                            stateful=self.stateful,
                        )
                    else:
                        await self.app(scope, receive, send_private)
                    return
        elif is_mcp:
            response = self.challenge()
        elif self.browser.principal(Request(scope)) is not None:
            origins = headers.getlist("origin")
            origin = self.settings.public_base_url
            if (origins and origins != [origin]) or (
                method not in _SAFE and not _same_origin_write(headers, origin)
            ):
                response = JSONResponse({"detail": "Same-origin request required"}, status_code=403)
            else:
                await self.app(scope, receive, send_private)
                return
        elif (
            method in _SAFE
            and (path == "/ui" or path.startswith("/ui/"))
            and not (path.startswith("/ui/raw/") or path == "/ui/search")
        ):
            request = Request(scope)
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query
            response = RedirectResponse(
                "/auth/login?" + urlencode({"next": target}), status_code=303
            )
        else:
            response = self.challenge()
        await response(scope, receive, send_private)


def install_oauth(
    app: FastAPI,
    settings: OAuthSettings,
    *,
    read_only: bool,
    allowed_origins: tuple[str, ...],
    key_store: APIKeyStore | None = None,
) -> None:
    provider = OIDCProvider(settings.issuer)
    browser = BrowserOIDC(settings, provider)
    verifier = BearerVerifier(
        settings.issuer,
        settings.audience,
        settings.scopes,
        ui_client_id=settings.client_id,
        provider=provider,
    )

    @asynccontextmanager
    async def oauth_lifespan(_app):
        access_log = logging.getLogger("uvicorn.access")
        callback_filter = _CallbackLogFilter()
        access_log.addFilter(callback_filter)
        try:
            yield
        finally:
            access_log.removeFilter(callback_filter)
            await provider.aclose()

    router = APIRouter(lifespan=oauth_lifespan)
    router.include_router(browser.router)
    if key_store is not None:
        from .api_keys_ui import build_key_router

        router.include_router(build_key_router(browser, key_store))
    app.include_router(router)
    install_resource_metadata(
        app, settings.public_base_url + "/mcp", settings.issuer, settings.scopes
    )
    app.add_middleware(
        OAuthHTTPMiddleware,
        settings=settings,
        browser=browser,
        verifier=verifier,
        stateful=not read_only,
        keys=MCPKeyAuth(key_store, read_only=read_only) if key_store is not None else None,
    )
    add_bearer_cors(app, (settings.public_base_url, *allowed_origins))
