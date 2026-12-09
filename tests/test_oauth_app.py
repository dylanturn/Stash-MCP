"""OAuth through the assembled HTTP and stdio apps, with an in-process OIDC issuer."""

import base64
import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull

from stash_mcp import events
from stash_mcp.config import Config
from stash_mcp.main import create_app

BASE = "https://stash.example.test"
ISSUER = "https://accounts.example.test"
CLIENT_ID = "stash-web"
NATIVE_CALLBACK = "http://127.0.0.1:18343/callback"
RESOURCE = BASE + "/mcp"
SCOPES = "stash:access"
NOTE = "Notes available to an authenticated reader."
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "Stash integration test", "version": "1"},
    },
}
READ_NOTE = {
    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
    "params": {"name": "read_content", "arguments": {"path": "notes.md"}},
}


@pytest.fixture
def content(monkeypatch, tmp_path):
    (tmp_path / "notes.md").write_text(NOTE)
    for key, value in {
        "CONTENT_DIR": tmp_path,
        "CONTENT_PATHS": None,
        "READ_ONLY": False,
        "SEARCH_ENABLED": False,
        "METRICS_ENABLED": False,
        "GIT_TRACKING": False,
        "GIT_CLONE_URL": None,
        "GIT_SYNC_ENABLED": False,
        "ALLOWED_ORIGINS": (),
    }.items():
        monkeypatch.setattr(Config, key, value)
    monkeypatch.setattr(events, "_listeners", [])
    monkeypatch.delenv("STASH_OAUTH_ENABLED", raising=False)
    return tmp_path


class TestIssuer:
    """Serve discovery, public keys and authorization code flows entirely in process."""

    __test__ = False

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.authorization = None

    def token(self, *, subject="reader", scope=SCOPES, audience=RESOURCE, client_id="desktop",
              nonce=None):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "sub": subject, "aud": audience, "exp": now + 300,
            "iat": now, "nbf": now, "jti": "test-id", "scope": scope,
            "client_id": client_id,
        }
        if nonce is not None:
            claims["nonce"] = nonce
        return jwt.encode(
            claims, self.key, algorithm="RS256",
            headers={"kid": "test-key", "typ": "JWT" if nonce is not None else "at+jwt"},
        )

    async def respond(self, request):
        assert request.url.host == urlsplit(ISSUER).hostname
        if request.url.path in {
            "/.well-known/openid-configuration", "/.well-known/oauth-authorization-server",
        }:
            body = {
                "issuer": ISSUER, "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/keys",
                "response_types_supported": ["code"], "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "none"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": ["openid", SCOPES],
            }
        elif request.url.path == "/authorize":
            params = parse_qs(request.url.query.decode())
            assert params["client_id"] == ["desktop"]
            assert params["redirect_uri"] == [NATIVE_CALLBACK]
            assert params["response_type"] == ["code"]
            assert params["code_challenge_method"] == ["S256"]
            assert params["resource"] == [RESOURCE]
            assert params["scope"] == [SCOPES]
            self.authorization = params
            query = urlencode({"code": "test-authorization-code", "state": params["state"][0]})
            return httpx.Response(302, headers={"Location": NATIVE_CALLBACK + "?" + query})
        elif request.url.path == "/keys":
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            body = {"keys": [{**key, "kid": "test-key", "use": "sig", "alg": "RS256"}]}
        else:
            assert (request.method, request.url.path) == ("POST", "/token")
            params = parse_qs((await request.aread()).decode())
            assert params["code"] == ["test-authorization-code"]
            assert params["grant_type"] == ["authorization_code"]
            assert params["redirect_uri"] == self.authorization["redirect_uri"]
            verifier = params["code_verifier"][0].encode()
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).rstrip(b"=")
            assert self.authorization["code_challenge"] == [challenge.decode()]
            client_id = self.authorization["client_id"][0]
            body = {
                "access_token": self.token(client_id=client_id),
                "token_type": "Bearer", "expires_in": 300,
                "scope": self.authorization["scope"][0],
            }
            if client_id == "desktop":
                assert params["client_id"] == ["desktop"]
                assert "authorization" not in request.headers
                assert params["resource"] == [RESOURCE]
            else:
                body["id_token"] = self.token(
                    audience=CLIENT_ID, client_id=client_id, nonce=self.authorization["nonce"][0],
                )
        return httpx.Response(200, json=body, request=request)

    def sign_in(self, client):
        login = client.get("/auth/login", params={"next": "/ui/browse/notes.md"})
        assert login.is_redirect
        location = urlsplit(login.headers["location"])
        assert location.hostname == urlsplit(ISSUER).hostname
        assert location.path == "/authorize"
        self.authorization = parse_qs(location.query)
        assert self.authorization["redirect_uri"] == [BASE + "/auth/callback"]
        callback = client.get("/auth/callback", params={
            "code": "test-authorization-code", "state": self.authorization["state"][0],
        })
        assert callback.is_redirect, callback.text
        assert urlsplit(callback.headers["location"]).path == "/ui/browse/notes.md"


