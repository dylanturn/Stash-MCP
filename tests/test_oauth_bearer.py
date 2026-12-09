"""Exercise the resource server with locally signed credentials and a mock HTTPS issuer."""

import asyncio
import json
import time
from collections import Counter

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from stash_mcp import oauth_bearer
from stash_mcp.oauth_bearer import (
    BearerVerifier,
    InsufficientScope,
    InvalidBearerToken,
    IssuerUnavailable,
    OIDCProvider,
    bearer_challenge,
    install_resource_metadata,
    resource_metadata_url,
)

ISSUER = "https://id.example/tenant"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
KEYS = "https://keys.example/current"
RESOURCE = "https://stash.example/mcp"
BROWSER = "stash-browser"


@pytest.fixture(scope="module")
def signing_keys():
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


def jwk(key, kid="initial"):
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid}


def token(key, *, typ="JWT", kid="initial", algorithm="RS256", exclude=(), **overrides):
    claims = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": "reader",
        "exp": int(time.time()) + 300,
        **overrides,
    }
    for name in exclude:
        claims.pop(name)
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid, "typ": typ})


@pytest.fixture
async def issuer(signing_keys):
    documents = {
        DISCOVERY: {"issuer": ISSUER, "jwks_uri": KEYS},
        KEYS: {"keys": [jwk(signing_keys[0])]},
    }
    requests = Counter()

    async def serve(request):
        url = str(request.url)
        requests[url] += 1
        value = documents[url]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        provider = OIDCProvider(ISSUER, client=client)
        yield provider, documents, requests


def verifier(issuer, scopes=()):
    return BearerVerifier(ISSUER, RESOURCE, scopes, provider=issuer[0], ui_client_id=BROWSER)


@pytest.mark.parametrize(
    ("typ", "claims", "scopes"),
    [
        ("at+jwt", {}, frozenset()),
        ("application/at+jwt", {}, frozenset()),
        ("JWT", {"token_use": "access"}, frozenset()),
        ("JWT", {"scope": "read write"}, frozenset({"read", "write"})),
        ("JWT", {"scp": ["read", "write"]}, frozenset({"read", "write"})),
    ],
)
async def test_access_token_principal(issuer, signing_keys, typ, claims, scopes):
    expiry = int(time.time()) + 60
    signed = token(signing_keys[0], typ=typ, exp=expiry, azp="desktop", **claims)
    auth = verifier(issuer, tuple(scopes))
    first, second = await asyncio.gather(auth.verify(signed), auth.verify(signed))
    assert first == second
    assert first.identity == (ISSUER, "reader")
    assert first.scopes == scopes
    assert first.client_id == "desktop"
    assert first.expires_at == expiry
    assert issuer[2] == {DISCOVERY: 1, KEYS: 1}


@pytest.mark.parametrize(
    "options",
    [
        {"typ": "JWT"},
        {"typ": "id+jwt", "scope": "read"},
        {"token_use": "id"},
        {"nonce": "browser-response", "scope": "read"},
        {"at_hash": "browser-response"},
        {"cnf": {"jkt": "sender"}},
        {"aud": RESOURCE + "-other"},
        {"aud": BROWSER},
        {"aud": [RESOURCE, BROWSER]},
        {"iss": ISSUER + "-other"},
        {"sub": " "},
        {"exp": 0},
        {"exp": "3000000000"},
        {"exp": 2**100},
        {"nbf": 9000000000},
        {"scope": ["read", None]},
        {"scope": "read", "scp": ["write"]},
        {"client_id": []},
        {"exclude": ["sub"]},
        {"exclude": ["exp"]},
        {"exclude": ["iss"]},
        {"exclude": ["aud"]},
    ],
)
async def test_rejects_invalid_or_browser_claims(issuer, signing_keys, options):
    with pytest.raises(InvalidBearerToken):
        await verifier(issuer).verify(token(signing_keys[0], **{"typ": "at+jwt", **options}))


