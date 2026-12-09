"""MCP API key management is independent of publishing Git content."""

from bs4 import BeautifulSoup

from stash_mcp.api_keys_ui import owner_for_subject
from stash_mcp.config import Config
from tests import test_api_key_app, test_oauth_app
from tests.test_oauth_app import BASE, ISSUER, http_client
from tests.test_transactions import _init_repo

content = test_oauth_app.content
oauth = test_oauth_app.oauth
keys = test_api_key_app.keys


def test_personal_key_can_be_revoked_while_git_publication_blocks_content(
    keys, oauth, content, monkeypatch
):
    _init_repo(content)
    monkeypatch.setattr(Config, "GIT_TRACKING", True)
    key, token = keys.create("Documentation client", owner=owner_for_subject(ISSUER, "reader"))
    with http_client() as client:
        oauth.sign_in(client)
        (content / ".git" / "stash-publication.json").touch()
        assert client.get("/api/content/notes.md").status_code == 503
        listing = client.get("/ui/api-keys")
        assert listing.status_code == 200
        page = BeautifulSoup(listing.text, "html.parser")
        form = page.find("form", action=f"/ui/api-keys/{key.id}/revoke")
        response = client.post(
            form["action"],
            headers={"Origin": BASE},
            data={"csrf_token": form.find("input", {"name": "csrf_token"})["value"]},
        )
        assert response.status_code == 303
        assert keys.verify(token) is None


def test_allowed_mcp_browser_origin_can_preflight_before_key_authentication(keys, monkeypatch):
    origin = "https://mcp-client.example.test"
    monkeypatch.setattr(Config, "ALLOWED_ORIGINS", (origin,))
    with http_client() as client:
        preflight = client.options(
            "/mcp",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, mcp-session-id",
            },
        )
        assert preflight.is_success
        assert preflight.headers["access-control-allow-origin"] == origin
        gated = client.post("/mcp", headers={"Origin": origin})
        assert gated.status_code == 401
        assert gated.headers["access-control-allow-origin"] == origin
        assert "www-authenticate" in gated.headers["access-control-expose-headers"].lower()
