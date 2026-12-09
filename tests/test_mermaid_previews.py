"""Browser-facing contracts for the isolated Mermaid renderer."""

from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import create_ui_router

DIAGRAM = 'flowchart LR\n    start["Review & edit"] --> finish["Résumé"]'


@pytest.fixture
def preview_client(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_file("diagram.mmd", DIAGRAM)
    fs.write_file("guide.md", f"# Guide\n\n```mermaid\n{DIAGRAM}\n```")
    app = FastAPI()
    app.include_router(create_ui_router(fs))
    app.mount("/static", StaticFiles(directory=Path(__file__).parents[1] / "stash_mcp/static"))
    with TestClient(app) as client:
        yield client


def test_standalone_preview_uses_an_opaque_frame(preview_client):
    response = preview_client.get("/ui/browse/diagram.mmd")
    assert response.status_code == 200
    doc = BeautifulSoup(response.text, "html.parser")
    frame = doc.select_one("iframe.mermaid-preview")
    assert frame["sandbox"] == ["allow-scripts"]
    assert frame["referrerpolicy"] == "no-referrer"
    location = urlsplit(frame["src"])
    assert location.path == "/ui/mermaid-preview"
    assert not location.query
    assert unquote(location.fragment) == DIAGRAM
    assert not doc.select('script[src*="mermaid"]')


def test_markdown_keeps_mermaid_as_text_until_the_frame_loads(preview_client):
    response = preview_client.get("/ui/browse/guide.md")
    assert response.status_code == 200
    doc = BeautifulSoup(response.text, "html.parser")
    code = doc.select_one("pre > code.language-mermaid")
    assert code.get_text().strip() == DIAGRAM
    assert not code.find(True)
    assert not doc.select('script[src*="mermaid"]')


def test_frame_policy_authorizes_only_local_renderer_scripts(preview_client):
    response = preview_client.get("/ui/mermaid-preview")
    assert response.status_code == 200
    directives = {}
    for directive in response.headers["Content-Security-Policy"].split(";"):
        name, *sources = directive.split()
        directives[name] = sources
    assert directives["sandbox"] == ["allow-scripts"]
    assert directives["default-src"] == ["'none'"]
    assert directives["form-action"] == directives["base-uri"] == ["'none'"]
    assert directives["img-src"] == ["data:"]
    assert response.headers["Referrer-Policy"] == "no-referrer"
    doc = BeautifulSoup(response.text, "html.parser")
    scripts = doc.find_all("script")
    assert [urlsplit(s["src"]).path for s in scripts] == [
        "/static/vendor/mermaid.min.js",
        "/static/mermaid-preview.js",
    ]
    assert len(directives["script-src"]) == 1
    for script in scripts:
        assert not urlsplit(script["src"]).netloc
        assert directives["script-src"] == [f"'nonce-{script['nonce']}'"]
        assert not script.get_text()
    # dist/mermaid.min.js from the registry-verified mermaid@12.4.1 npm tarball.
    bundle = preview_client.get(scripts[0]["src"])
    assert bundle.status_code == 200
    assert sha256(bundle.content).hexdigest() == (
        "9b5293fd4b93ee841010d1089147c585d2a29a7f9605070d2a0d8d3c32f90820"
    )


def test_diagram_viewport_is_keyboard_reachable(preview_client):
    doc = BeautifulSoup(preview_client.get("/ui/mermaid-preview").text, "html.parser")
    viewport = doc.select_one("#viewport")
    assert viewport["tabindex"] == "0"
    assert "Arrow keys pan" in viewport["aria-label"]
    script = preview_client.get("/static/mermaid-preview.js").text
    assert 'viewport.addEventListener("keydown"' in script
