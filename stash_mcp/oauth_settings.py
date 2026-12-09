"""Configuration for the optional HTTP OAuth/OIDC integration."""

import os
import re
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import urlsplit

import idna


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value or not value.strip():
        raise ValueError(f"{name} is required when OAuth is enabled")
    return value


def _https_url(name: str, *, origin_only: bool = False) -> str:
    value = _required(name)
    try:
        url = urlsplit(value)
        port = url.port
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or any(char in value for char in '?#\\<>"')
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            or "%" in url.netloc
            or url.netloc.endswith(":")
            or port == 0
            or (origin_only and url.path not in ("", "/"))
        ):
            raise ValueError
        if url.netloc.startswith("["):
            # urlsplit accepts trailing text after an IPv6 literal's closing bracket.
            if not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", url.netloc):
                raise ValueError
            authority = f"[{IPv6Address(url.hostname)}]"
        else:
            authority = idna.encode(url.hostname, uts46=True, std3_rules=True).decode("ascii")
            last_label = authority.removesuffix(".").rsplit(".", 1)[-1]
            # Browsers interpret these as IPv4. Accept only an unambiguous dotted quad.
            if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", last_label):
                authority = str(IPv4Address(authority.removesuffix(".")))
    except (ValueError, UnicodeError):
        kind = "origin without a path" if origin_only else "issuer URL"
        raise ValueError(
            f"{name} must be a valid HTTPS {kind} without credentials, query or fragment"
        ) from None
    if not origin_only:
        # OIDC issuer comparisons are exact, including a trailing slash.
        return value
    if port is not None and port != 443:
        authority += f":{port}"
    return f"https://{authority}"


@dataclass(frozen=True)
class OAuthSettings:
    issuer: str
    public_base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    session_secret: str = field(repr=False)
    audience: str
    scopes: tuple[str, ...] = ()
    token_auth_method: str | None = None

    @classmethod
    def from_env(cls) -> "OAuthSettings | None":
        """Load and validate authentication before serving HTTP requests."""
        enabled = os.environ.get("STASH_OAUTH_ENABLED", "false").lower()
        if enabled == "false":
            return None
        if enabled != "true":
            raise ValueError("STASH_OAUTH_ENABLED must be true or false")

        issuer = _https_url("STASH_OAUTH_ISSUER")
        public_base_url = _https_url("STASH_OAUTH_PUBLIC_BASE_URL", origin_only=True)
        client_id = _required("STASH_OAUTH_CLIENT_ID")
        client_secret = _required("STASH_OAUTH_CLIENT_SECRET")
        session_secret = _required("STASH_OAUTH_SESSION_SECRET")
        if len(session_secret.encode("utf-8")) < 32:
            raise ValueError("STASH_OAUTH_SESSION_SECRET must contain at least 32 bytes")
        audience = os.environ.get("STASH_OAUTH_AUDIENCE") or f"{public_base_url}/mcp"
        if audience == client_id or any(c.isspace() or not c.isprintable() for c in audience):
            raise ValueError(
                "STASH_OAUTH_AUDIENCE must be a single identity distinct from the UI client ID"
            )
        scope_tokens = os.environ.get("STASH_OAUTH_SCOPES", "").split(" ")
        scopes = tuple(dict.fromkeys(token for token in scope_tokens if token))
        if any(not re.fullmatch(r"[\x21\x23-\x5B\x5D-\x7E]+", scope) for scope in scopes):
            raise ValueError("STASH_OAUTH_SCOPES must contain space-separated OAuth scope tokens")
        token_auth_method = os.environ.get("STASH_OAUTH_TOKEN_AUTH_METHOD")
        if token_auth_method not in (None, "client_secret_basic", "client_secret_post"):
            raise ValueError(
                "STASH_OAUTH_TOKEN_AUTH_METHOD must be client_secret_basic or client_secret_post"
            )
        return cls(
            issuer,
            public_base_url,
            client_id,
            client_secret,
            session_secret,
            audience,
            scopes,
            token_auth_method,
        )
