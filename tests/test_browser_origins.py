import pytest
from fastapi.testclient import TestClient

from stash_mcp.api import create_api
from stash_mcp.config import Config, _allowed_browser_origins
from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import create_ui_router


@pytest.fixture
def browser_app(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "ALLOWED_ORIGINS", ("https://editor.example",))
    fs = FileSystem(tmp_path)
    fs.write_file("notes.md", "# Notes")
    app = create_api(fs)
    app.include_router(create_ui_router(fs))
    return TestClient(app), fs


@pytest.mark.parametrize("origin", ["null", "https://elsewhere.example"])
def test_untrusted_browser_context_is_denied_before_handlers(browser_app, origin):
    client, fs = browser_app
    headers = {"Origin": origin}
    assert client.get("/api/content/notes.md", headers=headers).status_code == 403
    reply = client.post("/ui/save", data={"path": "notes.md", "content": "new"}, headers=headers)
    assert reply.status_code == 403
    assert fs.read_file("notes.md") == "# Notes"


def test_same_origin_browser_and_headless_client_remain_usable(browser_app):
    client, fs = browser_app
    response = client.post(
        "/ui/save", data={"path": "notes.md", "content": "saved"},
        headers={"Origin": "http://testserver"}, follow_redirects=False,
    )
    assert response.status_code == 303
    assert fs.read_file("notes.md") == "saved"
    assert client.get("/api/content/notes.md").status_code == 200
    page = client.get("/ui/browse/notes.md")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"


def test_only_configured_origin_passes_credentialed_preflight(browser_app):
    client, _ = browser_app
    headers = {"Origin": "https://editor.example", "Access-Control-Request-Method": "PUT"}
    response = client.options("/api/content/notes.md", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://editor.example"
    assert response.headers["access-control-allow-credentials"] == "true"
    headers["Origin"] = "null"
    assert client.options("/api/content/notes.md", headers=headers).status_code == 403


def test_cross_site_write_with_omitted_origin_is_denied(browser_app):
    client, fs = browser_app
    reply = client.delete("/api/content/notes.md", headers={"Sec-Fetch-Site": "cross-site"})
    assert reply.status_code == 403
    assert fs.file_exists("notes.md")


def test_opaque_diagram_frame_can_load_only_its_packaged_scripts(tmp_path, monkeypatch):
    from stash_mcp.main import create_app

    monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    client = TestClient(create_app())
    headers = {"Origin": "null"}
    for path in ["/static/mermaid-preview.js", "/static/vendor/mermaid.min.js"]:
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert "javascript" in response.headers["content-type"]
        assert "access-control-allow-credentials" not in response.headers
    assert client.get("/api/tree", headers=headers).status_code == 403


@pytest.mark.parametrize("entry", ["*", "null", "https://*.example", "https://app.example/path"])
def test_allowed_origins_require_concrete_browser_origins(entry):
    with pytest.raises(ValueError):
        _allowed_browser_origins(entry)
