"""Search updates through the stdio and HTTP entry points."""

import asyncio
import hashlib
import threading
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP

from stash_mcp import main, server
from stash_mcp.config import Config


@pytest.mark.parametrize("transport", ["http", "stdio"])
async def test_tracked_startup_defers_provider_input_while_checkout_is_busy(
    tmp_path, monkeypatch, transport,
):
    from stash_mcp.publication_guard import LiveReadGuard
    from stash_mcp.search import SearchEngine

    root = tmp_path / "content"
    root.mkdir()
    (root / "notes.md").write_text("Published notes")
    admin = tmp_path / "admin"
    admin.mkdir()
    guard = LiveReadGuard(admin)
    observed = threading.Event()
    start_read = guard.start_read

    def record_attempt():
        observed.set()
        return start_read()

    monkeypatch.setattr(guard, "start_read", record_attempt)
    git = Mock()
    git.live_read_guard.return_value = guard
    embed = AsyncMock(side_effect=lambda texts: [[1.0] for _ in texts])
    engine = SearchEngine(root, tmp_path / "index", embed_fn=embed)
    monkeypatch.setattr(Config, "CONTENT_DIR", root)
    monkeypatch.setattr(Config, "READ_ONLY", True)
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    module = main if transport == "http" else server
    monkeypatch.setattr(module, "_create_git_backend", lambda: git)
    monkeypatch.setattr(module, "_create_search_engine", lambda *args: engine)
    journal = admin / "stash-publication.json"
    journal.write_text("{}")

    async with asyncio.timeout(5):
        if transport == "http":
            app = main.create_app()
            async with app.router.lifespan_context(app):
                assert await asyncio.to_thread(observed.wait, 3)
                embed.assert_not_awaited()
            # A durable journal does not keep HTTP shutdown waiting on indexing.
            assert not engine.ready
        else:
            stdio = AsyncMock()
            monkeypatch.setattr(FastMCP, "run_stdio_async", stdio)
            running = asyncio.create_task(server.main())
            try:
                assert await asyncio.to_thread(observed.wait, 3)
                embed.assert_not_awaited()
                journal.unlink()
                await running
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            assert engine.ready
            stdio.assert_awaited_once()


async def test_stdio_indexes_changes_and_finishes_updates_at_shutdown(tmp_path, monkeypatch):
    engine = AsyncMock()
    monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    monkeypatch.setattr(server, "_create_search_engine", lambda filesystem: engine)

    async def run_session(mcp):
        async with Client(mcp) as client:
            await client.call_tool("create_content", {"path": "a.md", "content": "old"})
            await client.call_tool(
                "overwrite_content",
                {"path": "a.md", "content": "new", "sha": hashlib.sha256(b"old").hexdigest()},
            )
            await client.call_tool("move_content", {"source_path": "a.md", "dest_path": "b.md"})
            await client.call_tool(
                "delete_content", {"path": "b.md", "sha": hashlib.sha256(b"new").hexdigest()}
            )

    monkeypatch.setattr(FastMCP, "run_stdio_async", run_session)
    await server.main()

    assert engine.method_calls == [
        call.build_index(),
        call.index_file("a.md"),
        call.index_file("a.md"),
        call.move_file_index("a.md", "b.md"),
        call.remove_file("b.md"),
    ]


def test_overlapping_http_apps_deliver_events_only_to_their_own_search_index(tmp_path, monkeypatch):
    engines = [AsyncMock(), AsyncMock()]
    apps = []
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    for i, engine in enumerate(engines):
        monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path / str(i))
        monkeypatch.setattr(main, "_create_search_engine", lambda engine=engine: engine)
        apps.append(main.create_app())

    with TestClient(apps[0]) as first:
        with TestClient(apps[1]) as second:
            assert first.post("/api/content/first.md", json={"content": "first"}).status_code == 201
            response = second.post(
                "/ui/save", data={"path": "second.md", "content": "second"}, follow_redirects=False
            )
            assert response.status_code == 303
        assert first.delete("/api/content/first.md").status_code == 200

    engines[0].index_file.assert_awaited_once_with("first.md")
    engines[0].remove_file.assert_awaited_once_with("first.md")
    engines[1].index_file.assert_awaited_once_with("second.md")
    engines[1].remove_file.assert_not_called()


@pytest.mark.parametrize("entrypoint", [main, server])
@pytest.mark.parametrize("use_sync_token", [True, False])
def test_entrypoint_scopes_git_token_to_its_configured_url(
    tmp_path, monkeypatch, entrypoint, use_sync_token
):
    backend = Mock()
    monkeypatch.setattr("stash_mcp.git_backend.GitBackend", backend)
    monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(Config, "GIT_TRACKING", True)
    monkeypatch.setattr(Config, "GIT_CLONE_URL", "https://example.org/clone.git")
    monkeypatch.setattr(Config, "GIT_CLONE_TOKEN", "clone-token")
    monkeypatch.setattr(Config, "GIT_SYNC_URL", "https://example.org/sync.git")
    monkeypatch.setattr(Config, "GIT_SYNC_TOKEN", "sync-token" if use_sync_token else None)

    entrypoint._create_git_backend()

    backend.assert_called_once_with(
        tmp_path,
        sync_token="sync-token" if use_sync_token else "clone-token",
        credential_url=Config.GIT_SYNC_URL if use_sync_token else Config.GIT_CLONE_URL,
        author_default=Config.GIT_AUTHOR_DEFAULT,
    )
