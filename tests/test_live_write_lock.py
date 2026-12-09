import asyncio
import hashlib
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


@pytest.fixture
def observed_write_lock(tmp_path, monkeypatch, tracked_app):
    backend = GitBackend(tmp_path)
    lock = backend.publication_lock()
    write_arrived = threading.Event()
    original = GitBackend.publication_lock

    def observed_lock(self):
        write_arrived.set()
        return original(self)

    monkeypatch.setattr(GitBackend, "publication_lock", observed_lock)
    return lock, write_arrived


@pytest.mark.parametrize("route", ["rest", "ui"])
async def test_live_writes_wait_for_publication_while_reads_remain_available(
    tmp_path, route, tracked_app, observed_write_lock
):
    lock, write_arrived = observed_write_lock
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


@pytest.mark.parametrize("root_path", ["", "/workspace-stash"])
async def test_live_read_retries_after_publication(tmp_path, monkeypatch, tracked_app, root_path):
    original = FileSystem.read_file

    def read_across_publication(self, path):
        content = original(self, path)
        advance_generation(tmp_path / ".git")
        return content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app, root_path=root_path),
        base_url="http://testserver" + root_path,
    ) as client:
        with monkeypatch.context() as patch:
            patch.setattr(FileSystem, "read_file", read_across_publication)
            response = await client.get("/api/content/notes.md")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert "published" not in response.text
        retry = await client.get("/api/content/notes.md")
        assert retry.json()["content"] == "published"


@pytest.mark.parametrize(("method", "path", "media_type", "body", "status"), [
    ("PUT", "/api/content/notes.md", "application/json", b'{"content":"updated"}', 200),
    ("POST", "/ui/save", "application/x-www-form-urlencoded", b"path=notes.md&content=saved", 303),
    ("PUT", "/ui/gantt-schedule/plan.gantt", "application/json",
     b'{"revision":"previous","changes":[]}', 409),
    ("PUT", "/api/content/notes.md", "application/json", b'{"content":[]}', 422),
    ("POST", "/ui/save", "application/x-www-form-urlencoded", b"path=notes.md", 422),
    ("PUT", "/ui/gantt-schedule/plan.gantt", "application/json", b'{"changes":[]}', 422),
])
async def test_content_write_lock_starts_after_body_validation(
    tracked_app, tmp_path, monkeypatch, method, path, media_type, body, status
):
    (tmp_path / "plan.gantt").write_text("sections: []\n", encoding="utf-8")
    steps = []
    publication_lock = GitBackend.publication_lock

    def record_lock(backend):
        steps.append("lock")
        return publication_lock(backend)

    async def body_chunks():
        yield body[:5]
        yield body[5:]
        steps.append("body complete")

    monkeypatch.setattr(GitBackend, "publication_lock", record_lock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app), base_url="http://testserver"
    ) as client:
        response = await client.request(
            method, path, headers={"Content-Type": media_type}, content=body_chunks()
        )
    assert response.status_code == status
    assert steps == (["body complete"] if status == 422 else ["body complete", "lock"])


async def test_queued_gantt_edit_uses_the_revision_after_publication(
    tracked_app, tmp_path, observed_write_lock
):
    chart = tmp_path / "plan.gantt"
    chart.write_text("sections: []\n", encoding="utf-8")
    revision = hashlib.sha256(chart.read_bytes()).hexdigest()
    lock, wait_started = observed_write_lock
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app), base_url="http://testserver"
    ) as client:
        with lock:
            write = asyncio.create_task(client.put(
                "/ui/gantt-schedule/plan.gantt", json={"revision": revision, "changes": []}
            ))
            assert await asyncio.to_thread(wait_started.wait, 5)
            chart.write_text("# Published revision\nsections: []\n", encoding="utf-8")
        assert (await asyncio.wait_for(write, 5)).status_code == 409
        assert chart.read_text().startswith("# Published revision")


async def test_cancelled_http_writer_leaves_content_and_lock_available(
    tracked_app, tmp_path, observed_write_lock
):
    lock, wait_started = observed_write_lock
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tracked_app), base_url="http://testserver"
    ) as client:
        with lock:
            queued = asyncio.create_task(client.delete("/api/content/notes.md"))
            assert await asyncio.to_thread(wait_started.wait, 5)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
        assert (tmp_path / "notes.md").read_text() == "published"
        saved = await asyncio.wait_for(
            client.put("/api/content/notes.md", json={"content": "next edit"}), 5
        )
        assert saved.status_code == 200
