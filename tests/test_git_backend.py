"""Tests for GitBackend."""

import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from stash_mcp.git_backend import (
    ActivityEntry,
    BlameLine,
    ChangedFile,
    GitBackend,
    LogEntry,
    PullResult,
    _parse_author_string,
    _parse_blame_porcelain,
    _parse_pull_file_statuses,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _init_repo(path: Path, *, initial_commit: bool = True) -> None:
    """Initialise a git repo at *path*, optionally with an empty initial commit."""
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
    if initial_commit:
        (path / "README.md").write_text("# Test\n")
        subprocess.run(
            ["git", "-C", str(path), "add", "."],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(path), "commit", "-m", "Initial commit"],
            check=True,
            capture_output=True,
        )


# ---------------------------------------------------------------------------
# _parse_author_string
# ---------------------------------------------------------------------------


class TestParseAuthorString:
    def test_standard_format(self):
        name, email = _parse_author_string("Alice <alice@example.com>")
        assert name == "Alice"
        assert email == "alice@example.com"

    def test_name_with_spaces(self):
        name, email = _parse_author_string("stash-mcp <stash@local>")
        assert name == "stash-mcp"
        assert email == "stash@local"

    def test_no_angle_brackets_returns_full_string_as_name(self):
        name, email = _parse_author_string("noemail")
        assert name == "noemail"
        assert email == ""

    def test_strips_surrounding_whitespace(self):
        name, email = _parse_author_string("  Bot  <bot@host>  ")
        assert name == "Bot"
        assert email == "bot@host"


# ---------------------------------------------------------------------------
# _parse_blame_porcelain
# ---------------------------------------------------------------------------


SAMPLE_PORCELAIN = """\
0123456789abcdef0123456789abcdef01234567 1 1 1
author Alice
author-mail <alice@example.com>
author-time 1700000000
author-tz +0000
committer Alice
committer-mail <alice@example.com>
committer-time 1700000000
committer-tz +0000
summary Add greeting
filename hello.txt
\tHello, world!
0123456789abcdef0123456789abcdef01234567 2 2 1
\tAnother line
"""


class TestParseBlamePorcelain:
    def test_parses_two_lines(self):
        lines = _parse_blame_porcelain(SAMPLE_PORCELAIN)
        assert len(lines) == 2

    def test_first_line_fields(self):
        lines = _parse_blame_porcelain(SAMPLE_PORCELAIN)
        bl = lines[0]
        assert bl.line_number == 1
        assert bl.author == "Alice"
        assert bl.summary == "Add greeting"
        assert bl.content == "Hello, world!"
        assert isinstance(bl.timestamp, datetime)

    def test_second_line_reuses_cached_commit(self):
        lines = _parse_blame_porcelain(SAMPLE_PORCELAIN)
        # Both lines share the same commit hash
        assert lines[0].commit_hash == lines[1].commit_hash

    def test_empty_output(self):
        assert _parse_blame_porcelain("") == []


# ---------------------------------------------------------------------------
# _parse_pull_file_statuses
# ---------------------------------------------------------------------------


class TestParsePullFileStatuses:
    def test_added(self):
        added, modified, deleted = _parse_pull_file_statuses("A\tnew.txt\n")
        assert added == ["new.txt"]
        assert modified == []
        assert deleted == []

    def test_modified(self):
        added, modified, deleted = _parse_pull_file_statuses("M\told.txt\n")
        assert modified == ["old.txt"]

    def test_deleted(self):
        added, modified, deleted = _parse_pull_file_statuses("D\tgone.txt\n")
        assert deleted == ["gone.txt"]

    def test_mixed(self):
        diff_output = "A\tnew.txt\nM\texisting.txt\nD\tremoved.txt\n"
        added, modified, deleted = _parse_pull_file_statuses(diff_output)
        assert added == ["new.txt"]
        assert modified == ["existing.txt"]
        assert deleted == ["removed.txt"]

    def test_empty(self):
        added, modified, deleted = _parse_pull_file_statuses("")
        assert added == modified == deleted == []


# ---------------------------------------------------------------------------
# GitBackend.validate()
# ---------------------------------------------------------------------------


