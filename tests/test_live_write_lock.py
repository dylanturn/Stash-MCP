import asyncio
import subprocess
import threading

import httpx
import pytest

from stash_mcp import main
from stash_mcp.config import Config
from stash_mcp.filesystem import FileSystem
from stash_mcp.git_backend import GitBackend
from stash_mcp.publication_guard import advance_generation


@pytest.fixture()
def tracked_app(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "notes.md").write_text("published", encoding="utf-8")
    subprocess.run(["git", "add", "notes.md"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
         "commit", "-qm", "initial"],
        cwd=tmp_path, check=True,
    )
    monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(Config, "GIT_TRACKING", True)
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    return main.create_app()


@pytest.mark.parametrize("route", ["rest", "ui"])
async def test_live_writes_wait_for_publication_while_reads_remain_available(
    tmp_path, monkeypatch, route, tracked_app
):
    backend = GitBackend(tmp_path)
    lock = backend.publication_lock()
    write_arrived = threading.Event()
    original = GitBackend.publication_lock

    def observed_lock(self):
        write_arrived.set()
        return original(self)

    monkeypatch.setattr(GitBackend, "publication_lock", observed_lock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app), base_url="http://testserver"
    ) as client:
        with lock:
            call = (
                client.put("/api/content/notes.md", json={"content": "edited"}) if route == "rest"
                else client.post("/ui/save", data={"path": "notes.md", "content": "edited"})
            )
            request = asyncio.create_task(call)
            assert await asyncio.to_thread(write_arrived.wait, 5)
            read = await asyncio.wait_for(client.get("/api/content/notes.md"), timeout=5)
            assert read.json()["content"] == "published"
            assert not request.done()
        response = await asyncio.wait_for(request, timeout=5)
        assert response.status_code in {200, 303}
        assert (tmp_path / "notes.md").read_text() == "edited"


async def test_live_read_retries_after_publication(tmp_path, monkeypatch, tracked_app):
    original = FileSystem.read_file

    def read_across_publication(self, path):
        content = original(self, path)
        advance_generation(tmp_path / ".git")
        return content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app), base_url="http://testserver"
    ) as client:
        with monkeypatch.context() as patch:
            patch.setattr(FileSystem, "read_file", read_across_publication)
            response = await client.get("/api/content/notes.md")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert "published" not in response.text
        retry = await client.get("/api/content/notes.md")
        assert retry.json()["content"] == "published"
