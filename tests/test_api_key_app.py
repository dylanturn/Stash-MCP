"""Exercise personal MCP keys at the assembled HTTP and stdio entry points."""

import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from stash_mcp.api_keys import APIKeySettings, APIKeyStore
from stash_mcp.config import Config
from stash_mcp.main import create_app
from stash_mcp.oauth_bearer import BearerVerifier
from tests import test_oauth_app
from tests.test_oauth_app import (
    BASE,
    INITIALIZE,
    ISSUER,
    MCP_HEADERS,
    NOTE,
    READ_NOTE,
    RESOURCE,
    http_client,
    rpc_result,
)

content = test_oauth_app.content
oauth = test_oauth_app.oauth


@pytest.fixture
def keys(content, tmp_path_factory, monkeypatch):
    private = tmp_path_factory.mktemp("private-keys")
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", "true")
    monkeypatch.setenv("STASH_MCP_API_KEYS_DIR", str(private))
    return APIKeyStore(APIKeySettings.from_env(content))


def bearer(token):
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def test_keys_only_exposes_health_and_https_mcp(keys):
    _, key = keys.create("Headless client", owner="reader")
    with http_client() as client:
        assert client.get("/api/health").status_code == 200
        for path in ["/mcp", "/mcp/"]:
            for headers in [MCP_HEADERS, bearer("unknown")]:
                response = client.post(path, headers=headers, json=INITIALIZE)
                assert response.status_code == 401
                assert "Bearer" in response.headers["www-authenticate"]
                assert "resource_metadata" not in response.headers["www-authenticate"]
            plain = client.post("http://stash.example.test" + path, headers=bearer(key),
                                json=INITIALIZE)
            assert plain.status_code == 400
        for path in [
            "/", "/api/content/notes.md", "/ui", "/ui/raw/notes.md", "/ui/api-keys",
            "/metrics", "/openapi.json", "/auth/login", "/.well-known/oauth-protected-resource/mcp",
            "/mcp/other",
        ]:
            for headers in [{}, bearer(key)]:
                response = client.get(path, headers=headers)
                assert response.status_code == 404, path
                assert NOTE not in response.text
        assert client.put("/api/content/notes.md", headers=bearer(key),
                          json={"content": "REST update"}).status_code == 404
        assert (Config.CONTENT_DIR / "notes.md").read_text() == NOTE


@pytest.mark.asyncio
async def test_headless_mcp_client_reads_with_key_and_global_read_only(keys, monkeypatch):
    monkeypatch.setattr(Config, "READ_ONLY", True)
    _, key = keys.create("Reader", owner="reader")
    app = create_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app), headers=bearer(key), trust_env=False,
    ) as client:
        async with streamable_http_client(RESOURCE, http_client=client) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert "read_content" in names
                assert "create_content" not in names
                result = await session.call_tool("read_content", {"path": "notes.md"})
                assert not result.isError
                assert result.structuredContent["content"] == NOTE
                denied = await session.call_tool("create_content", {
                    "path": "created.md", "content": "A read-only service cannot save this file.",
                })
                assert denied.isError
                assert not (Config.CONTENT_DIR / "created.md").exists()


def test_running_app_rejects_revoked_and_expired_keys(keys, monkeypatch):
    monkeypatch.setattr(Config, "READ_ONLY", True)
    revoked, revoked_key = keys.create("Revoked reader", owner="reader")
    expiring, expiring_key = keys.create("Temporary reader", owner="reader", days=1)
    with http_client() as client:
        def read(key):
            return client.post("/mcp", headers=bearer(key), json=READ_NOTE)

        for key in [revoked_key, expiring_key]:
            assert rpc_result(read(key))["structuredContent"]["content"] == NOTE
        keys.revoke(revoked.id)
        assert read(revoked_key).status_code == 401
        assert rpc_result(read(expiring_key))["structuredContent"]["content"] == NOTE
        monkeypatch.setattr("stash_mcp.api_keys._now", lambda: expiring.expires_at)
        assert read(expiring_key).status_code == 401