@pytest.fixture
def oauth(content, monkeypatch):
    for key, value in {
        "ENABLED": "true", "ISSUER": ISSUER, "PUBLIC_BASE_URL": BASE,
        "CLIENT_ID": CLIENT_ID, "CLIENT_SECRET": "test-client-secret",
        "SESSION_SECRET": "0123456789abcdef" * 3, "SCOPES": SCOPES,
        "AUDIENCE": RESOURCE,
    }.items():
        monkeypatch.setenv("STASH_OAUTH_" + key, value)
    issuer = TestIssuer()

    async def serve_issuer(transport, request):
        return await issuer.respond(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", serve_issuer)
    return issuer


def http_client():
    return TestClient(create_app(), base_url=BASE, follow_redirects=False)


def rpc_result(response):
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        payload = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
        return json.loads(payload)["result"]
    return response.json()["result"]


def test_oauth_is_off_by_default(content):
    with http_client() as client:
        assert client.get("/api/content/notes.md").json()["content"] == NOTE
        assert client.get("/ui/browse/notes.md").status_code == 200
        assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
        assert client.get("/auth/login").status_code == 404
        assert rpc_result(client.post("/mcp", headers=MCP_HEADERS, json=INITIALIZE))["serverInfo"]


def test_protected_routes_public_metadata_and_preflight(oauth):
    with http_client() as client:
        routes = ["/", "/docs", "/openapi.json", "/metrics", "/api/tree", "/api/content/notes.md"]
        for path in routes:
            response = client.get(path)
            assert response.status_code == 401, path
            assert "Bearer" in response.headers["www-authenticate"]
            assert NOTE not in response.text

        for path in ["/mcp", "/mcp/"]:
            response = client.post(path, headers=MCP_HEADERS, json=INITIALIZE)
            assert response.status_code == 401
            challenge = response.headers["www-authenticate"]
            assert BASE + "/.well-known/oauth-protected-resource/mcp" in challenge

        for path in ["/ui", "/ui/browse/notes.md", "/ui/edit/notes.md"]:
            response = client.get(path)
            assert response.is_redirect, path
            assert urlsplit(response.headers["location"]).path == "/auth/login"
        raw = client.get("/ui/raw/notes.md")
        assert raw.status_code == 401
        assert NOTE not in raw.text
        metadata_path = "/.well-known/oauth-protected-resource"
        for path in [metadata_path + "/mcp", metadata_path]:
            metadata = client.get(path).json()
            assert metadata["resource"] == RESOURCE
            assert metadata["authorization_servers"] == [ISSUER]
            assert SCOPES in metadata["scopes_supported"]
        assert client.get("/api/health").status_code == 200
        for path in [
            "/ui/mermaid-preview", "/static/mermaid-preview.js", "/static/vendor/mermaid.min.js",
        ]:
            assert client.get(path).status_code == 200
        preflight = client.options("/api/content/notes.md", headers={
            "Origin": BASE, "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "authorization,content-type",
        })
        assert preflight.is_success
        assert preflight.headers["access-control-allow-origin"] == BASE
        assert "www-authenticate" not in preflight.headers
        untrusted = client.options("/api/content/notes.md", headers={
            "Origin": "https://other.example.test", "Access-Control-Request-Method": "PUT",
        })
        assert "access-control-allow-origin" not in untrusted.headers
        assert client.get("/api/tree", headers={"Host": "other.example.test"}).status_code == 400


def test_bearer_protects_rest_writes(oauth, content):
    with http_client() as client:
        route = "/api/content/notes.md"
        update = {"content": "An authorized update"}
        assert client.put(route, json=update).status_code == 401
        invalid = {"Authorization": "Bearer " + oauth.token(audience="other-resource")}
        assert client.put(route, headers=invalid, json=update).status_code == 401
        missing_scope = {"Authorization": "Bearer " + oauth.token(scope="unrelated")}
        assert client.put(route, headers=missing_scope, json=update).status_code == 403
        assert (content / "notes.md").read_text() == NOTE
        authorized = {"Authorization": "Bearer " + oauth.token()}
        assert client.get("/openapi.json", headers=authorized).status_code == 200
        assert client.get("/docs", headers=authorized).status_code == 404
        assert client.put(route, headers=authorized, json=update).status_code == 200
        assert (content / "notes.md").read_text() == update["content"]


def test_browser_session_checks_request_origin(oauth, content):
    with http_client() as client:
        data = {"path": "notes.md", "content": "Saved from the browser"}
        assert client.post("/ui/save", data=data, headers={"Origin": BASE}).status_code == 401
        oauth.sign_in(client)
        assert NOTE in client.get("/ui/browse/notes.md").text
        assert client.get("/api/content/notes.md").json()["content"] == NOTE
        assert client.post("/mcp/", headers=MCP_HEADERS, json=INITIALIZE).status_code == 401
        for headers in [{}, {"Origin": "https://other.example.test"}, {"Origin": "null"}]:
            response = client.post("/ui/save", data=data, headers=headers)
            assert response.status_code == 403
            assert (content / "notes.md").read_text() == NOTE
        assert client.post("/ui/save", data=data, headers={"Origin": BASE}).is_redirect
        assert (content / "notes.md").read_text() == data["content"]
        update = {"content": "REST update from the browser"}
        assert client.put("/api/content/notes.md", json=update).status_code == 403
        referrer = {"Referer": BASE + "/ui/edit/notes.md"}
        assert client.put("/api/content/notes.md", json=update, headers=referrer).is_success
        assert (content / "notes.md").read_text() == update["content"]


def test_bearer_can_call_a_real_stateless_mcp_tool(oauth, monkeypatch):
    monkeypatch.setattr(Config, "READ_ONLY", True)
    headers = {**MCP_HEADERS, "Authorization": "Bearer " + oauth.token()}
    with http_client() as client:
        result = rpc_result(client.post("/mcp", headers=headers, json=INITIALIZE))
        assert result["protocolVersion"] == "2025-03-26"
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert client.post("/mcp/", headers=headers, json=initialized).status_code == 202
        assert client.post("/mcp/", headers=MCP_HEADERS, json=READ_NOTE).status_code == 401
        result = rpc_result(client.post("/mcp/", headers=headers, json=READ_NOTE))
        assert not result["isError"]
        assert result["structuredContent"]["content"] == NOTE


@pytest.mark.asyncio
async def test_native_mcp_client_discovers_authorizes_and_calls_tool(oauth, monkeypatch):
    monkeypatch.setattr(Config, "READ_ONLY", True)
    app = create_app()
    registration = OAuthClientInformationFull(
        client_id="desktop", redirect_uris=[NATIVE_CALLBACK], token_endpoint_auth_method="none",
    )
    storage = AsyncMock(spec=TokenStorage)
    storage.get_client_info.return_value = registration
    storage.get_tokens.return_value = None
    trace = []

    async def record(response):
        trace.append((response.request.url.path, response.status_code))

    hooks = {"response": [record]}
    issuer_transport = httpx.MockTransport(oauth.respond)
    callback_params = {}

    async def authorize(url):
        async with httpx.AsyncClient(transport=issuer_transport, event_hooks=hooks) as browser:
            response = await browser.get(url)
        assert response.status_code == 302
        location = response.headers["location"]
        assert location.split("?", 1)[0] == NATIVE_CALLBACK
        callback_params.update(parse_qs(urlsplit(location).query))

    async def callback():
        return callback_params["code"][0], callback_params["state"][0]

    provider = OAuthClientProvider(RESOURCE, registration, storage, authorize, callback)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        auth=provider, transport=httpx.ASGITransport(app), mounts={ISSUER: issuer_transport},
        event_hooks=hooks, trust_env=False,
    ) as http_client:
        async with streamable_http_client(RESOURCE, http_client=http_client) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool("read_content", {"path": "notes.md"})
    assert not result.isError
    assert result.structuredContent["content"] == NOTE
    assert trace[:6] == [
        ("/mcp", 401), ("/.well-known/oauth-protected-resource/mcp", 200),
        ("/.well-known/oauth-authorization-server", 200), ("/authorize", 302),
        ("/token", 200), ("/mcp", 200),
    ]


