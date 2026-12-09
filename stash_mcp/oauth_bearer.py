"""OAuth bearer verification and RFC 9728 discovery for the HTTP resource server."""

import asyncio
import json
import re
from dataclasses import dataclass
from time import monotonic
from typing import TypeGuard
from urllib.parse import urlsplit, urlunsplit

import httpx
import jwt
from fastapi import FastAPI

_ALGORITHM = "RS256"
_CACHE_SECONDS = 300
_FAILURE_BACKOFF = 10
_UNKNOWN_KEY_BACKOFF = 30
_MAX_DOCUMENT_BYTES = 1024 * 1024
_MAX_TOKEN_BYTES = 32 * 1024
_SCOPE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")


class OAuthVerificationError(Exception):
    """A safe-to-handle OAuth verification failure."""


class InvalidBearerToken(OAuthVerificationError):  # noqa: N818
    """The credential is missing valid access-token claims or a verified signature."""


class InsufficientScope(OAuthVerificationError):  # noqa: N818
    """An authenticated access token lacks one or more required permissions."""


class IssuerUnavailable(OAuthVerificationError):  # noqa: N818
    """The pinned issuer cannot currently supply usable verification metadata."""


@dataclass(frozen=True)
class BearerPrincipal:
    issuer: str
    subject: str
    scopes: frozenset[str]
    expires_at: int
    client_id: str | None

    @property
    def identity(self) -> tuple[str, str]:
        return self.issuer, self.subject


def is_https_endpoint(value: object) -> TypeGuard[str]:
    """Accept HTTPS endpoint URLs without embedded credentials or fragments."""
    if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return False
    try:
        url = urlsplit(value)
        if url.port == 0:
            return False
        return bool(
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and url.fragment == ""
            and "\\" not in value
        )
    except ValueError:
        return False


class OIDCProvider:
    """Cache one HTTPS issuer's discovery document and rotating RSA verification keys."""

    def __init__(self, issuer: str, *, client: httpx.AsyncClient | None = None):
        if not is_https_endpoint(issuer) or urlsplit(issuer).query:
            raise ValueError("An HTTPS issuer without query, fragment or credentials is required.")
        self.issuer = issuer
        self._client = client if client is not None else httpx.AsyncClient()
        self._owns_client = client is None
        self._metadata: dict = {}
        self._metadata_until = self._metadata_retry_after = 0.0
        self._metadata_lock = asyncio.Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._keys_until = self._keys_retry_after = self._unknown_key_refresh = 0.0
        self._keys_lock = asyncio.Lock()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _document(self, url: str) -> dict:
        # Bound both total elapsed time and the decompressed response. Only
        # administrator-pinned discovery or issuer-declared URLs are fetched.
        try:
            async with asyncio.timeout(8):
                async with self._client.stream(
                    "GET",
                    url,
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                    timeout=5.0,
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(body) + len(chunk) > _MAX_DOCUMENT_BYTES:
                            raise IssuerUnavailable("Issuer document is too large.")
                        body.extend(chunk)
            document = json.loads(body)
            if not isinstance(document, dict):
                raise IssuerUnavailable("Issuer returned an invalid document.")
            return document
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError):
            raise IssuerUnavailable("Issuer metadata is unavailable.") from None

    async def metadata(self) -> dict:
        async with self._metadata_lock:
            now = monotonic()
            if now < self._metadata_until:
                return self._metadata
            if now < self._metadata_retry_after:
                raise IssuerUnavailable("Issuer metadata is unavailable.")
            try:
                document = await self._document(
                    self.issuer.rstrip("/") + "/.well-known/openid-configuration"
                )
                if document.get("issuer") != self.issuer or not is_https_endpoint(
                    document.get("jwks_uri")
                ):
                    raise IssuerUnavailable("Issuer discovery could not be validated.")
            except IssuerUnavailable:
                self._metadata_retry_after = monotonic() + _FAILURE_BACKOFF
                raise
            self._metadata = document
            self._metadata_until = monotonic() + _CACHE_SECONDS
            return document

    @staticmethod
    def _parse_keys(document: dict) -> dict[str, jwt.PyJWK]:
        entries = document.get("keys")
        if not isinstance(entries, list) or not 0 < len(entries) <= 128:
            raise IssuerUnavailable("Invalid issuer key set.")
        keys = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise IssuerUnavailable("Invalid issuer key set.")
            if entry.get("kty") != "RSA" or entry.get("alg", _ALGORITHM) != _ALGORITHM:
                continue
            if entry.get("use", "sig") != "sig":
                continue
            operations = entry.get("key_ops", ["verify"])
            if not isinstance(operations, list) or "verify" not in operations:
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            if kid in keys or "d" in entry:
                raise IssuerUnavailable("Ambiguous or invalid issuer signing key.")
            try:
                key = jwt.PyJWK.from_dict(entry, algorithm=_ALGORITHM)
                if not 2048 <= key.key.key_size <= 8192:
                    raise ValueError("Unsupported key size")
            except (jwt.PyJWTError, ValueError, TypeError, KeyError, OverflowError):
                raise IssuerUnavailable("Invalid issuer signing key.") from None
            keys[kid] = key
        if not keys:
            raise IssuerUnavailable("No usable issuer signing keys.")
        return keys

    async def signing_key(self, kid: str) -> jwt.PyJWK:
        if not isinstance(kid, str) or not 0 < len(kid) <= 256:
            raise InvalidBearerToken("Invalid signing key identifier.")
        async with self._keys_lock:
            now = monotonic()
            fresh = now < self._keys_until
            if fresh and kid in self._keys:
                return self._keys[kid]
            if now < self._keys_retry_after:
                raise IssuerUnavailable("Issuer signing keys are unavailable.")
            if fresh and now < self._unknown_key_refresh:
                raise InvalidBearerToken("Unknown signing key.")
            try:
                discovery = await self.metadata()
                keys = self._parse_keys(await self._document(discovery["jwks_uri"]))
            except IssuerUnavailable:
                self._keys_retry_after = monotonic() + _FAILURE_BACKOFF
                raise
            self._keys = keys
            self._keys_until = monotonic() + _CACHE_SECONDS
            # One early rotation refresh is possible after a normal initial
            # load. Unknown IDs cannot trigger a network request per token.
            if fresh or kid not in keys:
                self._unknown_key_refresh = monotonic() + _UNKNOWN_KEY_BACKOFF
            if kid not in keys:
                raise InvalidBearerToken("Unknown signing key.")
            return keys[kid]