class TestGitBackendValidate:
    def test_non_git_dir_raises(self):
        with TemporaryDirectory() as tmpdir:
            backend = GitBackend(Path(tmpdir))
            with pytest.raises(RuntimeError, match="not a git repository"):
                backend.validate()

    def test_git_dir_passes(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            backend.validate()  # Should not raise

    def test_validate_sets_committer_identity_when_not_configured_locally(self):
        """validate() writes local user.name/user.email from author_default."""
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            # No local user.name/user.email
            backend = GitBackend(repo, author_default="Stash Bot <stash@example.com>")
            backend.validate()
            name = subprocess.check_output(
                ["git", "-C", str(repo), "config", "--local", "user.name"], text=True
            ).strip()
            email = subprocess.check_output(
                ["git", "-C", str(repo), "config", "--local", "user.email"], text=True
            ).strip()
            assert name == "Stash Bot"
            assert email == "stash@example.com"

    def test_validate_does_not_overwrite_existing_local_identity(self):
        """validate() leaves user.name/user.email alone when already set locally."""
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)  # sets user.name="Test User", user.email="test@example.com"
            backend = GitBackend(repo, author_default="Bot <bot@example.com>")
            backend.validate()
            name = subprocess.check_output(
                ["git", "-C", str(repo), "config", "--local", "user.name"], text=True
            ).strip()
            assert name == "Test User"  # unchanged


# ---------------------------------------------------------------------------
# GitBackend.validate_remote()
# ---------------------------------------------------------------------------


class TestGitBackendValidateRemote:
    def test_missing_remote_returns_false(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            assert backend.validate_remote("origin") is False

    def test_configured_remote_returns_true(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "https://example.com/repo.git"],
                check=True,
                capture_output=True,
            )
            backend = GitBackend(repo)
            assert backend.validate_remote("origin") is True


# ---------------------------------------------------------------------------
# GitBackend.log()
# ---------------------------------------------------------------------------


class TestGitBackendLog:
    def test_returns_initial_commit(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            entries = backend.log()
            assert len(entries) >= 1
            assert isinstance(entries[0], LogEntry)
            assert entries[0].message == "Initial commit"
            assert entries[0].author == "Test User"

    def test_max_count_respected(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            # Add a second commit
            (repo / "file.txt").write_text("content")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Second commit"],
                check=True,
                capture_output=True,
            )
            backend = GitBackend(repo)
            entries = backend.log(max_count=1)
            assert len(entries) == 1

    def test_path_filter(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            # Commit a specific file
            (repo / "specific.md").write_text("hello")
            subprocess.run(
                ["git", "-C", str(repo), "add", "specific.md"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add specific file"],
                check=True,
                capture_output=True,
            )
            backend = GitBackend(repo)
            entries = backend.log(path="specific.md")
            assert len(entries) == 1
            assert entries[0].message == "Add specific file"


# ---------------------------------------------------------------------------
# GitBackend.changed_files() / activity()
# ---------------------------------------------------------------------------


class TestGitBackendActivity:
    def test_changed_files_parses_added_modified_and_deleted(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "gone.txt").write_text("remove me")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add deleted fixture"],
                check=True,
                capture_output=True,
            )

            (repo / "README.md").write_text("# Updated\n")
            (repo / "added.txt").write_text("new")
            (repo / "gone.txt").unlink()
            subprocess.run(
                ["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Mixed changes"],
                check=True,
                capture_output=True,
            )

            files = GitBackend(repo).changed_files("HEAD")
            assert all(isinstance(file, ChangedFile) for file in files)
            assert {file.path: file.status for file in files} == {
                "README.md": "M",
                "added.txt": "A",
                "gone.txt": "D",
            }

    def test_changed_files_respects_path_scope(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "docs").mkdir()
            (repo / "other").mkdir()
            (repo / "docs" / "inside.md").write_text("inside")
            (repo / "other" / "outside.md").write_text("outside")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add scoped files"],
                check=True,
                capture_output=True,
            )

            files = GitBackend(repo).changed_files("HEAD", path="docs")
            assert [(file.status, file.path) for file in files] == [
                ("A", "docs/inside.md")
            ]

    def test_changed_files_parses_rename_and_copy_destinations(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "original.txt").write_text("rename-only content")
            (repo / "source.txt").write_text("copy-only content")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add move fixtures"],
                check=True,
                capture_output=True,
            )

            (repo / "original.txt").rename(repo / "renamed.txt")
            (repo / "copied.txt").write_bytes((repo / "source.txt").read_bytes())
            subprocess.run(
                ["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Rename and copy"],
                check=True,
                capture_output=True,
            )

            files = GitBackend(repo).changed_files("HEAD")
            status_by_path = {file.path: file.status for file in files}
            assert status_by_path["renamed.txt"] == "R"
            assert status_by_path["copied.txt"] == "C"

    @pytest.mark.parametrize("revision", ["--help", "--pretty=raw", "-p"])
    def test_changed_files_rejects_option_like_revisions(self, tmp_path, monkeypatch, revision):
        backend = GitBackend(tmp_path)

        def unexpected_run(*args, **kwargs):
            pytest.fail("Option-like revisions must be rejected before invoking Git")

        monkeypatch.setattr(backend, "_run", unexpected_run)
        assert backend.changed_files(revision) == []

    def test_changed_files_preserves_unusual_filename_exactly(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            unusual = (
                "docs/r\N{LATIN SMALL LETTER E WITH ACUTE}sum"
                "\N{LATIN SMALL LETTER E WITH ACUTE} ?#\n.md"
            )
            (repo / "docs").mkdir()
            (repo / unusual).write_text("exact path")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add unusual path"],
                check=True,
                capture_output=True,
            )

            assert GitBackend(repo).changed_files("HEAD") == [
                ChangedFile(path=unusual, status="A")
            ]

    def test_activity_batches_commits_and_changed_files_in_one_process(self, monkeypatch):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "new.txt").write_text("new")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add new file"],
                check=True,
                capture_output=True,
            )
            backend = GitBackend(repo)
            original_run = backend._run
            calls = []

            def counting_run(args, *run_args, **run_kwargs):
                calls.append(args)
                return original_run(args, *run_args, **run_kwargs)

            monkeypatch.setattr(backend, "_run", counting_run)
            activities = backend.activity(max_count=2)

            assert len(calls) == 1
            assert "--skip=0" in calls[0]
            assert len(activities) == 2
            assert isinstance(activities[0], ActivityEntry)
            assert activities[0].entry.message == "Add new file"
            assert activities[0].changed_files == [ChangedFile("new.txt", "A")]

    def test_history_paths_are_treated_as_literal_pathspecs(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "literal?.md").write_text("question mark")
            (repo / "literalX.md").write_text("wildcard match")
            subprocess.run(
                ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add literal paths"],
                check=True,
                capture_output=True,
            )
            commit_hash = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()
            backend = GitBackend(repo)

            assert backend.changed_files(commit_hash, "literal?.md") == [
                ChangedFile("literal?.md", "A")
            ]
            activities = backend.activity("literal?.md")
            assert activities[0].changed_files == [ChangedFile("literal?.md", "A")]
            patch = backend.revision_diff("literal?.md", commit_hash)
            assert "literal?.md" in patch
            assert "literalX.md" not in patch