def test_writable_mcp_session_stays_with_its_original_principal(oauth):
    headers = {**MCP_HEADERS, "Authorization": "Bearer " + oauth.token()}
    with http_client() as client:
        response = client.post("/mcp/", headers=headers, json=INITIALIZE)
        assert rpc_result(response)["serverInfo"]
        headers["mcp-session-id"] = response.headers["mcp-session-id"]
        assert client.post("/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }).status_code == 202
        another = {**headers, "Authorization": "Bearer " + oauth.token(subject="another-reader")}
        denied = client.post("/mcp/", headers=another, json=READ_NOTE)
        assert denied.status_code == 404
        assert NOTE not in denied.text
        result = rpc_result(client.post("/mcp/", headers=headers, json=READ_NOTE))
        assert result["structuredContent"]["content"] == NOTE


@pytest.mark.asyncio
async def test_stdio_works_without_http_provider_settings(content):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from stash_mcp.server import run; run()"],
        cwd=Path(__file__).resolve().parents[1],
        env={
            "STASH_CONTENT_ROOT": str(content), "STASH_READ_ONLY": "true",
            "STASH_METRICS_ENABLED": "false", "STASH_OAUTH_ENABLED": "true",
        },
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        result = await session.call_tool("read_content", {"path": "notes.md"})
        assert not result.isError
        assert result.structuredContent["content"] == NOTE


def test_http_auth_requires_canonical_origin_and_redacts_callback(oauth, caplog, monkeypatch):
    access_logger = logging.getLogger("uvicorn.access")
    # Uvicorn configures a dedicated non-propagating handler when a real server runs.
    monkeypatch.setattr(access_logger, "handlers", [caplog.handler])
    with TestClient(create_app(), base_url=BASE, follow_redirects=False) as client:
        assert client.get("http://stash.example.test/ui").status_code == 400
        alias = client.get("/auth/login", headers={"Host": "alternate.example.test"})
        assert alias.status_code == 400
        assert client.get("/api/health", headers={"Host": "probe.internal"}).status_code == 200
        assert client.get("/mcp", headers={"Host": "stash.example.test:443"}).status_code == 401
        with caplog.at_level(logging.INFO, logger="uvicorn.access"):
            access_logger.info(
                '%s - "%s %s HTTP/%s" %d', "client", "GET",
                "/auth/callback?code=example-code&state=example-state", "1.1", 303,
            )
    assert "/auth/callback HTTP/1.1" in caplog.text
    assert "example-code" not in caplog.text
    assert "example-state" not in caplog.text