@pytest.mark.parametrize("with_oauth", [False, True], ids=["keys-only", "with-oauth"])
def test_mcp_sessions_are_bound_to_individual_keys(keys, request, with_oauth):
    _, first = keys.create("First device", owner="reader")
    _, second = keys.create("Second device", owner="reader")
    other_credentials = [second]
    if with_oauth:
        issuer = request.getfixturevalue("oauth")
        other_credentials.append(issuer.token(subject="reader"))
    with http_client() as client:
        response = client.post("/mcp", headers=bearer(first), json=INITIALIZE)
        assert rpc_result(response)["serverInfo"]
        session_id = response.headers["mcp-session-id"]
        authorized = {**bearer(first), "mcp-session-id": session_id}
        assert client.post("/mcp", headers=authorized, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }).status_code == 202
        for token in other_credentials:
            headers = {**bearer(token), "mcp-session-id": session_id}
            assert client.get("/mcp/", headers=headers).status_code == 404
            assert client.post("/mcp/", headers=headers, json=READ_NOTE).status_code == 404
            assert client.delete("/mcp/", headers=headers).status_code == 404
        assert rpc_result(client.post("/mcp", headers=authorized, json=READ_NOTE))[
            "structuredContent"
        ]["content"] == NOTE
        create_note = {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "create_content", "arguments": {
                "path": "created.md", "content": "Created through MCP.",
            }},
        }
        assert not rpc_result(client.post("/mcp", headers=authorized, json=create_note))["isError"]
        assert (Config.CONTENT_DIR / "created.md").read_text() == "Created through MCP."


def test_oauth_and_keys_coexist_without_issuer_fallback(keys, oauth, monkeypatch):
    monkeypatch.setattr(Config, "READ_ONLY", True)
    _, key = keys.create("Headless client", owner="reader")
    old, revoked = keys.create("Old key", owner="reader")
    keys.revoke(old.id)
    with http_client() as client:
        discovery = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert discovery["resource"] == RESOURCE
        assert discovery["authorization_servers"] == [ISSUER]
        challenge = client.post("/mcp", headers=MCP_HEADERS, json=INITIALIZE)
        assert challenge.status_code == 401
        assert BASE + "/.well-known/oauth-protected-resource/mcp" in challenge.headers[
            "www-authenticate"
        ]
        oauth_token = oauth.token()
        response = client.post("/mcp", headers=bearer(oauth_token), json=READ_NOTE)
        assert rpc_result(response)["structuredContent"]["content"] == NOTE
        oauth.sign_in(client)
        assert client.get("/api/content/notes.md").json()["content"] == NOTE

        async def unexpected_issuer(*args, **kwargs):
            pytest.fail("A Stash API key reached the OAuth verifier or issuer")

        monkeypatch.setattr(BearerVerifier, "verify", unexpected_issuer)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_issuer)
        response = client.post("/mcp/", headers=bearer(key), json=READ_NOTE)
        assert rpc_result(response)["structuredContent"]["content"] == NOTE
        assert client.post("/mcp", headers=bearer(revoked), json=READ_NOTE).status_code == 401
        for second in [key, oauth_token]:
            headers = [*bearer(key).items(), ("Authorization", f"Bearer {second}")]
            assert client.post("/mcp", headers=headers, json=READ_NOTE).status_code == 401
        for path in ["/api/content/notes.md", "/ui/raw/notes.md", "/ui/api-keys"]:
            for token in [key, revoked]:
                response = client.get(path, headers=bearer(token))
                assert response.status_code == 401, path
                assert NOTE not in response.text


def test_disabled_key_feature_preserves_anonymous_http(content, monkeypatch):
    monkeypatch.delenv("STASH_MCP_API_KEYS_ENABLED", raising=False)
    private = content / "unused-key-state"
    monkeypatch.setenv("STASH_MCP_API_KEYS_DIR", str(private))
    with http_client() as client:
        assert client.get("/api/content/notes.md").json()["content"] == NOTE
        assert rpc_result(client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS))["serverInfo"]
        assert not private.exists()


@pytest.mark.asyncio
async def test_stdio_ignores_http_key_settings(content):
    private = content / "unused-key-state"
    params = StdioServerParameters(
        command=sys.executable, args=["-c", "from stash_mcp.server import run; run()"],
        cwd=Path(__file__).resolve().parents[1],
        env={
            "STASH_CONTENT_ROOT": str(content), "STASH_READ_ONLY": "true",
            "STASH_METRICS_ENABLED": "false", "STASH_MCP_API_KEYS_ENABLED": "true",
            "STASH_MCP_API_KEYS_DIR": str(private),
        },
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        result = await session.call_tool("read_content", {"path": "notes.md"})
        assert not result.isError
        assert result.structuredContent["content"] == NOTE
    assert not private.exists()
