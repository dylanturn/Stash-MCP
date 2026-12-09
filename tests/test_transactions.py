"""Tests for TransactionManager and git backend transaction methods."""

import asyncio
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from stash_mcp.filesystem import FileSystem, InvalidPathError
from stash_mcp.transactions import TransactionError, TransactionManager, session_key

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _init_repo(path: Path) -> None:
    """Initialise a bare git repo at *path* with a single commit."""
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("# Test\n")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "Initial commit"],
        check=True,
        capture_output=True,
    )


def _make_tm(tmpdir: Path) -> tuple[TransactionManager, FileSystem]:
    """Create a TransactionManager backed by a real git repo."""
    from stash_mcp.git_backend import GitBackend

    _init_repo(tmpdir)
    fs = FileSystem(tmpdir)
    git = GitBackend(tmpdir)
    return TransactionManager(fs, git), fs


async def test_draft_respects_live_git_layout_changes_before_publication(tmp_path):
    tm, live = _make_tm(tmp_path)
    path = "archive/notes.txt"
    live.write_file(path, "original")
    tm.git.commit("Add an archive note")
    transaction_id = await tm.start_transaction("owner", 30, 1)
    try:
        with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
            tm.write_file(path, "pending")
            # The operator designates an existing directory as Git storage.
            # Its new pointer exists only in the live checkout.
            subprocess.run(
                ["git", "init", "-q", "--separate-git-dir", str(tmp_path / "archive"),
                 str(tmp_path / "nested")], check=True, capture_output=True,
            )
            with pytest.raises(InvalidPathError):
                tm.read_file(path)
            with pytest.raises(TransactionError, match="private draft is still open"):
                await tm.end_transaction("owner", "Update note", transaction_id=transaction_id)
        assert (tmp_path / path).read_text() == "original"
    finally:
        await tm.abort_transaction("owner", transaction_id)


# ---------------------------------------------------------------------------
# GitBackend — commit / reset_hard / push
# ---------------------------------------------------------------------------


