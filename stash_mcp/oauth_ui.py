"""OIDC authorization-code login and browser sessions for the web interface."""

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import jwt
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oauth2 import OAuth2Client
from authlib.oidc.core import CodeIDToken
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Request
from joserfc.errors import JoseError
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .oauth_bearer import InvalidBearerToken, IssuerUnavailable, is_https_endpoint

if TYPE_CHECKING:
    from .oauth_bearer import OIDCProvider
    from .oauth_settings import OAuthSettings

SESSION_COOKIE = "__Host-stash-session"
PENDING_COOKIE = "__Host-stash-oidc-pending"
_SESSION_TTL = 3600
_PENDING_TTL = 600
_HOME = "/ui/browse/"
_AUTH_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
}


def _return_path(value: str) -> str:
    """Return a local UI path only, including its original query and heading."""
    if len(value.encode()) > 1024 or not (value == "/ui" or value.startswith("/ui/")):
        return _HOME
    try:
        path = urlsplit(value).path
    except ValueError:
        return _HOME
    decoded = unquote(value)
    if "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return _HOME
    if any(part in {".", ".."} for part in unquote(path).split("/")):
        return _HOME
    return value


def _https_endpoint(value: object) -> str:
    if is_https_endpoint(value):
        return value
    raise IssuerUnavailable("The identity provider has no usable HTTPS login endpoint.")


def _page(message: str, *, status: int = 200, extra: str = "") -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Stash sign-in</title>"
        f"<main><h1>{html.escape(message)}</h1>{extra}</main></html>",
        status_code=status,
        headers=_AUTH_HEADERS,
    )


def _set_cookie(response: Response, name: str, value: str, ttl: int) -> None:
    response.set_cookie(
        name, value, max_age=ttl, path="/", secure=True, httponly=True, samesite="lax"
    )


def _forget_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