def _scopes(raw: object) -> frozenset[str]:
    if isinstance(raw, str):
        items = [scope for scope in raw.split(" ") if scope]
    elif isinstance(raw, list):
        items = raw
    else:
        raise InvalidBearerToken("Invalid OAuth scope claim.")
    if any(not isinstance(s, str) or not _SCOPE.fullmatch(s) for s in items):
        raise InvalidBearerToken("Invalid OAuth scope claim.")
    return frozenset(items)


class BearerVerifier:
    """Verify access tokens for this resource using only the pinned issuer's JWKS."""

    def __init__(
        self,
        issuer: str,
        audience: str,
        required_scopes: tuple[str, ...] = (),
        *,
        ui_client_id: str | None = None,
        client: httpx.AsyncClient | None = None,
        provider: OIDCProvider | None = None,
    ):
        if not audience or audience == ui_client_id:
            raise ValueError("The API audience must be distinct from the browser client ID.")
        if provider is not None and (provider.issuer != issuer or client is not None):
            raise ValueError("Use a provider for the configured issuer or supply an HTTP client.")
        self.issuer, self.audience, self.ui_client_id = issuer, audience, ui_client_id
        self.required_scopes = frozenset(required_scopes)
        self.provider = provider if provider is not None else OIDCProvider(issuer, client=client)
        self._owns_provider = provider is None

    async def aclose(self) -> None:
        if self._owns_provider:
            await self.provider.aclose()

    async def verify(self, token: str) -> BearerPrincipal:
        if (
            not isinstance(token, str)
            or not 0 < len(token) <= _MAX_TOKEN_BYTES
            or not token.isascii()
        ):
            raise InvalidBearerToken("Invalid access token.")
        try:
            header = jwt.get_unverified_header(token)
            typ = header.get("typ", "JWT")
            if not isinstance(typ, str) or header.get("alg") != _ALGORITHM:
                raise InvalidBearerToken("Unsupported access token.")
            typ = typ.lower()
            if typ not in {"at+jwt", "application/at+jwt", "jwt", "application/jwt"}:
                raise InvalidBearerToken("Unsupported access token type.")
            if "crit" in header or header.get("b64", True) is not True:
                raise InvalidBearerToken("Unsupported access token header.")
            key = await self.provider.signing_key(header.get("kid"))
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[_ALGORITHM],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["iss", "aud", "exp", "sub"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError, OverflowError):
            raise InvalidBearerToken("Invalid access token.") from None

        audiences = claims["aud"]
        if isinstance(audiences, str):
            audiences = [audiences]
        if self.ui_client_id and self.ui_client_id in audiences:
            raise InvalidBearerToken("Browser tokens cannot authorize the API.")
        if "cnf" in claims:
            raise InvalidBearerToken("A sender-constrained token requires proof of possession.")
        if "token_use" in claims and claims["token_use"] != "access":
            raise InvalidBearerToken("An OAuth access token is required.")
        if any(marker in claims for marker in ("nonce", "at_hash", "c_hash", "s_hash")):
            raise InvalidBearerToken("Browser tokens cannot authorize the API.")
        if (
            typ in {"jwt", "application/jwt"}
            and claims.get("token_use") != "access"
            and "scope" not in claims
            and "scp" not in claims
        ):
            raise InvalidBearerToken("An OAuth access token is required.")

        scopes = _scopes(claims.get("scope", claims.get("scp", "")))
        if "scope" in claims and "scp" in claims and scopes != _scopes(claims["scp"]):
            raise InvalidBearerToken("Conflicting OAuth scope claims.")
        subject = claims["sub"]
        expiry = claims["exp"]
        client_id = claims.get("client_id", claims.get("azp"))
        if not isinstance(subject, str) or not subject.strip():
            raise InvalidBearerToken("Invalid token subject.")
        if type(expiry) not in (int, float) or not (0 < expiry < 2**63):
            raise InvalidBearerToken("Invalid token expiry.")
        if client_id is not None and (not isinstance(client_id, str) or not client_id.strip()):
            raise InvalidBearerToken("Invalid token client identifier.")
        if not self.required_scopes.issubset(scopes):
            raise InsufficientScope("The access token lacks the required OAuth scopes.")
        return BearerPrincipal(self.issuer, subject, scopes, int(expiry), client_id)