class TestGitBackendNewMethods:
    def test_commit_stages_and_commits(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            _init_repo(path)
            from stash_mcp.git_backend import GitBackend

            git = GitBackend(path)
            (path / "new.txt").write_text("hello")
            git.commit("Add new.txt")
            result = subprocess.run(
                ["git", "-C", tmpdir, "log", "--oneline"],
                capture_output=True,
                text=True,
            )
            assert "Add new.txt" in result.stdout

    def test_commit_with_author(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            _init_repo(path)
            from stash_mcp.git_backend import GitBackend

            git = GitBackend(path)
            (path / "authored.txt").write_text("authored content")
            git.commit("Add authored file", author="Custom Author <custom@example.com>")
            result = subprocess.run(
                ["git", "-C", tmpdir, "log", "--format=%an <%ae>", "-1"],
                capture_output=True,
                text=True,
            )
            assert "Custom Author" in result.stdout
            assert "custom@example.com" in result.stdout

    def test_reset_hard_discards_changes(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            _init_repo(path)
            from stash_mcp.git_backend import GitBackend

            git = GitBackend(path)
            (path / "README.md").write_text("changed content")
            git.reset_hard()
            assert (path / "README.md").read_text() == "# Test\n"

    def test_commit_raises_on_nothing_to_commit(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            _init_repo(path)
            from stash_mcp.git_backend import GitBackend

            git = GitBackend(path)
            # Nothing changed — commit should fail
            with pytest.raises(RuntimeError, match="git commit failed"):
                git.commit("Empty commit")

    def test_push_raises_on_no_remote(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            _init_repo(path)
            from stash_mcp.git_backend import GitBackend

            git = GitBackend(path)
            with pytest.raises(RuntimeError, match="git push failed"):
                git.push("nonexistent-remote", "main")


# ---------------------------------------------------------------------------
# TransactionManager — write gating
# ---------------------------------------------------------------------------


class TestTransactionManagerDelegationCoverage:
    """TransactionManager wraps FileSystem with an explicit allowlist.

    It has no ``__getattr__`` fallback, so any FileSystem method the MCP
    server calls but the wrapper forgets to delegate raises
    ``AttributeError`` at runtime — and only in the configuration that
    actually installs the wrapper (writes enabled + git backend), which
    tests using a bare FileSystem never exercise.
    """

    def test_delegates_every_public_filesystem_method(self):
        public = {
            name
            for name in vars(FileSystem)
            if not name.startswith("_") and callable(getattr(FileSystem, name))
        }
        missing = {name for name in public if not hasattr(TransactionManager, name)}
        assert not missing, f"TransactionManager is missing delegations for: {missing}"

    def test_delegates_every_filesystem_attribute_the_server_uses(self):
        import ast

        import stash_mcp.mcp_server as server_mod

        # Parse rather than regex-scan so only real attribute accesses on the
        # injected `filesystem` count — not mentions in comments or docstrings.
        tree = ast.parse(Path(server_mod.__file__).read_text(encoding="utf-8"))
        used = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "filesystem"
        }
        assert used, "found no filesystem attribute accesses — is the scan still valid?"
        missing = {name for name in used if not hasattr(TransactionManager, name)}
        assert not missing, (
            f"mcp_server calls filesystem.{{{', '.join(sorted(missing))}}} but "
            "TransactionManager does not delegate it"
        )

    def test_try_read_text_passes_through(self):
        with TemporaryDirectory() as tmpdir:
            tm, _fs = _make_tm(Path(tmpdir))
            assert tm.try_read_text("README.md") == "# Test\n"
            assert tm.try_read_text("does-not-exist.md") is None

    def test_resolve_path_passes_through(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            assert tm._resolve_path("README.md") == fs._resolve_path("README.md")


class TestTransactionManagerWriteGating:
    @pytest.mark.asyncio
    async def test_write_blocked_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            with pytest.raises(TransactionError, match="No active transaction"):
                tm.write_file("test.txt", "content")

    @pytest.mark.asyncio
    async def test_write_bytes_blocked_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            with pytest.raises(TransactionError, match="No active transaction"):
                tm.write_bytes("image.png", b"\x89PNG")
            assert not fs.file_exists("image.png")

    @pytest.mark.asyncio
    async def test_delete_blocked_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            fs.write_file("README.md", "x")  # write directly to fs
            with pytest.raises(TransactionError, match="No active transaction"):
                tm.delete_file("README.md")

    @pytest.mark.asyncio
    async def test_move_blocked_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            fs.write_file("README.md", "x")
            with pytest.raises(TransactionError, match="No active transaction"):
                tm.move_file("README.md", "moved.md")

    @pytest.mark.asyncio
    async def test_read_passes_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            # README.md created by _init_repo
            content = tm.read_file("README.md")
            assert "Test" in content

    @pytest.mark.asyncio
    async def test_list_passes_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            files = tm.list_all_files()
            assert "README.md" in files

    @pytest.mark.asyncio
    async def test_file_exists_passes_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            assert tm.file_exists("README.md")


# ---------------------------------------------------------------------------
# TransactionManager — lifecycle
# ---------------------------------------------------------------------------


@pytest.fixture
def owner_session(monkeypatch):
    monkeypatch.setattr("stash_mcp.transactions._get_current_session_id", lambda: "session-1")


@pytest.mark.usefixtures("owner_session")
class TestTransactionManagerLifecycle:
    @pytest.mark.asyncio
    async def test_start_returns_uuid(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            txn_id = await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            assert isinstance(txn_id, str)
            import uuid as _uuid
            # Verify it's a valid UUID
            assert _uuid.UUID(txn_id)
            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_write_allowed_during_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, fs = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            # Should not raise
            tm.write_file("new.txt", "hello")
            assert tm.file_exists("new.txt")
            assert not fs.file_exists("new.txt")
            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_end_transaction_commits(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            tm, fs = _make_tm(path)
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            tm.write_file("committed.txt", "content")
            await tm.end_transaction("session-1", "Add committed.txt")
            result = subprocess.run(
                ["git", "-C", tmpdir, "log", "--oneline"],
                capture_output=True,
                text=True,
            )
            assert "Add committed.txt" in result.stdout

    @pytest.mark.asyncio
    async def test_end_transaction_commits_with_author(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            tm, fs = _make_tm(path)
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            tm.write_file("authored.txt", "content")
            await tm.end_transaction(
                "session-1",
                "Add authored file",
                author="Agent Smith <agent@example.com>",
            )
            result = subprocess.run(
                ["git", "-C", tmpdir, "log", "--format=%an <%ae>", "-1"],
                capture_output=True,
                text=True,
            )
            assert "Agent Smith" in result.stdout
            assert "agent@example.com" in result.stdout

    @pytest.mark.asyncio
    async def test_abort_transaction_resets(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            tm, fs = _make_tm(path)
            original = (path / "README.md").read_text()
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            tm.write_file("README.md", "corrupted")
            await tm.abort_transaction("session-1")
            assert (path / "README.md").read_text() == original

    @pytest.mark.asyncio
    async def test_lock_released_after_end(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            await tm.abort_transaction("session-1")
            assert not tm._lock.locked()

    @pytest.mark.asyncio
    async def test_cannot_start_second_transaction_same_session(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            with pytest.raises(TransactionError, match="already active"):
                await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_second_session_waits_for_lock(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)

            # Session 2 should time out because session 1 holds the lock
            with pytest.raises(TransactionError, match="unavailable"):
                await tm.start_transaction("session-2", timeout=30, lock_wait=0.1)

            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_end_by_wrong_session_raises(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            with pytest.raises(TransactionError, match="No active transaction for this session"):
                await tm.end_transaction("session-2", "should fail")
            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_abort_by_wrong_session_raises(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            with pytest.raises(TransactionError, match="No active transaction for this session"):
                await tm.abort_transaction("session-2")
            await tm.abort_transaction("session-1")


# ---------------------------------------------------------------------------
# TransactionManager — timeout
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("owner_session")
class TestTransactionManagerTimeout:
    @pytest.mark.asyncio
    async def test_transaction_auto_aborts_on_timeout(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            tm, fs = _make_tm(path)
            original = (path / "README.md").read_text()
            await tm.start_transaction("session-1", timeout=0.1, lock_wait=5)
            tm.write_file("README.md", "should be reverted")
            # Wait for auto-abort
            await asyncio.sleep(0.5)
            assert (path / "README.md").read_text() == original
            assert not tm._lock.locked()
            assert tm._active_id is None

    @pytest.mark.asyncio
    async def test_second_session_acquires_lock_after_timeout(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=0.1, lock_wait=5)
            # Wait for auto-abort
            await asyncio.sleep(0.5)
            # Session 2 should now be able to acquire
            txn_id = await tm.start_transaction("session-2", timeout=30, lock_wait=5)
            assert txn_id is not None
            await tm.abort_transaction("session-2")


# ---------------------------------------------------------------------------
# TransactionManager — sync callbacks
# ---------------------------------------------------------------------------


class TestTransactionManagerSyncCallbacks:
    @pytest.mark.asyncio
    async def test_pause_called_on_start(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            pause = MagicMock()
            resume = MagicMock()
            tm.set_sync_callbacks(pause, resume)
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            pause.assert_called_once()
            resume.assert_not_called()
            await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_resume_called_on_end(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            pause = MagicMock()
            resume = MagicMock()
            tm.set_sync_callbacks(pause, resume)
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            await tm.abort_transaction("session-1")
            resume.assert_called_once()

    @pytest.mark.asyncio
    async def test_resume_called_on_abort(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            pause = MagicMock()
            resume = MagicMock()
            tm.set_sync_callbacks(pause, resume)
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            await tm.abort_transaction("session-1")
            resume.assert_called_once()

    @pytest.mark.asyncio
    async def test_resume_called_on_timeout(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            pause = MagicMock()
            resume = MagicMock()
            tm.set_sync_callbacks(pause, resume)
            await tm.start_transaction("session-1", timeout=0.1, lock_wait=5)
            await asyncio.sleep(0.5)
            resume.assert_called_once()


# ---------------------------------------------------------------------------
# MCP transaction tools
# ---------------------------------------------------------------------------


class TestMCPTransactionTools:
    """Tests for MCP start/end/abort_content_transaction tools."""

    def _make_mcp(self, tmpdir: Path):
        from stash_mcp.git_backend import GitBackend
        from stash_mcp.mcp_server import create_mcp_server

        _init_repo(tmpdir)
        fs = FileSystem(tmpdir)
        git = GitBackend(tmpdir)
        tm = TransactionManager(fs, git)
        with (
            patch("stash_mcp.mcp_server.Config.READ_ONLY", False),
            patch("stash_mcp.mcp_server.Config.GIT_SYNC_ENABLED", False),
        ):
            mcp = create_mcp_server(tm, git_backend=git)
        return mcp, tm, fs

    def _mock_context(self, session_obj=None):
        from fastmcp.server.context import Context, _current_context

        ctx = MagicMock(spec=Context)
        ctx.session = session_obj or MagicMock()
        ctx.session.send_resource_updated = AsyncMock()
        ctx.send_resource_list_changed = AsyncMock()
        token = _current_context.set(ctx)
        return ctx, token

    @pytest.mark.asyncio
    async def test_find_content_works_through_transaction_manager(self):
        """find_content reads via try_read_text, which the wrapper must delegate.

        Every other find_content test injects a bare FileSystem, so a missing
        delegation only surfaces in the wrapped (production) configuration.
        """
        import json

        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            fs.write_file("notes.md", "alpha\nfindme here\nomega")
            tool = await mcp.get_tool("find_content")
            data = json.loads(str((await tool.run({"pattern": "findme"})).content[0].text))
            assert [(m["file_path"], m["line_number"]) for m in data["matches"]] == [
                ("notes.md", 2)
            ]

    @pytest.mark.asyncio
    async def test_move_content_batch_validation_works_through_transaction_manager(self):
        """move_content_batch resolves destinations via the wrapper's _resolve_path."""
        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            fs.write_file("src.md", "body")
            fs.write_file("taken.md", "body")
            tm.git.commit("Seed source and destination")
            ctx, token = self._mock_context()
            try:
                await tm.start_transaction(session_key(ctx), timeout=30, lock_wait=1)
                tool = await mcp.get_tool("move_content_batch")
                with pytest.raises(ValueError, match="Destination already exists"):
                    await tool.run(
                        {"moves": [{"source_path": "src.md", "dest_path": "taken.md"}]}
                    )
            finally:
                from fastmcp.server.context import _current_context

                _current_context.reset(token)
                await tm.close()

    @pytest.mark.asyncio
    async def test_transaction_tools_registered(self):
        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            tool_names = set((await mcp.get_tools()).keys())
            assert "start_content_transaction" in tool_names
            assert "commit_content_transaction" in tool_names
            assert "abort_content_transaction" in tool_names

    @pytest.mark.asyncio
    async def test_start_returns_uuid(self):
        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            ctx, token = self._mock_context()
            try:
                tool = await mcp.get_tool("start_content_transaction")
                result = await tool.run({})
                import uuid as _uuid

                # The result text should contain a valid UUID string
                text = str(result.content).strip()
                # UUID may be wrapped in quotes/brackets by the serializer; extract it
                import re

                uuid_match = re.search(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    text,
                )
                assert uuid_match is not None, f"No UUID found in result: {text}"
                _uuid.UUID(uuid_match.group())
            finally:
                from fastmcp.server.context import _current_context

                _current_context.reset(token)
                if tm._active_session is not None:
                    await tm.abort_transaction(tm._active_session)

    @pytest.mark.asyncio
    async def test_write_blocked_without_transaction(self):
        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            ctx, token = self._mock_context()
            try:
                tool = await mcp.get_tool("create_content")
                with pytest.raises((ValueError, TransactionError)):
                    await tool.run({"path": "new.md", "content": "hello"})
            finally:
                from fastmcp.server.context import _current_context

                _current_context.reset(token)

    @pytest.mark.asyncio
    async def test_write_allowed_after_start(self):
        with TemporaryDirectory() as tmpdir:
            mcp, tm, fs = self._make_mcp(Path(tmpdir))
            session_obj = MagicMock()
            ctx, token = self._mock_context(session_obj)
            try:
                start_tool = await mcp.get_tool("start_content_transaction")
                await start_tool.run({})

                create_tool = await mcp.get_tool("create_content")
                result = await create_tool.run({"path": "new.md", "content": "hello"})
                assert "Created" in str(result.content)
            finally:
                from fastmcp.server.context import _current_context

                _current_context.reset(token)
                if tm._active_session is not None:
                    await tm.abort_transaction(tm._active_session)

    @pytest.mark.asyncio
    async def test_abort_resets_changes(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir)
            mcp, tm, fs = self._make_mcp(path)
            original = (path / "README.md").read_text()
            session_obj = MagicMock()
            ctx, token = self._mock_context(session_obj)
            try:
                start_tool = await mcp.get_tool("start_content_transaction")
                await start_tool.run({})

                overwrite_tool = await mcp.get_tool("overwrite_content")
                import hashlib

                sha = hashlib.sha256(original.encode()).hexdigest()
                await overwrite_tool.run(
                    {"path": "README.md", "content": "corrupted", "sha": sha}
                )

                abort_tool = await mcp.get_tool("abort_content_transaction")
                result = await abort_tool.run({})
                assert "aborted" in str(result.content).lower()
            finally:
                from fastmcp.server.context import _current_context

                _current_context.reset(token)

            assert (path / "README.md").read_text() == original


# ---------------------------------------------------------------------------
# Mode matrix
# ---------------------------------------------------------------------------


class TestModeMatrix:
    """Verify the mode matrix: transaction tools only appear in the right mode."""

    @pytest.mark.asyncio
    async def test_no_transaction_tools_when_read_only(self):
        with TemporaryDirectory() as tmpdir:
            from stash_mcp.git_backend import GitBackend
            from stash_mcp.mcp_server import create_mcp_server

            _init_repo(Path(tmpdir))
            fs = FileSystem(Path(tmpdir))
            git = GitBackend(Path(tmpdir))
            with patch("stash_mcp.mcp_server.Config.READ_ONLY", True):
                mcp = create_mcp_server(fs, git_backend=git)
            tool_names = set((await mcp.get_tools()).keys())
            assert "start_content_transaction" not in tool_names
            assert "commit_content_transaction" not in tool_names
            assert "abort_content_transaction" not in tool_names

    @pytest.mark.asyncio
    async def test_no_transaction_tools_without_git_tracking(self):
        with TemporaryDirectory() as tmpdir:
            from stash_mcp.mcp_server import create_mcp_server

            fs = FileSystem(Path(tmpdir))
            with patch("stash_mcp.mcp_server.Config.READ_ONLY", False):
                # No git_backend passed → no transaction tools
                mcp = create_mcp_server(fs, git_backend=None)
            tool_names = set((await mcp.get_tools()).keys())
            assert "start_content_transaction" not in tool_names

    @pytest.mark.asyncio
    async def test_no_transaction_tools_when_plain_filesystem(self):
        """When git_backend is passed but filesystem is plain FileSystem, no txn tools."""
        with TemporaryDirectory() as tmpdir:
            from stash_mcp.git_backend import GitBackend
            from stash_mcp.mcp_server import create_mcp_server

            _init_repo(Path(tmpdir))
            fs = FileSystem(Path(tmpdir))
            git = GitBackend(Path(tmpdir))
            with patch("stash_mcp.mcp_server.Config.READ_ONLY", False):
                # filesystem is a plain FileSystem (not TransactionManager)
                mcp = create_mcp_server(fs, git_backend=git)
            tool_names = set((await mcp.get_tools()).keys())
            assert "start_content_transaction" not in tool_names


# ---------------------------------------------------------------------------
# get_transaction_status / list_content_transactions
# ---------------------------------------------------------------------------


class TestGetTransactionStatus:
    """Unit tests for TransactionManager.get_transaction_status()."""

    @pytest.mark.asyncio
    async def test_no_active_transaction(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            status = tm.get_transaction_status()
            assert status == {"has_active_transaction": False}

    @pytest.mark.asyncio
    async def test_no_active_transaction_with_session_id(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            status = tm.get_transaction_status("some-session")
            assert status == {"has_active_transaction": False}

    @pytest.mark.asyncio
    async def test_active_transaction_owned_by_caller(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            txn_id = await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            try:
                status = tm.get_transaction_status("session-1")
                assert status["has_active_transaction"] is True
                assert status["transaction_id"] == txn_id
                assert status["session_id"] == "session-1"
                assert status["owned_by_current_session"] is True
            finally:
                await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_active_transaction_owned_by_other_session(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            txn_id = await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            try:
                status = tm.get_transaction_status("session-2")
                assert status["has_active_transaction"] is True
                assert status["transaction_id"] == txn_id
                assert status["session_id"] == "session-1"
                assert status["owned_by_current_session"] is False
            finally:
                await tm.abort_transaction("session-1")

    @pytest.mark.asyncio
    async def test_no_owned_by_field_without_session_id(self):
        with TemporaryDirectory() as tmpdir:
            tm, _ = _make_tm(Path(tmpdir))
            await tm.start_transaction("session-1", timeout=30, lock_wait=5)
            try:
                status = tm.get_transaction_status()
                assert "owned_by_current_session" not in status
            finally:
                await tm.abort_transaction("session-1")


class TestListContentTransactionsTool:
    """Integration tests for the list_content_transactions MCP tool."""

    def _make_mcp(self, tmpdir: Path):
        from stash_mcp.git_backend import GitBackend
        from stash_mcp.mcp_server import create_mcp_server

        _init_repo(tmpdir)
        fs = FileSystem(tmpdir)
        git = GitBackend(tmpdir)
        tm = TransactionManager(fs, git)
        with (
            patch("stash_mcp.mcp_server.Config.READ_ONLY", False),
            patch("stash_mcp.mcp_server.Config.GIT_SYNC_ENABLED", False),
        ):
            mcp = create_mcp_server(tm, git_backend=git)
        return mcp, tm

    def _mock_context(self, session_obj=None):
        from fastmcp.server.context import Context, _current_context

        ctx = MagicMock(spec=Context)
        ctx.session = session_obj or MagicMock()
        ctx.session.send_resource_updated = AsyncMock()
        ctx.send_resource_list_changed = AsyncMock()
        token = _current_context.set(ctx)
        return ctx, token

    @pytest.mark.asyncio
    async def test_tool_registered(self):
        with TemporaryDirectory() as tmpdir:
            mcp, _ = self._make_mcp(Path(tmpdir))
            tool_names = set((await mcp.get_tools()).keys())
            assert "list_content_transactions" in tool_names

    @pytest.mark.asyncio
    async def test_returns_no_active_transaction(self):
        with TemporaryDirectory() as tmpdir:
            mcp, _ = self._make_mcp(Path(tmpdir))
            ctx, token = self._mock_context()
            try:
                tool = await mcp.get_tool("list_content_transactions")
                result = await tool.run({})
                text = str(result.content)
                assert "has_active_transaction" in text
                assert "false" in text.lower()
            finally:
                from fastmcp.server.context import _current_context
                _current_context.reset(token)

    @pytest.mark.asyncio
    async def test_returns_active_transaction_owned_by_caller(self):
        with TemporaryDirectory() as tmpdir:
            mcp, tm = self._make_mcp(Path(tmpdir))
            session_obj = MagicMock()
            ctx, token = self._mock_context(session_obj)
            try:
                start_tool = await mcp.get_tool("start_content_transaction")
                await start_tool.run({})

                list_tool = await mcp.get_tool("list_content_transactions")
                result = await list_tool.run({})
                text = str(result.content)
                assert "has_active_transaction" in text
                assert "true" in text.lower()
                assert "owned_by_current_session" in text
            finally:
                from fastmcp.server.context import _current_context
                _current_context.reset(token)
                if tm._active_session is not None:
                    await tm.abort_transaction(tm._active_session)

    @pytest.mark.asyncio
    async def test_not_registered_when_read_only(self):
        with TemporaryDirectory() as tmpdir:
            from stash_mcp.git_backend import GitBackend
            from stash_mcp.mcp_server import create_mcp_server

            _init_repo(Path(tmpdir))
            fs = FileSystem(Path(tmpdir))
            git = GitBackend(Path(tmpdir))
            with patch("stash_mcp.mcp_server.Config.READ_ONLY", True):
                mcp = create_mcp_server(fs, git_backend=git)
            tool_names = set((await mcp.get_tools()).keys())
            assert "list_content_transactions" not in tool_names


@pytest.mark.asyncio
async def test_private_files_are_visible_only_to_owner_and_abort_keeps_live_edits(tmp_path):
    tm, live = _make_tm(tmp_path)
    live.write_file("untracked.md", "outside the transaction")
    live.write_file("README.md", "local worktree edit")
    await tm.start_transaction("owner", 30, 1)
    with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
        assert tm.read_file("README.md") == "# Test\n"
        tm.move_file("README.md", "renamed.md")
        tm.write_bytes("asset.bin", b"draft")
        private_root = tm.content_dir
        assert private_root != live.content_dir
        assert tm.read_bytes("asset.bin") == b"draft"
        assert "renamed.md" in tm.list_all_files()
    for other in ("reader", None):
        with patch("stash_mcp.transactions._get_current_session_id", return_value=other):
            assert tm.content_dir == live.content_dir
            assert tm.read_file("README.md") == "local worktree edit"
            assert not tm.file_exists("asset.bin")
            with pytest.raises(TransactionError):
                tm.write_file("untitled.md", "wrong owner")
    await tm.abort_transaction("owner")
    assert not private_root.exists()
    assert live.read_file("README.md") == "local worktree edit"
    assert live.read_file("untracked.md") == "outside the transaction"
    assert not live.file_exists("renamed.md")


@pytest.mark.asyncio
async def test_conflict_retains_draft_and_does_not_emit_changes(tmp_path):
    tm, live = _make_tm(tmp_path)
    published = MagicMock()
    tm.set_publish_callback(published)
    await tm.start_transaction("owner", 30, 1)
    with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
        tm.write_file("README.md", "draft")
        live.write_file("README.md", "committed by someone else")
        tm.git.commit("External commit")
        with pytest.raises(TransactionError, match="draft is still open"):
            await tm.end_transaction("owner", "attempt")
        assert tm.read_file("README.md") == "draft"
    published.assert_not_called()
    await tm.abort_transaction("owner")
    assert live.read_file("README.md") == "committed by someone else"


@pytest.mark.asyncio
async def test_push_failure_and_delayed_retry_publish_only_once(tmp_path):
    tm, live = _make_tm(tmp_path)
    notify = AsyncMock()
    tm.set_publish_callback(notify)
    first = await tm.start_transaction("owner", 30, 1)
    with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
        tm.write_file("new.md", "published once")
    with patch.object(tm.git, "push_commit", side_effect=[RuntimeError("offline"), None]) as push:
        with pytest.raises(TransactionError, match="Published commit .* locally. Push failed"):
            await tm.end_transaction("owner", "commit", None, "origin", "main", first)
        assert live.read_file("new.md") == "published once"
        sha = await tm.end_transaction("owner", "retry", transaction_id=first)
        assert push.call_args_list[0] == push.call_args_list[1]
        assert push.call_args.args == ("origin", "main", sha)
    notify.assert_awaited_once()
    second = await tm.start_transaction("owner", 30, 1)
    with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
        tm.write_file("later.md", "still a draft")
    assert await tm.end_transaction("owner", "delayed retry", transaction_id=first) == sha
    with pytest.raises(TransactionError):
        await tm.abort_transaction("owner", transaction_id=first)
    assert tm.get_transaction_status("owner")["transaction_id"] == second
    assert not live.file_exists("later.md")
    await tm.abort_transaction("owner", second)


@pytest.mark.asyncio
async def test_cancelled_commit_keeps_exclusivity_and_joins_duplicate(tmp_path):
    import threading

    tm, live = _make_tm(tmp_path)
    await tm.start_transaction("owner", 30, 1)
    with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
        tm.write_file("new.md", "once")
    started, proceed = threading.Event(), threading.Event()
    publish = tm.git.publish_draft

    def slow_publish(*args):
        started.set()
        assert proceed.wait(5)
        return publish(*args)

    with patch.object(tm.git, "publish_draft", side_effect=slow_publish) as observed:
        caller = asyncio.create_task(tm.end_transaction("owner", "once"))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            with patch("stash_mcp.transactions._get_current_session_id", return_value="owner"):
                with pytest.raises(TransactionError):
                    tm.write_file("late.md", "must be rejected during publication")
            with pytest.raises(TransactionError, match="unavailable"):
                await tm.start_transaction("another", 30, .01)
            retry = asyncio.create_task(tm.end_transaction("owner", "duplicate"))
            await asyncio.sleep(0)
        finally:
            proceed.set()
        assert await retry == await tm.end_transaction("owner", "retry after publication")
        observed.assert_called_once()
    assert live.read_file("new.md") == "once"
    assert not live.file_exists("late.md")


@pytest.mark.asyncio
async def test_pull_and_shutdown_wait_for_inflight_worker(tmp_path):
    import threading

    tm, _ = _make_tm(tmp_path)
    started, proceed = threading.Event(), threading.Event()

    def slow_pull(*_args):
        started.set()
        assert proceed.wait(5)
        return "result"

    with patch.object(tm.git, "pull", side_effect=slow_pull):
        pulling = asyncio.create_task(tm.pull_if_idle("origin", "main", False))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            with pytest.raises(TransactionError, match="unavailable"):
                await tm.start_transaction("owner", 30, .01)
            pulling.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pulling
            closing = asyncio.create_task(tm.close())
            await asyncio.sleep(0)
            assert not closing.done()
        finally:
            proceed.set()
        await closing
        with pytest.raises(TransactionError, match="shutting down"):
            await tm.start_transaction("owner", 30, 1)


@pytest.mark.asyncio
async def test_close_only_removes_own_worktree(tmp_path):
    from stash_mcp.git_backend import GitBackend

    left, live = _make_tm(tmp_path)
    right = TransactionManager(live, GitBackend(tmp_path))
    await left.start_transaction("left", 30, 1)
    await right.start_transaction("right", 30, 1)
    try:
        with patch("stash_mcp.transactions._get_current_session_id", return_value="left"):
            left.write_file("left.md", "left")
            first = left.content_dir
        with patch("stash_mcp.transactions._get_current_session_id", return_value="right"):
            right.write_file("right.md", "right")
            second = right.content_dir
        assert await left.pull_if_idle("origin", "main", False) is None
        await left.close()
        assert not first.exists()
        assert (second / "right.md").read_text() == "right"
        assert not live.file_exists("left.md")
        assert not live.file_exists("right.md")
    finally:
        await right.close()
