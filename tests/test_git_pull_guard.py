"""Exercise the read fence with real pulls from local repositories."""

import json
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from stash_mcp.git_backend import GitBackend
from stash_mcp.publication_guard import PublicationBusyError
from tests.test_git_backend import _git_at, _init_repo


def commit(repo, name, text):
    (repo / name).write_text(text)
    _git_at(repo, "add", name)
    _git_at(repo, "commit", "-qm", "Update " + name)
    return _git_at(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    upstream, live = tmp_path / "upstream", tmp_path / "live"
    _init_repo(upstream)
    _git_at(upstream, "branch", "-M", "main")
    _git_at(tmp_path, "clone", "-q", str(upstream), str(live))
    _git_at(live, "config", "user.name", "Pull test")
    _git_at(live, "config", "user.email", "sync@example.com")
    return upstream, live


def test_unchanged_and_offline_polls_leave_reads_available(repos):
    upstream, live = repos
    git = GitBackend(live)
    guard = git.live_read_guard()
    epoch = guard.start_read()
    _git_at(upstream, "tag", "-a", "release", "-m", "Release")
    assert git.pull("origin", "main").success
    guard.finish_read(epoch)
    assert _git_at(live, "rev-parse", "release^{}") == _git_at(upstream, "rev-parse", "HEAD")
    assert not git.pull("unknown", "main").success
    guard.finish_read(epoch)
    _git_at(live, "update-ref", "-d", "refs/remotes/origin/main")
    assert git.pull("origin", "main").success
    assert _git_at(live, "rev-parse", "refs/remotes/origin/main") == _git_at(
        upstream, "rev-parse", "HEAD"
    )


def test_inflight_native_pull_fences_readers_in_linked_checkout(tmp_path, repos, monkeypatch):
    upstream, original = repos
    live = tmp_path / "linked"
    _git_at(original, "worktree", "add", "--detach", str(live))
    commit(upstream, "one", "new")
    commit(upstream, "two", "also new")
    publisher = GitBackend(live)
    reader = GitBackend(live).live_read_guard()
    other = GitBackend(original).live_read_guard()
    epoch = reader.start_read()
    other_epoch = other.start_read()
    reached_update, resume = threading.Event(), threading.Event()
    run = publisher._run_remote

    def pause(args, remote):
        if args[0] == "fetch":
            reader.finish_read(epoch)
        elif args[0] == "pull":
            reached_update.set()
            assert resume.wait(10)
        return run(args, remote)

    monkeypatch.setattr(publisher, "_run_remote", pause)
    with ThreadPoolExecutor() as workers:
        updating = workers.submit(publisher.pull, "origin", "main")
        try:
            assert reached_update.wait(10)
            with pytest.raises(PublicationBusyError):
                reader.start_read()
            other.finish_read(other_epoch)
        finally:
            resume.set()
        result = updating.result(timeout=10)
    assert result.success and set(result.added_files) == {"one", "two"}
    with pytest.raises(PublicationBusyError):
        reader.finish_read(epoch)
    assert reader.start_read() is not None
    assert (live / "two").read_text() == "also new"


def test_dirty_file_collision_is_recoverable_without_discarding_user_edits(repos):
    upstream, live = repos
    commit(upstream, "README.md", "upstream update")
    (live / "README.md").write_text("local draft")
    git = GitBackend(live)
    guard = git.live_read_guard()
    epoch = guard.start_read()
    assert not git.pull("origin", "main").success
    assert (live / "README.md").read_text() == "local draft"
    with pytest.raises(PublicationBusyError):
        guard.finish_read(epoch)
    assert guard.start_read() is not None
    git.check_publication_state()


def test_rebase_pull_keeps_original_upstream_fork_point(repos, tmp_path):
    upstream, _ = repos
    base = _git_at(upstream, "rev-parse", "HEAD")
    commit(upstream, "obsolete.md", "from abandoned upstream history")
    live = tmp_path / "rebase"
    _git_at(tmp_path, "clone", "-q", str(upstream), str(live))
    _git_at(live, "config", "user.name", "Pull test")
    _git_at(live, "config", "user.email", "sync@example.com")
    _git_at(live, "config", "pull.rebase", "true")
    commit(live, "local.md", "local change")
    _git_at(upstream, "switch", "-q", "-C", "main", base)
    commit(upstream, "current.md", "new upstream history")
    assert GitBackend(live).pull("origin", "main").success
    assert not (live / "obsolete.md").exists()
    assert (live / "current.md").exists() and (live / "local.md").exists()
    assert _git_at(live, "rev-list", "--count", "origin/main..HEAD") == "1"


@pytest.mark.parametrize("cause", ["merge", "autostash", "interrupted"])
def test_unresolved_or_interrupted_checkout_keeps_recovery_marker(repos, monkeypatch, cause):
    upstream, live = repos
    new = commit(upstream, "README.md", "upstream\n")
    git = GitBackend(live)
    admin = git._admin_dir()
    if cause == "merge":
        commit(live, "README.md", "conflicting commit\n")
        _git_at(live, "config", "pull.rebase", "false")
    if cause == "autostash":
        (live / "README.md").write_text("conflicting local edit\n")
        _git_at(live, "config", "merge.autostash", "true")
    if cause == "interrupted":
        run = git._run_remote

        def interrupted(args, remote):
            result = run(args, remote)
            if args[0] == "pull":
                assert result.returncode == 0
                raise OSError("worker interrupted after Git updated HEAD")
            return result

        monkeypatch.setattr(git, "_run_remote", interrupted)
        with pytest.raises(OSError):
            git.pull("origin", "main")
        assert _git_at(live, "rev-parse", "HEAD") == new
    else:
        result = git.pull("origin", "main")
        assert not result.success
        assert "needs recovery" in result.message
        assert _git_at(live, "ls-files", "-u")
    record = json.loads((admin / "stash-publication.json").read_text())
    assert record["operation"] == "pull" and record["revision"] == new
    replica = GitBackend(live)
    with pytest.raises(PublicationBusyError):
        replica.live_read_guard().start_read()
    with pytest.raises(RuntimeError, match="Interrupted Stash pull"):
        replica.check_publication_state()


@pytest.mark.parametrize("child", ["clean", "dirty", "skipped", "inactive"])
def test_recursive_pull_keeps_fence_until_children_are_current(
    tmp_path, repos, monkeypatch, child
):
    upstream, live = repos
    module = tmp_path / "module"
    _init_repo(module)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    _git_at(upstream, "submodule", "add", str(module), "sub")
    _git_at(upstream, "commit", "-qm", "Add submodule")
    assert GitBackend(live).pull("origin", "main").success
    _git_at(live, "submodule", "update", "--init", "--recursive")
    old = _git_at(live / "sub", "rev-parse", "HEAD")
    commit(module, "README.md", "second revision\n")
    _git_at(upstream / "sub", "pull", "--ff-only")
    _git_at(upstream, "add", "sub")
    _git_at(upstream, "commit", "-qm", "Update submodule pointer")
    git = GitBackend(live)
    if child == "inactive":
        _git_at(live, "config", "submodule.sub.active", "false")
    if child == "dirty":
        (live / "sub" / "README.md").write_text("local version\n")
    elif child == "skipped":
        run = git._run_remote

        def update_parent_only(args, remote):
            if args[0] == "pull":
                args = [a for a in args if a != "--recurse-submodules"]
            return run(args, remote)

        monkeypatch.setattr(git, "_run_remote", update_parent_only)
    result = git.pull("origin", "main", recursive=True)
    assert _git_at(live, "rev-parse", "HEAD") == _git_at(upstream, "rev-parse", "HEAD")
    if child in {"clean", "inactive"}:
        assert result.success
        expected = old if child == "inactive" else _git_at(module, "rev-parse", "HEAD")
        assert _git_at(live / "sub", "rev-parse", "HEAD") == expected
        assert git.live_read_guard().start_read() is not None
        return
    assert not result.success
    assert _git_at(live / "sub", "rev-parse", "HEAD") == old
    if child == "dirty":
        assert (live / "sub" / "README.md").read_text() == "local version\n"
    with pytest.raises(RuntimeError, match="Interrupted Stash pull"):
        git.check_publication_state()
    with pytest.raises(PublicationBusyError):
        git.live_read_guard().start_read()


def test_terminated_git_process_never_certifies_unchanged_checkout(repos, monkeypatch):
    upstream, live = repos
    commit(upstream, "added.md", "new")
    git = GitBackend(live)
    run = git._run_remote

    def stopped(args, remote):
        if args[0] == "pull":
            return subprocess.CompletedProcess(args, -signal.SIGTERM, "", "")
        return run(args, remote)

    monkeypatch.setattr(git, "_run_remote", stopped)
    assert not git.pull("origin", "main").success
    with pytest.raises(PublicationBusyError):
        git.live_read_guard().start_read()
