"""OIDC browser flows with an in-memory signing key and a local provider transport."""

import base64
import hashlib
import json
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from stash_mcp.oauth_settings import OAuthSettings
from stash_mcp.oauth_ui import PENDING_COOKIE, SESSION_COOKIE, BrowserOIDC

ORIGIN = "https://stash.example"
ISSUER = "https://identity.example/tenant"
CLIENT = "stash-browser"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Provider:
    def __init__(self, key):
        self.key = key
        self.claim_changes = {}
        self.granted_scope = "openid stash.read"
        self.authorization = {}
        self.token_calls = 0
        self.endpoints = {
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/token",
        }

    async def metadata(self):
        return self.endpoints

    async def signing_key(self, kid):
        assert kid == "fixture"
        return jwt.PyJWK.from_json(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))

    async def exchange(self, request):
        assert str(request.url) == ISSUER + "/token"
        params = parse_qs(request.content.decode())
        self.received_form = params
        self.received_auth = request.headers.get("authorization")
        assert params.get("resource") == self.authorization.get("resource")
        assert params["redirect_uri"] == [ORIGIN + "/auth/callback"]
        assert params["grant_type"] == ["authorization_code"]
        verifier = params["code_verifier"][0]
        calculated = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        assert self.authorization["code_challenge"] == [calculated.rstrip(b"=").decode()]
        self.token_calls += 1
        access = "opaque-provider-access-value"
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT,
            "iat": now,
            "exp": now + 1800,
            "sub": "person-7",
            "nonce": self.authorization["nonce"][0],
            **self.claim_changes,
        }
        self.id_token = jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "fixture"})
        return httpx.Response(
            200,
            json={
                "id_token": self.id_token,
                "access_token": access,
                "token_type": "Bearer",
                "refresh_token": "provider-refresh-value",
                **({"scope": self.granted_scope} if self.granted_scope is not None else {}),
            },
        )


@pytest.fixture
def system(key):
    settings = OAuthSettings(
        issuer=ISSUER,
        public_base_url=ORIGIN,
        audience=ORIGIN + "/mcp",
        client_id=CLIENT,
        client_secret="test-client-secret",
        session_secret="a test-only signing secret for this case",
        scopes=("stash.read",),
    )
    provider = Provider(key)

    def replica(**config):
        browser = BrowserOIDC(
            replace(settings, **config), provider, transport=httpx.MockTransport(provider.exchange)
        )
        app = FastAPI()
        app.include_router(browser.router)

        @app.get("/who")
        async def who(request: Request):
            return {"sub": browser.principal(request)}

        return TestClient(app, base_url=ORIGIN, follow_redirects=False), browser

    return provider, replica


def begin(client, provider, next_url="/ui/browse/page.md", *, scoped=True):
    response = client.get("/auth/login", params={"next": next_url})
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    assert url.hostname == "identity.example"
    provider.authorization = parse_qs(url.query)
    assert provider.authorization["scope"] == (["openid stash.read"] if scoped else ["openid"])
    assert provider.authorization.get("resource") == ([ORIGIN + "/mcp"] if scoped else None)
    assert provider.authorization["code_challenge_method"] == ["S256"]
    assert provider.authorization["redirect_uri"] == [ORIGIN + "/auth/callback"]
    assert "code_verifier" not in provider.authorization
    assert "client_secret" not in provider.authorization
    return provider.authorization["state"][0]


def finish(client, state, **kwargs):
    return client.get("/auth/callback", params={"code": "fixture-code", "state": state, **kwargs})


def test_browser_bound_state_pkce_and_cross_replica_session(system):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider)
    another, _ = replica()
    assert finish(another, state).status_code == 400
    assert provider.token_calls == 0

    # Another worker can perform the callback with the same browser's pending cookie.
    another.cookies.set(
        PENDING_COOKIE, client.cookies[PENDING_COOKIE], domain="stash.example", path="/"
    )
    response = finish(another, state, iss=ISSUER)
    assert response.status_code == 303 and response.headers["location"] == "/ui/browse/page.md"
    assert PENDING_COOKIE not in another.cookies
    assert another.get("/who").json() == {"sub": "person-7"}
    assert provider.token_calls == 1
    assert finish(another, state).status_code == 400
    assert provider.token_calls == 1
    cookies = response.headers.get_list("set-cookie")
    session = next(s for s in cookies if s.startswith(SESSION_COOKIE))
    assert all(flag in session for flag in ["HttpOnly", "Secure", "SameSite=lax", "Path=/"])
    assert "Domain=" not in session
    principal_on_other_worker = client
    principal_on_other_worker.cookies.set(SESSION_COOKIE, another.cookies[SESSION_COOKIE])
    assert principal_on_other_worker.get("/who").json() == {"sub": "person-7"}


