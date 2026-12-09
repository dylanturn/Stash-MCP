"""Browser-session controls in the shared UI layout."""

from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import create_ui_router


def test_sign_out_is_scoped_to_the_oauth_router(tmp_path):
    filesystem = FileSystem(tmp_path)
    filesystem.write_file("notes.md", "# Notes")
    public, private = FastAPI(), FastAPI()
    public.include_router(create_ui_router(filesystem))
    private.include_router(create_ui_router(filesystem, read_only=True, oauth_enabled=True))
    with TestClient(public) as anonymous, TestClient(private) as signed_in:
        for route in ["/ui", "/ui/browse/notes.md", "/ui/map", "/ui/activity"]:
            page = BeautifulSoup(signed_in.get(route).text, "html.parser")
            assert page.select_one('header.top-bar a[href="/auth/logout"]').get_text() == "Sign out"
            assert "/auth/logout" not in anonymous.get(route).text
        assert "/auth/logout" not in signed_in.get("/ui/mermaid-preview").text