class BrowserOIDC:
    """Use the configured provider for identity and independent, short-lived browser cookies."""

    def __init__(
        self,
        settings: "OAuthSettings",
        provider: "OIDCProvider",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.provider = provider
        self.transport = transport
        self.callback_url = _https_endpoint(settings.public_base_url + "/auth/callback")
        _https_endpoint(settings.issuer)
        self._resource = {"resource": settings.public_base_url + "/mcp"} if settings.scopes else {}

        # Bind both purposes to this client/deployment as well as the shared
        # secret. All replicas can verify the same browser-bound login exchange.
        def cipher(purpose: str) -> Fernet:
            context = json.dumps(
                [
                    "stash-oidc-v1",
                    purpose,
                    settings.issuer,
                    settings.client_id,
                    settings.public_base_url,
                    sorted(settings.scopes),
                ]
            ).encode()
            key = hmac.digest(settings.session_secret.encode(), context, hashlib.sha256)
            return Fernet(base64.urlsafe_b64encode(key))

        self._session = cipher("session")
        self._pending = cipher("pending")
        self.router = APIRouter(include_in_schema=False)
        self.router.add_api_route("/auth/login", self.login, methods=["GET"])
        self.router.add_api_route("/auth/callback", self.callback, methods=["GET"])
        self.router.add_api_route("/auth/logout", self.logout, methods=["GET", "POST"])

    @staticmethod
    def _read(cookie: str | None, cipher: Fernet, ttl: int) -> dict:
        if not cookie or len(cookie) > 4096:
            return {}
        try:
            data = json.loads(cipher.decrypt(cookie.encode(), ttl=ttl))
        except (InvalidToken, ValueError, UnicodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _session_data(self, request: Request) -> dict:
        data = self._read(request.cookies.get(SESSION_COOKIE), self._session, _SESSION_TTL)
        if not isinstance(data.get("until"), int) or data["until"] <= time.time():
            return {}
        return data

    def principal(self, request: Request) -> str | None:
        return self._session_data(request).get("sub")

    def logout_csrf(self, request: Request) -> str | None:
        return self._session_data(request).get("csrf")

    async def login(self, request: Request) -> Response:
        destination = _return_path(request.query_params.get("next", _HOME))
        if self.principal(request):
            return RedirectResponse(destination, status_code=303, headers=_AUTH_HEADERS)
        try:
            metadata = await self.provider.metadata()
            endpoint = _https_endpoint(metadata.get("authorization_endpoint"))
            if "S256" not in metadata.get("code_challenge_methods_supported", ["S256"]):
                raise IssuerUnavailable("The provider does not support S256 PKCE.")
            if "RS256" not in metadata.get("id_token_signing_alg_values_supported", ["RS256"]):
                raise IssuerUnavailable("The provider does not support RS256 identity tokens.")
        except (IssuerUnavailable, TypeError):
            return _page("The identity provider is unavailable.", status=503)

        pending = {
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "verifier": secrets.token_urlsafe(48),
            "next": destination,
        }
        scope = " ".join(dict.fromkeys(("openid", *self.settings.scopes)))
        client = OAuth2Client(
            None,
            self.settings.client_id,
            redirect_uri=self.callback_url,
            scope=scope,
            code_challenge_method="S256",
        )
        location, _ = client.create_authorization_url(
            endpoint,
            state=pending["state"],
            nonce=pending["nonce"],
            code_verifier=pending["verifier"],
            **self._resource,
        )
        response = RedirectResponse(location, status_code=303, headers=_AUTH_HEADERS)
        _set_cookie(
            response,
            PENDING_COOKIE,
            self._pending.encrypt(json.dumps(pending, ensure_ascii=False).encode()).decode(),
            _PENDING_TTL,
        )
        return response

    async def _exchange_code(
        self,
        token_endpoint: str,
        code: str,
        verifier: str,
        auth_method: str,
    ) -> dict:
        async with AsyncOAuth2Client(
            self.settings.client_id,
            self.settings.client_secret,
            redirect_uri=self.callback_url,
            token_endpoint_auth_method=auth_method,
            transport=self.transport,
            timeout=10,
            follow_redirects=False,
        ) as client:
            return await client.fetch_token(
                token_endpoint,
                grant_type="authorization_code",
                code=code,
                code_verifier=verifier,
                **self._resource,
            )

    def _token_auth_method(self, metadata: dict) -> str:
        supported = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
        if isinstance(supported, list):
            configured = self.settings.token_auth_method
            for method in ("client_secret_basic", "client_secret_post"):
                if method in supported and configured in (None, method):
                    return method
        raise IssuerUnavailable("Unsupported token endpoint authentication")

    async def _identity(self, tokens: dict, nonce: str) -> tuple[str, int]:
        encoded = tokens.get("id_token")
        if not isinstance(encoded, str) or len(encoded) > 65536:
            raise ValueError("Missing identity token")
        header = jwt.get_unverified_header(encoded)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
            raise ValueError("Invalid identity token header")
        key = await self.provider.signing_key(kid)
        claims = jwt.decode(
            encoded,
            key.key,
            algorithms=["RS256"],
            issuer=self.settings.issuer,
            audience=self.settings.client_id,
            leeway=30,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]},
        )
        # In addition to issuer, audience, signature and time, validate the
        # OIDC bindings for an authorization-code response (nonce, azp, at_hash).
        access_token = tokens.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("Incomplete token response")
        CodeIDToken(
            claims,
            header,
            params={
                "client_id": self.settings.client_id,
                "nonce": nonce,
                "access_token": access_token,
            },
        ).validate(leeway=30)
        # RFC 6749 §5.1 permits omission only when the granted scope is
        # identical to what this client requested for the protected resource.
        if "scope" in tokens:
            granted = tokens["scope"]
            if not isinstance(granted, str) or not set(self.settings.scopes).issubset(
                granted.split(" ")
            ):
                raise ValueError("Required access scopes were not granted")
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.isascii() or not 0 < len(subject) <= 255:
            raise ValueError("Invalid identity")
        until = min(int(time.time()) + _SESSION_TTL, int(claims["exp"]))
        if until <= time.time():
            raise ValueError("Expired identity")
        return subject, until

    async def callback(self, request: Request) -> Response:
        pending = self._read(request.cookies.get(PENDING_COOKIE), self._pending, _PENDING_TTL)
        query = request.query_params
        states = query.getlist("state")
        if not pending or len(states) != 1 or not _same(states[0], pending["state"]):
            # A stray callback should not cancel a valid pending exchange.
            return _page("This sign-in request is invalid or has expired.", status=400)
        response: Response
        try:
            if query.getlist("iss") not in ([], [self.settings.issuer]) or "error" in query:
                raise ValueError("Sign-in failed")
            codes = query.getlist("code")
            if len(codes) != 1 or not 0 < len(codes[0]) <= 8192:
                raise ValueError("Invalid code")
            metadata = await self.provider.metadata()
            endpoint = _https_endpoint(metadata.get("token_endpoint"))
            auth_method = self._token_auth_method(metadata)
            tokens = await self._exchange_code(endpoint, codes[0], pending["verifier"], auth_method)
            subject, until = await self._identity(tokens, pending["nonce"])
            response = RedirectResponse(pending["next"], status_code=303, headers=_AUTH_HEADERS)
            session = {"sub": subject, "until": until, "csrf": secrets.token_urlsafe(32)}
            _set_cookie(
                response,
                SESSION_COOKIE,
                self._session.encrypt(json.dumps(session).encode()).decode(),
                max(1, until - int(time.time())),
            )
        except (IssuerUnavailable, httpx.HTTPError):
            response = _page("The identity provider is unavailable.", status=503)
        except (
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
            AuthlibBaseError,
            JoseError,
            jwt.PyJWTError,
            InvalidBearerToken,
        ):
            response = _page("Sign-in could not be verified.", status=401)
        _forget_cookie(response, PENDING_COOKIE)
        return response

    async def logout(self, request: Request) -> Response:
        csrf = self.logout_csrf(request)
        if request.method == "GET" and csrf:
            form = (
                '<form method="post" action="/auth/logout"><input type="hidden" '
                f'name="csrf_token" value="{html.escape(csrf)}"><button>Sign out</button></form>'
            )
            response = _page("Sign out of Stash?", extra=form)
            # A no-referrer document can give a form POST an opaque Origin.
            # Keep the same-origin Origin check usable for a real browser.
            response.headers["Referrer-Policy"] = "same-origin"
            return response
        if request.method == "POST":
            if not csrf or request.headers.get("origin") != self.settings.public_base_url:
                return _page("This sign-out request is invalid.", status=403)
            if (
                request.headers.get("content-type", "").partition(";")[0]
                != "application/x-www-form-urlencoded"
            ):
                return _page("This sign-out request is invalid.", status=403)
            body = bytearray()
            async for part in request.stream():
                if len(body) + len(part) > 2048:
                    return _page("This sign-out request is invalid.", status=403)
                body.extend(part)
            try:
                supplied = parse_qs(body.decode(), max_num_fields=1).get("csrf_token", [])
            except (ValueError, UnicodeError):
                supplied = []
            if len(supplied) != 1 or not _same(supplied[0], csrf):
                return _page("This sign-out request is invalid.", status=403)
        response = _page(
            "You are signed out of Stash.", extra='<p><a href="/auth/login">Sign in</a></p>'
        )
        if request.method == "POST":
            _forget_cookie(response, SESSION_COOKIE)
            _forget_cookie(response, PENDING_COOKIE)
        return response