# ---------------------------------------------------------------------------
# GitBackend.blame()
# ---------------------------------------------------------------------------


class TestGitBackendBlame:
    def test_blame_returns_lines(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            blame = backend.blame("README.md")
            assert len(blame) >= 1
            assert isinstance(blame[0], BlameLine)
            assert blame[0].author == "Test User"

    def test_blame_line_range(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "multi.txt").write_text("line1\nline2\nline3\n")
            subprocess.run(
                ["git", "-C", str(repo), "add", "multi.txt"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Add multi-line file"],
                check=True,
                capture_output=True,
            )
            backend = GitBackend(repo)
            blame = backend.blame("multi.txt", start_line=1, end_line=2)
            assert len(blame) == 2

    def test_blame_nonexistent_file_returns_empty(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            blame = backend.blame("nonexistent.txt")
            assert blame == []


# ---------------------------------------------------------------------------
# GitBackend.diff()
# ---------------------------------------------------------------------------


class TestGitBackendDiff:
    def test_diff_single_commit_returns_empty_or_error(self):
        """With only one commit HEAD~1 doesn't exist — diff returns an error string."""
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            backend = GitBackend(repo)
            result = backend.diff("README.md")
            # Either empty diff or error message — either is acceptable
            assert isinstance(result, str)

    def test_diff_with_explicit_ref(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            # Second commit modifying README
            (repo / "README.md").write_text("# Updated\n")
            subprocess.run(
                ["git", "-C", str(repo), "add", "README.md"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "Update README"],
                check=True,
                capture_output=True,
            )
            head1 = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD~1"], text=True
            ).strip()
            backend = GitBackend(repo)
            result = backend.diff("README.md", ref=head1)
            assert "README.md" in result or "diff" in result.lower() or result == ""

    def test_revision_diff_compares_commit_with_its_parent(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            (repo / "README.md").write_text("# Updated\n")
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-am", "Update README"],
                check=True,
                capture_output=True,
            )
            commit_hash = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()

            result = GitBackend(repo).revision_diff("README.md", commit_hash)

            assert "-# Test" in result
            assert "+# Updated" in result

    def test_revision_diff_rejects_non_hash_revision(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            _init_repo(repo)
            assert GitBackend(repo).revision_diff("README.md", "--stat") == (
                "diff unavailable"
            )


# ---------------------------------------------------------------------------
# Network credentials and migration
# ---------------------------------------------------------------------------


def _legacy_helper(repo, git_dir, token):
    helper = git_dir / "stash-credential-helper.sh"
    helper.write_text(
        "#!/bin/sh\necho username=x-access-token\necho password=" + shlex.quote(token) + "\n"
    )
    helper.chmod(0o700)
    subprocess.run(
        ["git", "config", "--add", "credential.helper", str(helper)], cwd=repo, check=True,
    )
    return helper


def test_remove_only_managed_credentials_on_restart(tmp_path):
    _init_repo(tmp_path)
    subprocess.run(["git", "config", "credential.helper", "cache"], cwd=tmp_path, check=True)
    helper = _legacy_helper(tmp_path, tmp_path / ".git", "old'test$value")
    # The token need not still be configured to remove its old copy.
    GitBackend(tmp_path)
    GitBackend(tmp_path)
    assert not helper.exists()
    assert subprocess.check_output(
        ["git", "config", "--local", "--get-all", "credential.helper"], cwd=tmp_path, text=True,
    ).splitlines() == ["cache"]


def test_migration_preserves_user_helper(tmp_path):
    _init_repo(tmp_path)
    helper = tmp_path / ".git" / "stash-credential-helper.sh"
    helper.write_text("#!/bin/sh\nexit 0\n")
    subprocess.run(["git", "config", "credential.helper", str(helper)], cwd=tmp_path, check=True)
    backend = GitBackend(tmp_path)
    assert not backend._disable_helpers
    assert helper.exists()
    assert subprocess.check_output(
        ["git", "config", "credential.helper"], cwd=tmp_path, text=True,
    ).strip() == str(helper)


@pytest.mark.parametrize("kind", ["nested", "worktree", "read_only"])
def test_unowned_or_readonly_legacy_helper_is_never_invoked(tmp_path, monkeypatch, kind):
    repo = tmp_path / "repo"
    _init_repo(repo)
    helper = _legacy_helper(repo, repo / ".git", "legacy-fake-token")
    if kind == "nested":
        content = repo / "docs"
        content.mkdir()
    elif kind == "worktree":
        content = tmp_path / "worktree"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(content)], cwd=repo, check=True,
            capture_output=True,
        )
    else:
        content = repo
        original = Path.unlink
        def readonly_unlink(self, **kwargs):
            if self == helper:
                raise PermissionError("read-only volume")
            return original(self, **kwargs)
        monkeypatch.setattr(Path, "unlink", readonly_unlink)
    backend = GitBackend(content)
    assert helper.is_file()
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_ASKPASS", "false")
    real_run = subprocess.run
    url = "https://git.example/team/content.git"

    def probe(args, **kwargs):
        if "push" in args:
            prefix = args[:args.index("push")]
            fill = real_run([*prefix, "credential", "fill"], input=f"url={url}\n\n", **kwargs)
            assert fill.returncode != 0
            assert "legacy-fake-token" not in fill.stdout
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", probe)
    backend.push(url, "main")


def test_network_operations_use_git_url_scoping_and_never_persist_tokens(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    origin = "https://git.example/team/content.git"
    other = "https://git.example/team/other.git"
    token = "test-only'\"$()&!"
    real_run = subprocess.run
    real_run(["git", "remote", "add", "origin", origin], cwd=repo, check=True)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_ASKPASS", "false")
    # An existing credential store must never receive the managed token.
    store = tmp_path / "credentials"
    real_run(["git", "config", "credential.helper", f"store --file={store}"], cwd=repo, check=True)
    observed = []

    def network_probe(args, **kwargs):
        assert all(token not in arg for arg in args)
        op = next((arg for arg in args if arg in ("clone", "fetch", "push")), None)
        if op is None:
            return real_run(args, **kwargs)
        observed.append(op)
        prefix = args[:args.index(op)]
        for url in (origin, other, origin + "/nested.git", "https://other.example/team/content.git"):
            fill = real_run(
                [*prefix, "credential", "fill"],
                input=f"url={url}\n\n", **kwargs,
            )
            assert (f"password={token}" in fill.stdout) == (url == origin)
        approve = real_run(
            [*prefix, "credential", "approve"],
            input=f"url={origin}\nusername=x-access-token\npassword={token}\n\n", **kwargs,
        )
        assert approve.returncode == 0
        assert not store.exists()
        return subprocess.CompletedProcess(args, 1, "", "authentication failure: " + token)

    monkeypatch.setattr(subprocess, "run", network_probe)
    backend = GitBackend(repo, sync_token=token)
    with pytest.raises(RuntimeError, match="clone authentication") as err:
        GitBackend.clone(origin, tmp_path / "cloned", token=token)
    assert token not in str(err.value)
    assert token not in backend.pull("origin", "main").message
    with pytest.raises(RuntimeError, match="git push failed") as err:
        backend.push("origin", "main")
    assert token not in str(err.value)
    assert observed == ["clone", "fetch", "push"]
    assert not (repo / ".git" / "stash-credential-helper.sh").exists()


def test_fallback_token_is_not_sent_to_changed_remote(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    origin = "https://git.example/initial/repo.git"
    subprocess.run(
        ["git", "remote", "add", "origin", "https://another.example/repo.git"],
        cwd=tmp_path, check=True,
    )
    monkeypatch.setenv("STASH_GIT_CLONE_TOKEN", "fake-clone-only-token")
    monkeypatch.setenv("STASH_GIT_SYNC_TOKEN", "unused-fake-token")
    backend = GitBackend(tmp_path, sync_token="fake-clone-only-token", credential_url=origin)
    real_run = subprocess.run
    def run(args, **kwargs):
        if "push" in args:
            assert "STASH_GIT_OPERATION_TOKEN" not in kwargs["env"]
            assert "STASH_GIT_CLONE_TOKEN" not in kwargs["env"]
            assert "STASH_GIT_SYNC_TOKEN" not in kwargs["env"]
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    backend.push("origin", "main")


def test_reject_userinfo_without_logging_credentials(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    url = "https://user:fake-private-value@git.example/repo.git"
    subprocess.run(["git", "remote", "add", "origin", url], cwd=tmp_path, check=True)
    backend = GitBackend(tmp_path, sync_token="separate-fake-token")
    real_run = subprocess.run
    def run(args, **kwargs):
        assert all("fake-private-value" not in arg for arg in args)
        return real_run(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="clean HTTP") as err:
        backend.push("origin", "main")
    assert "fake-private-value" not in str(err.value)
    with pytest.raises(RuntimeError, match="clean HTTP") as err:
        GitBackend.clone(url, tmp_path / "clone")
    assert "fake-private-value" not in str(err.value)


# ---------------------------------------------------------------------------
# PullResult dataclass
# ---------------------------------------------------------------------------


class TestPullResult:
    def test_defaults(self):
        r = PullResult(success=True)
        assert r.changed_files == []
        assert r.added_files == []
        assert r.modified_files == []
        assert r.deleted_files == []
        assert r.message == ""


# ---------------------------------------------------------------------------
# GitBackend.clone()
# ---------------------------------------------------------------------------


def _init_bare_repo(path: Path) -> None:
    """Create a bare git repo at *path* with a single commit on ``main``."""
    subprocess.run(["git", "init", "--bare", str(path)], check=True, capture_output=True)

    # Create a temporary working tree to populate the bare repo
    with TemporaryDirectory() as tmpwork:
        work = Path(tmpwork)
        subprocess.run(["git", "clone", str(path), str(work)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "test@example.com"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "config", "user.name", "Test User"],
            check=True, capture_output=True,
        )
        (work / "README.md").write_text("# Test Repo\n")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "commit", "-m", "Initial commit"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "push", "origin", "HEAD:main"],
            check=True, capture_output=True,
        )


class TestGitBackendClone:
    def test_clone_into_nonexistent_dir(self):
        with TemporaryDirectory() as tmpdir:
            bare = Path(tmpdir) / "origin.git"
            target = Path(tmpdir) / "cloned"
            _init_bare_repo(bare)
            backend = GitBackend.clone(url=str(bare), target_dir=target, branch="main")
            assert target.exists()
            assert (target / ".git").exists()
            assert (target / "README.md").exists()
            assert isinstance(backend, GitBackend)
            assert backend.content_dir == target

    def test_clone_into_empty_existing_dir(self):
        with TemporaryDirectory() as tmpdir:
            bare = Path(tmpdir) / "origin.git"
            target = Path(tmpdir) / "cloned"
            target.mkdir()
            _init_bare_repo(bare)
            backend = GitBackend.clone(url=str(bare), target_dir=target, branch="main")
            assert (target / "README.md").exists()
            assert isinstance(backend, GitBackend)

    def test_clone_log_has_initial_commit(self):
        with TemporaryDirectory() as tmpdir:
            bare = Path(tmpdir) / "origin.git"
            target = Path(tmpdir) / "cloned"
            _init_bare_repo(bare)
            backend = GitBackend.clone(url=str(bare), target_dir=target, branch="main")
            entries = backend.log()
            assert any(e.message == "Initial commit" for e in entries)

    def test_clone_bad_url_raises_runtime_error(self):
        with TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "cloned"
            with pytest.raises(RuntimeError, match="Git clone failed"):
                GitBackend.clone(
                    url=str(Path(tmpdir) / "missing.git"),
                    target_dir=target,
                    branch="main",
                )

    def test_proxy_error_does_not_request_new_credentials(self, tmp_path, monkeypatch):
        def blocked_clone(args, **kwargs):
            return subprocess.CompletedProcess(args, 128, "", "CONNECT tunnel failed, response 403")

        monkeypatch.setattr(subprocess, "run", blocked_clone)
        with pytest.raises(RuntimeError, match="network proxy") as err:
            GitBackend.clone("https://git.example/repo.git", tmp_path / "cloned")
        assert "TOKEN" not in str(err.value)

    def test_clone_with_token_keeps_clean_remote_url(self):
        """After clone, origin remote URL must NOT contain the token."""
        with TemporaryDirectory() as tmpdir:
            bare = Path(tmpdir) / "origin.git"
            target = Path(tmpdir) / "cloned"
            _init_bare_repo(bare)
            GitBackend.clone(
                url=str(bare), target_dir=target, branch="main", token="secret-pat"
            )
            remote_url = subprocess.check_output(
                ["git", "remote", "get-url", "origin"], cwd=target, text=True
            ).strip()
            assert "secret-pat" not in remote_url
            assert str(bare) in remote_url

# ---------------------------------------------------------------------------
# _maybe_clone_repo() helper (tested via main.py import)
# ---------------------------------------------------------------------------


class TestMaybeCloneRepo:
    """Tests for the _maybe_clone_repo startup helper."""

    def test_no_clone_url_is_noop(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        from stash_mcp.main import _maybe_clone_repo

        _maybe_clone_repo()  # Should not raise

    def test_clone_url_clones_repo(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        app_main._maybe_clone_repo()

        assert target.exists()
        assert (target / ".git").exists()
        assert cfg.Config.GIT_TRACKING is True

    def test_already_cloned_skips(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        # First clone
        app_main._maybe_clone_repo()
        assert (target / ".git").exists()

        # Reset tracking flag so we can confirm second call doesn't fail
        monkeypatch.setattr(cfg.Config, "GIT_TRACKING", False)
        # Second call should skip gracefully
        app_main._maybe_clone_repo()
        # GIT_TRACKING stays False (wasn't re-enabled since we skipped)
        assert cfg.Config.GIT_TRACKING is False

    def test_non_empty_non_git_dir_raises_system_exit(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        target = tmp_path / "content"
        target.mkdir()
        (target / "some_file.txt").write_text("user data")

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", "https://example.com/repo.git")
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        with pytest.raises(SystemExit):
            app_main._maybe_clone_repo()


class TestMaybeCloneRepoSyncURL:
    """Tests for _maybe_clone_repo when STASH_GIT_SYNC_URL is used."""

    def test_sync_url_clones_into_empty_dir(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_REMOTE", "origin")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        app_main._maybe_clone_repo()

        assert target.exists()
        assert (target / ".git").exists()
        assert cfg.Config.GIT_TRACKING is True

    def test_sync_url_no_clone_url_is_noop_when_both_none(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", None)
        from stash_mcp.main import _maybe_clone_repo

        _maybe_clone_repo()  # Should not raise

    def test_sync_url_renames_remote_when_not_origin(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_REMOTE", "upstream")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        app_main._maybe_clone_repo()

        assert (target / ".git").exists()
        # Remote should be named "upstream", not "origin"
        remote_url = subprocess.check_output(
            ["git", "remote", "get-url", "upstream"], cwd=target, text=True
        ).strip()
        assert str(bare) in remote_url
        # "origin" should no longer exist
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"], cwd=target, capture_output=True
        )
        assert result.returncode != 0

    def test_sync_url_skips_clone_when_git_dir_exists(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        # Pre-clone so the .git dir already exists
        GitBackend.clone(url=str(bare), target_dir=target, branch="main")

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_REMOTE", "origin")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)
        monkeypatch.setattr(cfg.Config, "GIT_TRACKING", False)

        app_main._maybe_clone_repo()

        # Should have auto-enabled GIT_TRACKING even though clone was skipped
        assert cfg.Config.GIT_TRACKING is True

    def test_sync_url_non_empty_non_git_dir_raises_system_exit(self, tmp_path, monkeypatch):
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        target = tmp_path / "content"
        target.mkdir()
        (target / "some_file.txt").write_text("user data")

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", "https://example.com/repo.git")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_REMOTE", "origin")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        with pytest.raises(SystemExit):
            app_main._maybe_clone_repo()

    def test_git_clone_url_takes_precedence_over_sync_url(self, tmp_path, monkeypatch):
        """STASH_GIT_CLONE_URL takes priority when both are set."""
        import stash_mcp.config as cfg
        import stash_mcp.main as app_main

        bare = tmp_path / "origin.git"
        target = tmp_path / "content"
        _init_bare_repo(bare)

        monkeypatch.setattr(cfg.Config, "GIT_CLONE_URL", str(bare))
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_CLONE_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_URL", "https://should-not-be-used.example.com/repo.git")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_BRANCH", "main")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_TOKEN", None)
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_REMOTE", "origin")
        monkeypatch.setattr(cfg.Config, "GIT_SYNC_RECURSIVE", False)
        monkeypatch.setattr(cfg.Config, "CONTENT_DIR", target)

        app_main._maybe_clone_repo()

        assert (target / ".git").exists()
        assert cfg.Config.GIT_TRACKING is True
        # Remote URL should be the bare repo, not the unused sync URL
        remote_url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"], cwd=target, text=True
        ).strip()
        assert str(bare) in remote_url


def _git_at(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def test_private_checkout_and_publication_preserve_unrelated_work(tmp_path):
    _init_repo(tmp_path)
    for name in ("stage", "dirty", "remove"):
        (tmp_path / name).write_text("v1")
    _git_at(tmp_path, "add", "-A")
    _git_at(tmp_path, "commit", "-qm", "more content")
    (tmp_path / "stage").write_text("index")
    _git_at(tmp_path, "add", "stage")
    (tmp_path / "stage").write_text("working copy")
    (tmp_path / "dirty").write_text("unstaged")
    (tmp_path / "local").write_text("untracked")
    git = GitBackend(tmp_path)
    draft = git.create_draft()
    try:
        assert not draft.path.is_relative_to(tmp_path)
        private_admin = Path(_git_at(draft.path, "rev-parse", "--absolute-git-dir"))
        assert not private_admin.is_relative_to(tmp_path)
        assert _git_at(draft.path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        assert (draft.path / "stage").read_text() == "v1"
        assert not (draft.path / "local").exists()
        (draft.path / "README.md").write_text("published")
        (draft.path / "remove").unlink()
        (draft.path / "name\nwith newline").write_bytes(b"\x00\xfe")
        assert (tmp_path / "README.md").read_text() != "published"
        revision, changes = git.publish_draft(draft, "edit", "Other Author <author@example.org>")
        assert revision == _git_at(tmp_path, "rev-parse", "HEAD")
        assert draft.base == _git_at(tmp_path, "rev-parse", "HEAD^")
        author = _git_at(tmp_path, "log", "-1", "--format=%an <%ae>")
        assert author == "Other Author <author@example.org>"
        assert {(c.path, c.status) for c in changes} == {
            ("README.md", "M"), ("remove", "D"), ("name\nwith newline", "A"),
        }
        assert (tmp_path / "README.md").read_text() == "published"
        assert (tmp_path / "name\nwith newline").read_bytes() == b"\x00\xfe"
        assert not (tmp_path / "remove").exists()
        assert _git_at(tmp_path, "show", ":stage") == "index"
        assert (tmp_path / "stage").read_text() == "working copy"
        assert (tmp_path / "dirty").read_text() == "unstaged"
        assert (tmp_path / "local").read_text() == "untracked"
        assert _git_at(tmp_path, "show", "HEAD:stage") == "v1"
    finally:
        git.discard_draft(draft)
        git.discard_draft(draft)
    assert not draft.path.exists()


@pytest.mark.parametrize("kind", ["unstaged", "staged", "untracked", "ignored", "ancestor"])
def test_draft_rejects_dirty_paths_and_can_be_retried(tmp_path, kind):
    _init_repo(tmp_path)
    git = GitBackend(tmp_path)
    draft = git.create_draft()
    try:
        target = "README.md" if kind in {"staged", "unstaged"} else "new"
        if kind == "ignored":
            (tmp_path / ".git" / "info" / "exclude").write_text("new\n")
        if kind == "ancestor":
            target = "dir/file"
            (draft.path / "dir").mkdir()
            obstacle = tmp_path / "dir"
        else:
            obstacle = tmp_path / target
        (draft.path / target).write_text("transaction value")
        obstacle.write_text("another writer")
        if kind == "staged":
            _git_at(tmp_path, "add", target)
        with pytest.raises(RuntimeError):
            git.publish_draft(draft, "first attempt")
        assert _git_at(tmp_path, "rev-parse", "HEAD") == draft.base
        assert obstacle.read_text() == "another writer"
        assert (draft.path / target).read_text() == "transaction value"
        if kind in {"staged", "unstaged"}:
            _git_at(tmp_path, "restore", "--staged", "--worktree", target)
        else:
            obstacle.unlink()
        revision, _ = git.publish_draft(draft, "retry")
        assert revision == _git_at(tmp_path, "rev-parse", "HEAD")
        assert (tmp_path / target).read_text() == "transaction value"
    finally:
        git.discard_draft(draft)


def test_noop_and_stale_draft_leave_live_state_untouched(tmp_path):
    _init_repo(tmp_path)
    git = GitBackend(tmp_path)
    draft = git.create_draft()
    try:
        assert git.publish_draft(draft, "noop") == (draft.base, [])
        (draft.path / "private").write_text("draft")
        _git_at(tmp_path, "switch", "-qc", "another-branch")
        with pytest.raises(RuntimeError, match="changed"):
            git.publish_draft(draft, "wrong branch")
        _git_at(tmp_path, "switch", "-q", "-")
        _git_at(tmp_path, "commit", "--allow-empty", "-qm", "new revision")
        with pytest.raises(RuntimeError, match="changed"):
            git.publish_draft(draft, "different HEAD")
        assert not (tmp_path / "private").exists()
    finally:
        git.discard_draft(draft)


def test_transaction_root_and_initial_revision_are_checked(tmp_path):
    _init_repo(tmp_path, initial_commit=False)
    nested = tmp_path / "docs"
    nested.mkdir()
    with pytest.raises(RuntimeError, match="root of a Git working tree"):
        GitBackend(nested).create_draft()
    with pytest.raises(RuntimeError, match="initial Git commit"):
        GitBackend(tmp_path).create_draft()


def test_push_exact_revision_after_live_branch_advances(tmp_path):
    repo = tmp_path / "live"
    remote = tmp_path / "remote.git"
    _init_repo(repo)
    _git_at(tmp_path, "init", "--bare", str(remote))
    _git_at(repo, "remote", "add", "origin", str(remote))
    git = GitBackend(repo)
    published = _git_at(repo, "rev-parse", "HEAD")
    _git_at(repo, "commit", "--allow-empty", "-qm", "later")
    git.push_commit("origin", "main", published)
    git.push_commit("origin", "main", published)
    assert _git_at(remote, "rev-parse", "refs/heads/main") == published


def test_interrupted_checkout_blocks_writers_and_keeps_recovery_information(tmp_path, monkeypatch):
    import json

    import stash_mcp.git_backend as backend_module

    _init_repo(tmp_path)
    git = GitBackend(tmp_path)
    draft = git.create_draft()
    (draft.path / "private-note").write_text("requested change")
    real = backend_module._local_git

    def fail_after_checkout(directory, *args):
        result = real(directory, *args)
        if args[:3] == ("read-tree", "-m", "-u"):
            raise RuntimeError("interrupted after updating the real index")
        return result

    try:
        monkeypatch.setattr(backend_module, "_local_git", fail_after_checkout)
        with pytest.raises(RuntimeError, match="publication interrupted"):
            git.publish_draft(draft, "note")
        journal = tmp_path / ".git" / "stash-publication.json"
        record = json.loads(journal.read_text())
        assert record["base"] == _git_at(tmp_path, "rev-parse", "HEAD")
        assert _git_at(tmp_path, "show", record["revision"] + ":private-note") == "requested change"
        with pytest.raises(RuntimeError, match="Interrupted Stash publication"):
            git.validate()
        with pytest.raises(RuntimeError, match="Interrupted Stash publication"):
            git.create_draft()
        # Model the operator confirming the checkout/index and completing the
        # pending compare-and-swap, or a crash after the ref was committed.
        _git_at(tmp_path, "update-ref", "HEAD", record["revision"], record["base"])
        git.validate()
        assert not journal.exists()
        assert _git_at(tmp_path, "status", "--porcelain") == ""
    finally:
        git.discard_draft(draft)


def test_competing_drafts_conflict_across_backends(tmp_path):
    from filelock import Timeout

    _init_repo(tmp_path)
    first = GitBackend(tmp_path)
    second = GitBackend(tmp_path)
    with first.publication_lock():
        with pytest.raises(Timeout):
            second.publication_lock().acquire(timeout=0)
        child = subprocess.run(
            [sys.executable, "-c", (
                "from filelock import FileLock, Timeout\n"
                "import sys\n"
                "try: FileLock(sys.argv[1]).acquire(timeout=0)\n"
                "except Timeout: sys.exit(0)\n"
                "sys.exit(1)\n"
            ), str(second.publication_lock().lock_file)],
            capture_output=True,
        )
        assert child.returncode == 0
    a = first.create_draft()
    b = second.create_draft()
    try:
        (a.path / "first").write_text("one")
        (b.path / "second").write_text("two")
        first.publish_draft(a, "first")
        with pytest.raises(RuntimeError, match="HEAD or branch changed"):
            second.publish_draft(b, "second")
        assert (tmp_path / "first").is_file()
        assert not (tmp_path / "second").exists()
        assert (b.path / "second").read_text() == "two"
    finally:
        first.discard_draft(a)
        second.discard_draft(b)


def test_git_reads_treat_paths_literally_and_require_commit_for_diff(tmp_path):
    _init_repo(tmp_path)
    for path in ("[notes].md", "s.md", "-guide.md"):
        (tmp_path / path).write_text(path + "\n")
        _git_at(tmp_path, "--literal-pathspecs", "add", "--", path)
        _git_at(tmp_path, "commit", "-qm", f"created {path}")
    git = GitBackend(tmp_path)
    assert [entry.message for entry in git.log("[notes].md")] == ["created [notes].md"]
    assert [line.content for line in git.blame("-guide.md")] == ["-guide.md"]
    (tmp_path / "[notes].md").write_text("updated notes\n")
    (tmp_path / "s.md").write_text("updated other\n")
    assert "+updated notes" in git.diff("[notes].md", "HEAD")
    assert "+updated other" not in git.diff("[notes].md", "HEAD")
    assert "diff unavailable" in git.diff("[notes].md", "--stat")
    assert "+updated notes" not in git.diff("[notes].md", "HEAD:README.md")