def resource_metadata_url(resource_url: str) -> str:
    url = urlsplit(resource_url)
    path = "/.well-known/oauth-protected-resource" + url.path.rstrip("/")
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


def bearer_challenge(metadata_url: str, *, error: str | None = None, scopes=()) -> str:
    """Build an RFC 6750 challenge with the RFC 9728 discovery pointer."""
    if not is_https_endpoint(metadata_url) or '"' in metadata_url or not metadata_url.isascii():
        raise ValueError("Invalid protected-resource metadata URL.")
    parts = [f'resource_metadata="{metadata_url}"']
    if error is not None:
        if error not in {"invalid_request", "invalid_token", "insufficient_scope"}:
            raise ValueError("Unknown OAuth bearer error.")
        parts.append(f'error="{error}"')
    if scopes:
        if any(not _SCOPE.fullmatch(s) for s in scopes):
            raise ValueError("Invalid OAuth challenge scope.")
        parts.append('scope="' + " ".join(scopes) + '"')
    return "Bearer " + ", ".join(parts)


def protected_resource_metadata(resource_url: str, issuer: str, scopes=()) -> dict:
    return {
        "resource": resource_url,
        "authorization_servers": [issuer],
        "bearer_methods_supported": ["header"],
        "scopes_supported": list(scopes),
    }


def install_resource_metadata(app: FastAPI, resource_url: str, issuer: str, scopes=()) -> None:
    """Publish path-specific and origin-level lookup routes for the same resource."""
    document = protected_resource_metadata(resource_url, issuer, scopes)

    async def metadata() -> dict:
        return document

    paths = {
        urlsplit(resource_metadata_url(resource_url)).path,
        "/.well-known/oauth-protected-resource",
    }
    for path in sorted(paths):
        app.add_api_route(path, metadata, methods=["GET"], include_in_schema=False)