@pytest.mark.parametrize(
    "claim_changes",
    [
        {"iss": "https://other.example"},
        {"aud": "another-client"},
        {"aud": [CLIENT, "another-client"]},
        {"azp": "another-client"},
        {"nonce": "unrelated-login"},
        {"at_hash": "incorrect-binding"},
        {"exp": 1},
        {"sub": ""},
        {"sub": "🪪"},
    ],
)
def test_rejects_invalid_identity(system, claim_changes):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider)
    provider.claim_changes = claim_changes
    response = finish(client, state)
    assert response.status_code == 401 and PENDING_COOKIE not in client.cookies
    assert SESSION_COOKIE not in client.cookies


def test_narrowed_scope_does_not_start_session(system):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider)
    provider.granted_scope = "openid"
    assert finish(client, state).status_code == 401
    assert SESSION_COOKIE not in client.cookies


@pytest.mark.parametrize("scoped", [False, True])
def test_resource_indicator_on_both_legs_when_requesting_api_scopes(system, scoped):
    provider, replica = system
    # A conforming provider may omit scope only when it granted all requested scopes.
    provider.granted_scope = None
    client, _ = replica(scopes=("stash.read",) if scoped else ())
    state = begin(client, provider, scoped=scoped)
    assert finish(client, state).status_code == 303
    assert provider.received_form.get("resource") == ([ORIGIN + "/mcp"] if scoped else None)


def test_method_override_matches_registered_confidential_client(system):
    provider, replica = system
    provider.endpoints["token_endpoint_auth_methods_supported"] = [
        "client_secret_basic",
        "client_secret_post",
    ]
    client, _ = replica(token_auth_method="client_secret_post")
    state = begin(client, provider)
    assert finish(client, state).status_code == 303
    assert provider.received_auth is None
    assert provider.received_form["client_secret"] == ["test-client-secret"]


def test_incompatible_token_auth_override_stops_before_exchange(system):
    provider, replica = system
    client, _ = replica(token_auth_method="client_secret_post")
    state = begin(client, provider)
    assert finish(client, state).status_code == 503
    assert provider.token_calls == 0


def test_issuer_or_duplicate_state_fails_before_token_exchange(system):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider)
    repeated = client.get(
        "/auth/callback", params=[("state", state), ("state", state), ("code", "c")]
    )
    assert repeated.status_code == 400
    assert finish(client, state, iss="https://other.example").status_code == 401
    assert provider.token_calls == 0


@pytest.mark.parametrize(
    "next_url", ["https://another.example/", "//another.example", "/auth/logout", "/ui/../api/tree"]
)
def test_redirect_stays_within_ui(system, next_url):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider, next_url)
    assert finish(client, state).headers["location"] == "/ui/browse/"


def test_provider_tokens_are_discarded_and_logout_requires_browser_confirmation(system):
    provider, replica = system
    client, browser = replica()
    state = begin(client, provider)
    response = finish(client, state)
    decoded = json.loads(browser._session.decrypt(client.cookies[SESSION_COOKIE].encode()))
    assert set(decoded) == {"sub", "until", "csrf"}
    assert provider.id_token not in response.text
    confirmation = client.get("/auth/logout")
    assert confirmation.headers["Referrer-Policy"] == "same-origin"
    csrf = BeautifulSoup(confirmation.text, "html.parser").find("input", {"name": "csrf_token"})[
        "value"
    ]
    assert csrf == decoded["csrf"]
    for origin, token in [("https://other.example", csrf), (ORIGIN, "unrelated")]:
        assert (
            client.post(
                "/auth/logout", data={"csrf_token": token}, headers={"Origin": origin}
            ).status_code
            == 403
        )
        assert client.get("/who").json() == {"sub": "person-7"}
    result = client.post("/auth/logout", data={"csrf_token": csrf}, headers={"Origin": ORIGIN})
    assert result.status_code == 200 and SESSION_COOKIE not in client.cookies
    assert client.get("/who").json() == {"sub": None}


def test_expired_and_modified_cookies_rejected(system):
    _, replica = system
    client, browser = replica()
    data = json.dumps({"sub": "old", "until": int(time.time()) + 20, "csrf": "x"}).encode()
    old = browser._session.encrypt_at_time(data, int(time.time()) - 4000).decode()
    modified = bytearray(base64.urlsafe_b64decode(browser._session.encrypt(data)))
    modified[-1] ^= 1
    for invalid in [
        old,
        base64.urlsafe_b64encode(modified).decode(),
        browser._pending.encrypt(data).decode(),
    ]:
        client.cookies.set(SESSION_COOKIE, invalid)
        assert client.get("/who").json() == {"sub": None}


def test_insecure_discovered_endpoint_is_never_contacted(system):
    provider, replica = system
    client, _ = replica()
    state = begin(client, provider)
    provider.endpoints["token_endpoint"] = "http://identity.example/token"
    assert finish(client, state).status_code == 503 and provider.token_calls == 0