async def test_scope_failure_is_separate_from_signature_and_algorithm(issuer, signing_keys):
    auth = verifier(issuer, ("read", "write"))
    with pytest.raises(InsufficientScope):
        await auth.verify(token(signing_keys[0], scope="read"))
    with pytest.raises(InvalidBearerToken):
        await auth.verify(token(signing_keys[1], scope="read write"))
    with pytest.raises(InvalidBearerToken):
        await auth.verify(token(signing_keys[0], algorithm="RS384", scope="read write"))


async def test_key_rotation_and_bounded_unknown_key_refresh(issuer, signing_keys, monkeypatch):
    provider, docs, requests = issuer
    now = 10000
    monkeypatch.setattr(oauth_bearer, "monotonic", lambda: now)
    auth = verifier(issuer)
    await auth.verify(token(signing_keys[0], typ="at+jwt"))
    docs[KEYS]["keys"].append(jwk(signing_keys[1], "rotated"))
    rotated = token(signing_keys[1], typ="at+jwt", kid="rotated")
    assert (await auth.verify(rotated)).subject == "reader"
    assert requests == {DISCOVERY: 1, KEYS: 2}
    for kid in ["unknown", "another"]:
        with pytest.raises(InvalidBearerToken):
            await provider.signing_key(kid)
    assert requests[KEYS] == 2
    now += 31
    with pytest.raises(InvalidBearerToken):
        await provider.signing_key("unknown")
    assert requests[KEYS] == 3


@pytest.mark.parametrize(
    ("url", "replacement"),
    [
        (DISCOVERY, {"issuer": ISSUER + "-other", "jwks_uri": KEYS}),
        (DISCOVERY, {"issuer": ISSUER, "jwks_uri": "http://keys.example"}),
        (DISCOVERY, httpx.Response(302, headers={"Location": "https://moved.example"})),
        (KEYS, httpx.Response(503)),
        (KEYS, httpx.Response(200, content=b"." * (1024 * 1024 + 1))),
        (KEYS, {"keys": [{"kty": "RSA", "kid": "bad"}]}),
        (KEYS, {"keys": []}),
    ],
)
async def test_unavailable_issuer_is_backed_off_and_recovers(
    issuer, signing_keys, monkeypatch, url, replacement
):
    provider, docs, requests = issuer
    now = 10000
    monkeypatch.setattr(oauth_bearer, "monotonic", lambda: now)
    original = docs[url]
    docs[url] = replacement
    for _ in range(2):
        with pytest.raises(IssuerUnavailable):
            await provider.signing_key("initial")
    assert requests[url] == 1
    docs[url] = original
    now += 11
    assert (await verifier(issuer).verify(token(signing_keys[0], typ="at+jwt"))).subject == "reader"


async def test_expired_cache_never_authorizes_an_unavailable_issuer(
    issuer, signing_keys, monkeypatch
):
    _, docs, _ = issuer
    now = 10000
    monkeypatch.setattr(oauth_bearer, "monotonic", lambda: now)
    auth = verifier(issuer)
    signed = token(signing_keys[0], typ="at+jwt")
    await auth.verify(signed)
    now += 301
    docs[KEYS] = httpx.Response(503)
    with pytest.raises(IssuerUnavailable):
        await auth.verify(signed)


def test_resource_discovery_and_bearer_challenge():
    app = FastAPI()
    install_resource_metadata(app, RESOURCE, ISSUER, ("read", "write"))
    path = "/.well-known/oauth-protected-resource"
    with TestClient(app) as client:
        for route in [path, path + "/mcp"]:
            response = client.get(route)
            assert response.status_code == 200
            assert response.json() == {
                "resource": RESOURCE,
                "authorization_servers": [ISSUER],
                "scopes_supported": ["read", "write"],
                "bearer_methods_supported": ["header"],
            }
    url = resource_metadata_url(RESOURCE)
    assert url == "https://stash.example" + path + "/mcp"
    assert bearer_challenge(url) == f'Bearer resource_metadata="{url}"'
    assert bearer_challenge(url, error="insufficient_scope", scopes=("read", "write")) == (
        f'Bearer resource_metadata="{url}", error="insufficient_scope", scope="read write"'
    )
