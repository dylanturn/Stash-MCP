"""Git backend for Stash-MCP: blame, log, diff, and periodic pull operations."""

import json
import logging
import os
import re
import shlex
import stat
import subprocess
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from filelock import FileLock

from .filesystem import FileSystem

logger = logging.getLogger(__name__)


@dataclass
class BlameLine:
    """Blame information for a single file line."""

    line_number: int
    commit_hash: str
    author: str
    timestamp: datetime
    summary: str
    content: str


@dataclass
class LogEntry:
    """A single git log entry."""

    commit_hash: str
    author: str
    timestamp: datetime
    message: str


@dataclass
class ChangedFile:
    """A file touched by a commit."""

    path: str
    status: str


@dataclass(frozen=True)
class GitDraft:
    """An owner-only clone and detached checkout of one live revision."""

    path: Path
    live_root: Path
    base: str
    branch: str
    temporary: tempfile.TemporaryDirectory


@dataclass
class ActivityEntry:
    """A git log entry together with the files changed by that commit."""

    entry: LogEntry
    changed_files: list[ChangedFile] = field(default_factory=list)


@dataclass
class PullResult:
    """Result of a git pull operation."""

    success: bool
    changed_files: list[str] = field(default_factory=list)
    added_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)
    message: str = ""


def _parse_blame_porcelain(output: str) -> list[BlameLine]:
    """Parse ``git blame --porcelain`` output into BlameLine objects."""
    lines: list[BlameLine] = []
    commits: dict[str, dict] = {}  # commit hash → metadata accumulated so far

    current_hash: str | None = None
    current_meta: dict = {}
    line_number: int = 0

    for raw_line in output.splitlines():
        if raw_line.startswith("\t"):
            # Tab-prefixed lines are the actual file content — this closes the entry
            if current_hash is not None:
                content = raw_line[1:]
                commits[current_hash] = dict(current_meta)
                lines.append(
                    BlameLine(
                        line_number=line_number,
                        commit_hash=current_hash,
                        author=current_meta.get("author", ""),
                        timestamp=current_meta.get(
                            "timestamp", datetime.now(UTC)
                        ),
                        summary=current_meta.get("summary", ""),
                        content=content,
                    )
                )
        else:
            # Try to detect the header line: "<40-hex-hash> <orig> <final> [<n>]"
            parts = raw_line.split()
            if (
                len(parts) >= 3
                and len(parts[0]) == 40
                and all(c in "0123456789abcdef" for c in parts[0])
            ):
                current_hash = parts[0]
                try:
                    line_number = int(parts[2])
                except (IndexError, ValueError):
                    line_number = 0
                # Reuse cached metadata if we've seen this commit before
                if current_hash in commits:
                    current_meta = dict(commits[current_hash])
                else:
                    current_meta = {}
            elif current_hash is not None:
                # Metadata lines for the current commit
                if raw_line.startswith("author ") and not raw_line.startswith("author-"):
                    current_meta["author"] = raw_line[7:]
                elif raw_line.startswith("author-time "):
                    try:
                        ts = int(raw_line[12:])
                        current_meta["timestamp"] = datetime.fromtimestamp(
                            ts, tz=UTC
                        )
                    except ValueError:
                        current_meta["timestamp"] = datetime.now(UTC)
                elif raw_line.startswith("summary "):
                    current_meta["summary"] = raw_line[8:]

    return lines


def _parse_pull_file_statuses(
    git_diff_output: str,
) -> tuple[list[str], list[str], list[str]]:
    """Parse ``git diff --name-status`` output into added/modified/deleted lists."""
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []

    for line in git_diff_output.strip().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) < 2:
            continue
        status, path = parts[0].strip(), parts[1].strip()
        if status.startswith("A"):
            added.append(path)
        elif status.startswith("D"):
            deleted.append(path)
        elif status.startswith("M") or status.startswith("R") or status.startswith("C"):
            modified.append(path)

    return added, modified, deleted


_NAME_STATUS_RE = re.compile(r"^[ACDMRTUXB][0-9]*$")
_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_ACTIVITY_RECORD_SEPARATOR = "\x1e"


def _parse_name_status_tokens(
    tokens: list[str], start: int = 0
) -> tuple[list[ChangedFile], int]:
    """Parse NUL-delimited ``--name-status`` tokens.

    Rename and copy records contain both the source and destination path.  The
    destination is the path users can open in the current tree, so it is the
    one exposed through :class:`ChangedFile`.
    """
    files: list[ChangedFile] = []
    index = start
    while index < len(tokens):
        raw_status = tokens[index]
        status = raw_status.lstrip("\n")
        if status.startswith(_ACTIVITY_RECORD_SEPARATOR):
            break
        if not status:
            index += 1
            continue
        if not _NAME_STATUS_RE.fullmatch(status):
            index += 1
            continue

        path_count = 2 if status[0] in {"R", "C"} else 1
        if index + path_count >= len(tokens):
            break
        paths = tokens[index + 1 : index + 1 + path_count]
        files.append(ChangedFile(path=paths[-1], status=status[0]))
        index += 1 + path_count
    return files, index


def _parse_activity_log_z(output: str) -> list[ActivityEntry]:
    """Parse one ``git log --name-status -z`` result into activity entries."""
    tokens = output.split("\x00")
    activities: list[ActivityEntry] = []
    index = 0
    while index < len(tokens):
        commit_token = tokens[index].lstrip("\n")
        if not commit_token.startswith(_ACTIVITY_RECORD_SEPARATOR):
            index += 1
            continue
        if index + 3 >= len(tokens):
            break

        commit_hash = commit_token[1:]
        author, timestamp_str, message = tokens[index + 1 : index + 4]
        try:
            timestamp = datetime.fromisoformat(timestamp_str)
        except ValueError:
            timestamp = datetime.now(UTC)
        changed_files, index = _parse_name_status_tokens(tokens, index + 4)
        activities.append(
            ActivityEntry(
                entry=LogEntry(
                    commit_hash=commit_hash,
                    author=author,
                    timestamp=timestamp,
                    message=message,
                ),
                changed_files=changed_files,
            )
        )
    return activities


def _parse_author_string(author: str) -> tuple[str, str]:
    """Parse a ``"Name <email>"`` string into ``(name, email)``.

    Returns the original string as the name and an empty email if the
    format does not match.
    """
    match = re.match(r"^(.*?)\s*<([^>]*)>\s*$", author)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return author.strip(), ""


# Git appends its credential operation (get/store/erase) to this snippet.
# Only "get" needs a response. The variable is expanded by the shell's printf
# builtin, keeping the secret out of the command line and repository config.
_LEGACY_HELPER = "stash-credential-helper.sh"
_TOKEN_ENV = "STASH_GIT_OPERATION_TOKEN"
_TOKEN_HELPER = (
    '!f() { test "$1" = get || return 0; repo=; '
    'while IFS= read -r field; do case "$field" in path=*) repo=${field#path=};; esac; done; '
    'if test "${repo%/}" = "$STASH_GIT_OPERATION_PATH"; then '
    'printf "%s\\n" "username=x-access-token" "password=$STASH_GIT_OPERATION_TOKEN"; '
    'fi; }; f'
)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "STASH_GIT_SYNC_TOKEN", "STASH_GIT_CLONE_TOKEN", _TOKEN_ENV, "STASH_GIT_OPERATION_PATH",
        # Each command selects its checkout by cwd. In particular a parent
        # process's index/object database must never be reused by a draft.
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    ):
        env.pop(key, None)
    return env


def _network_error(verb: str, diagnostics: str) -> str:
    detail = diagnostics.strip()
    lower = detail.lower()
    if any(phrase in lower for phrase in (
        "connect tunnel failed", "from proxy after connect", "proxy authentication",
        "proxy connect", "tunnel connection failed",
    )):
        return f"Git {verb} failed at the network proxy: {detail}"
    if any(phrase in lower for phrase in (
        "authentication", "permission denied", "could not read username",
        "403", "401", "invalid credentials",
    )):
        setting = "STASH_GIT_CLONE_TOKEN" if verb == "clone" else "STASH_GIT_SYNC_TOKEN"
        return f"Git {verb} authentication failure: {detail}. Check your {setting}."
    return f"Git {verb} failed: {detail}"


def _check_remote_url(url: str) -> None:
    if url.lower().startswith(("https://", "http://")):
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.query or parsed.fragment:
            raise RuntimeError(
                "Use a clean HTTP(S) repository URL and configure credentials with "
                "STASH_GIT_CLONE_TOKEN or STASH_GIT_SYNC_TOKEN."
            )


def _network_git(
    args: list[str], *, cwd: Path, url: str, token: str | None, disable_helpers: bool = False,
) -> subprocess.CompletedProcess:
    """Supply a transient credential for this HTTPS repository and its HTTP endpoints."""
    settings = ["-c", "credential.helper="] if disable_helpers else []
    env = _git_env()
    if token and url.lower().startswith("https://"):
        if any(char in token for char in ("\n", "\r", "\0")):
            raise ValueError("Git tokens cannot contain line breaks or NUL.")
        # Reset inherited helpers for this URL so a user's credential store
        # cannot persist our token when Git calls 'store' after authentication.
        key = f"credential.{url}"
        settings.extend([
            "-c", f"{key}.helper=", "-c", f"{key}.useHttpPath=true",
            "-c", f"{key}.helper={_TOKEN_HELPER}",
        ])
        # Git's URL-specific configuration also matches descendant paths.
        # The helper compares the actual credential request to this repository.
        env["STASH_GIT_OPERATION_PATH"] = unquote(urlsplit(url).path.strip("/"))
        env[_TOKEN_ENV] = token
    result = subprocess.run(
        ["git", *settings, *args], cwd=cwd, env=env, capture_output=True, text=True
    )
    if token:
        result.stderr = result.stderr.replace(token, "[redacted]")
        result.stdout = result.stdout.replace(token, "[redacted]")
    return result


def _local_git(directory: Path, *args: str) -> str:
    """Run a local Git operation, preserving NUL-delimited path output."""
    result = subprocess.run(["git", *args], cwd=directory, env=_git_env(), capture_output=True)
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} failed: {os.fsdecode(result.stderr).strip()}")
    return os.fsdecode(result.stdout)


class GitBackend:
    """Wraps git CLI operations used by Stash-MCP."""

    def __init__(
        self,
        content_dir: Path,
        sync_token: str | None = None,
        author_default: str = "stash-mcp <stash@local>",
        credential_url: str | None = None,
    ) -> None:
        self.content_dir = content_dir
        self.author_default = author_default
        self._sync_token = sync_token
        self._credential_url = credential_url
        self._read_guard = None
        removed = self.remove_legacy_credentials(content_dir)
        # A gitfile, a nested content root or a relocated checkout can still
        # inherit a helper in metadata this instance must not change.
        self._disable_helpers = not removed
        if content_dir.is_dir():
            helpers = self._run(["git", "config", "--get-all", "credential.helper"])
            git_dir = content_dir / ".git"
            owned_helper = git_dir / _LEGACY_HELPER
            for value in helpers.stdout.splitlines():
                if Path(value).name != _LEGACY_HELPER:
                    continue
                if (not git_dir.is_dir() or git_dir.is_symlink() or owned_helper.is_symlink()
                        or value not in (str(owned_helper), str(owned_helper.absolute()))):
                    self._disable_helpers = True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _run(
        self, args: list[str], check: bool = False, **kwargs
    ) -> subprocess.CompletedProcess:
        """Run a git command in *content_dir*, capturing stdout/stderr."""
        return subprocess.run(
            args,
            cwd=self.content_dir,
            capture_output=True,
            text=True,
            check=check,
            env=_git_env(),
            **kwargs,
        )

    @staticmethod
    def remove_legacy_credentials(content_dir: Path) -> bool:
        """Remove our old plaintext helper from an owned checkout, if present.

        A gitfile or symlink points at metadata owned by another checkout.
        Leave that metadata alone. On a read-only volume callers can still
        serve content, and suppress inherited helpers on network operations.
        """
        git_dir = content_dir / ".git"
        helper = git_dir / _LEGACY_HELPER
        if git_dir.is_symlink() or not git_dir.is_dir() or helper.is_symlink():
            return True
        try:
            if not helper.is_file():
                return True
            # Distinguish the script we generated from a user-managed helper
            # at the same path, without executing or logging any of it.
            prefix = "#!/bin/sh\necho username=x-access-token\necho password="
            with helper.open(encoding="utf-8") as stream:
                script = stream.read(64 * 1024)
                if not script.startswith(prefix) or stream.read(1):
                    return True
            try:
                words = shlex.split(script[len(prefix):])
            except ValueError:
                return True
            if len(words) != 1 or script != prefix + shlex.quote(words[0]) + "\n":
                return True

            if (git_dir / "config").is_symlink():
                return False

            top = _local_git(content_dir, "rev-parse", "--show-toplevel").rstrip("\n")
            if Path(top).resolve() != content_dir.resolve():
                return False

            # Only remove exact local values used by this helper. Other
            # helpers (and the user's global Git configuration) are preserved.
            for path in {str(helper), str(helper.absolute())}:
                result = subprocess.run(
                    ["git", "config", "--local", "--fixed-value", "--unset-all",
                     "credential.helper", path],
                    cwd=content_dir, env=_git_env(), capture_output=True,
                )
                if result.returncode not in (0, 5):  # 5: value is absent
                    logger.warning("Could not remove the legacy Git helper configuration")
                    return False
            helper.unlink(missing_ok=True)
            return True
        except (OSError, UnicodeError, RuntimeError):
            logger.warning("Could not inspect or remove the legacy Git helper")
            return False

    def _run_remote(self, args: list[str], remote: str, *, push: bool = False):
        if remote.lower().startswith(("http://", "https://")):
            url = remote
        else:
            cmd = ["git", "remote", "get-url"]
            if push:
                cmd.append("--push")
            result = self._run([*cmd, "--", remote])
            url = result.stdout.strip() if result.returncode == 0 else ""
        _check_remote_url(url)
        token = self._sync_token
        if self._credential_url and url.rstrip("/") != self._credential_url.rstrip("/"):
            token = None
        return _network_git(
            args, cwd=self.content_dir, url=url, token=token,
            disable_helpers=self._disable_helpers,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def validate(self) -> None:
        """Verify that *content_dir* is a git repository and ensure a
        committer identity is configured.

        When no local ``user.name`` is set (typical in container environments
        with no global git config), the identity is set from
        :attr:`author_default` so that commits never fail with "Please tell me
        who you are".

        Raises:
            RuntimeError: If the directory is not a git repository.
        """
        result = self._run(["git", "rev-parse", "--git-dir"])
        if result.returncode != 0:
            raise RuntimeError(
                f"Content directory '{self.content_dir}' is not a git repository. "
                "Initialise it with 'git init' or set STASH_GIT_TRACKING=false."
            )

        self._require_worktree_root()
        admin = self._admin_dir()
        if (admin / "stash-publication.json").exists():
            with self.publication_lock():
                self.check_publication_state()

        # Ensure a valid committer identity is present.  Check only the local
        # repo config so we don't override a developer's global identity.
        name_result = self._run(["git", "config", "--local", "user.name"])
        if not name_result.stdout.strip():
            name, email = _parse_author_string(self.author_default)
            self._run(["git", "config", "user.name", name])
            self._run(["git", "config", "user.email", email])
            logger.info(
                "Set git committer identity from STASH_GIT_AUTHOR_DEFAULT: %s <%s>",
                name,
                email,
            )

    def validate_remote(self, remote: str) -> bool:
        """Return True if *remote* is configured in this repository."""
        result = self._run(["git", "remote", "get-url", remote])
        return result.returncode == 0

    def rename_remote(self, old_name: str, new_name: str) -> None:
        """Rename a git remote from *old_name* to *new_name*.

        Args:
            old_name: Current remote name.
            new_name: Desired remote name.

        Raises:
            RuntimeError: If the rename fails.
        """
        result = self._run(["git", "remote", "rename", old_name, new_name])
        if result.returncode != 0:
            raise RuntimeError(
                f"git remote rename {old_name!r} {new_name!r} failed: {result.stderr.strip()}"
            )
        logger.debug("Renamed remote '%s' to '%s'", old_name, new_name)

    def blame(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> list[BlameLine]:
        """Return per-line blame data for *path*.

        Args:
            path: File path relative to the content directory.
            start_line: Optional 1-based start line (inclusive).
            end_line: Optional 1-based end line (inclusive).

        Returns:
            List of :class:`BlameLine` objects, one per file line.
        """
        args = [
            "git", "--literal-pathspecs", "blame", "--no-ext-diff", "--no-textconv", "--porcelain",
        ]
        if start_line is not None and end_line is not None:
            args.extend(["-L", f"{start_line},{end_line}"])
        args.extend(["--", path])

        result = self._run(args)
        if result.returncode != 0:
            logger.warning("git blame failed for %s: %s", path, result.stderr.strip())
            return []

        return _parse_blame_porcelain(result.stdout)

    def log(self, path: str | None = None, max_count: int = 20) -> list[LogEntry]:
        """Return recent commits, optionally filtered to *path*.

        Args:
            path: Optional file path to scope the log.
            max_count: Maximum number of commits to return.

        Returns:
            List of :class:`LogEntry` objects.
        """
        args = [
            "git",
            "--literal-pathspecs",
            "log",
            "--no-textconv",
            "--no-ext-diff",
            f"--max-count={max_count}",
            "--format=%H%x00%an%x00%aI%x00%s",
        ]
        if path:
            args.extend(["--", path])

        result = self._run(args)
        if result.returncode != 0:
            logger.warning("git log failed: %s", result.stderr.strip())
            return []

        entries: list[LogEntry] = []
        for line in result.stdout.strip().splitlines():
            if not line.strip():
                continue
            parts = line.split("\x00")
            if len(parts) < 4:
                continue
            commit_hash, author, timestamp_str, message = (
                parts[0],
                parts[1],
                parts[2],
                parts[3],
            )
            try:
                timestamp = datetime.fromisoformat(timestamp_str)
            except ValueError:
                timestamp = datetime.now(UTC)
            entries.append(
                LogEntry(
                    commit_hash=commit_hash,
                    author=author,
                    timestamp=timestamp,
                    message=message,
                )
            )
        return entries

    def changed_files(self, commit_hash: str, path: str | None = None) -> list[ChangedFile]:
        """Return files changed by *commit_hash*, optionally scoped to *path*."""
        if commit_hash.startswith("-"):
            return []
        args = [
            "git",
            "--literal-pathspecs",
            "show",
            "--format=",
            "--name-status",
            "-z",
            "--find-renames",
            "--find-copies-harder",
            commit_hash,
        ]
        if path:
            args.extend(["--", path])
        result = self._run(args)
        if result.returncode != 0:
            logger.warning("git show failed for %s: %s", commit_hash, result.stderr.strip())
            return []
        files, _ = _parse_name_status_tokens(result.stdout.split("\x00"))
        return files

    def activity(
        self, path: str | None = None, max_count: int = 20, skip: int = 0
    ) -> list[ActivityEntry]:
        """Return a page of recent commits and their changed files in one Git process."""
        args = [
            "git",
            "--literal-pathspecs",
            "log",
            f"--max-count={max_count}",
            f"--skip={skip}",
            "--format=%x1e%H%x00%an%x00%aI%x00%s",
            "--name-status",
            "-z",
            "--find-renames",
            "--find-copies-harder",
        ]
        if path:
            args.extend(["--", path])

        result = self._run(args)
        if result.returncode != 0:
            logger.warning("git activity log failed: %s", result.stderr.strip())
            return []
        return _parse_activity_log_z(result.stdout)

    def diff(self, path: str, ref: str | None = None) -> str:
        """Return the diff for *path* against *ref* (default ``HEAD~1``).

        Args:
            path: File path relative to the content directory.
            ref: Git ref to diff against.  Defaults to ``HEAD~1``.

        Returns:
            Unified diff as a string, or an error message.
        """
        ref = ref or "HEAD~1"
        if ref.startswith("-"):
            return "diff unavailable: invalid Git ref"
        resolved = self._run([
            "git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"
        ])
        if resolved.returncode:
            return resolved.stderr or "diff unavailable: invalid Git ref"
        result = self._run([
            "git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
            resolved.stdout.strip(), "--", path,
        ])
        if result.returncode != 0:
            logger.warning("git diff failed for %s: %s", path, result.stderr.strip())
            return result.stderr or "diff unavailable"
        return result.stdout

    def revision_diff(self, path: str, commit_hash: str) -> str:
        """Return the patch for *path* introduced by *commit_hash*.

        Unlike :meth:`diff`, this compares the selected commit with its parent,
        so the result is stable even when the working tree has moved on.
        """
        if not _COMMIT_HASH_RE.fullmatch(commit_hash):
            return "diff unavailable"
        result = self._run(
            [
                "git",
                "--literal-pathspecs",
                "show",
                "--format=",
                "--no-ext-diff",
                "--no-textconv",
                "--find-renames",
                "--find-copies-harder",
                commit_hash,
                "--",
                path,
            ]
        )
        if result.returncode != 0:
            logger.warning(
                "git show failed for %s at %s: %s",
                path,
                commit_hash,
                result.stderr.strip(),
            )
            return result.stderr or "diff unavailable"
        return result.stdout

    def _require_worktree_root(self) -> Path:
        result = self._run(["git", "rev-parse", "--show-toplevel"])
        root = self.content_dir.resolve()
        if result.returncode or Path(result.stdout.rstrip("\n")).resolve() != root:
            raise RuntimeError("Set the content root to the root of a Git working tree.")
        return root

    def _admin_dir(self) -> Path:
        admin = Path(_local_git(self.content_dir, "rev-parse", "--absolute-git-dir").rstrip("\n"))
        admin = admin.resolve()
        root = self.content_dir.resolve()
        if admin.is_relative_to(root) and ".git" not in admin.relative_to(root).parts:
            raise RuntimeError("Move Git administrative data outside the served content.")
        return admin

    def publication_lock(self) -> FileLock:
        """Coordinate cooperating live writers in all processes for this checkout."""
        self._require_worktree_root()
        return FileLock(self._admin_dir() / "stash-publication.lock", thread_local=False)

    def live_read_guard(self):
        """Share a lightweight publication fence across readers in this process."""
        from .publication_guard import LiveReadGuard

        if self._read_guard is None:
            self._read_guard = LiveReadGuard(self._admin_dir())
        return self._read_guard

    def check_publication_state(self) -> None:
        """Called under the live writer lock. Fail closed on an interrupted checkout."""
        admin = self._admin_dir()
        journal = admin / "stash-publication.json"
        try:
            record = json.loads(journal.read_text(encoding="utf-8"))
            base, revision, branch = record["base"], record["revision"], record["branch"]
            if not all(isinstance(value, str) for value in (base, revision, branch)):
                raise ValueError("Invalid journal")
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Inspect the incomplete publication journal at {journal}.") from exc
        if record.get("operation") == "pull":
            # Pull can merge, rebase, or update several nested submodules. Its
            # parent ref alone cannot prove that its checkout finished, and a
            # Git subprocess can outlive an interrupted Stash process.
            raise RuntimeError(
                f"Interrupted Stash pull from {base or 'unborn HEAD'} toward {revision} "
                f"on {branch or 'detached HEAD'}. Stop Stash and any active pull. "
                "Inspect the working tree, index, Git operation state and submodules. "
                f"Reconcile them before removing {journal} and resuming."
            )
        head = _local_git(self.content_dir, "rev-parse", "HEAD").strip()
        current_branch = self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
        if head == revision and current_branch == branch:
            journal.unlink()
            return
        raise RuntimeError(
            f"Interrupted Stash publication from {base} to {revision} "
            f"on {branch or 'detached HEAD'}. "
            "Stop Stash and compare git status and the index with those commits. "
            f"Reconcile the affected files and HEAD, then remove {journal} before resuming."
        )

    @staticmethod
    def _write_publication_intent(admin: Path, record: dict) -> Path:
        """Make the interruption marker durable before touching live files or the index."""
        journal = admin / "stash-publication.json"
        with journal.open("x", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if hasattr(os, "O_DIRECTORY"):
            directory = os.open(admin, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        try:
            from .publication_guard import advance_generation

            advance_generation(admin)
        except OSError:
            # The live files and index have not been touched.
            journal.unlink()
            raise
        return journal

    def create_draft(self) -> GitDraft:
        """Clone committed content into private storage, including a separate object database."""
        root = self._require_worktree_root()
        with self.publication_lock():
            self.check_publication_state()
            head = self._run(["git", "rev-parse", "--verify", "HEAD^{commit}"])
            if head.returncode:
                raise RuntimeError("Create an initial Git commit before starting a transaction.")
            base = head.stdout.strip()
            branch = self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
        temp_parent = Path(tempfile.gettempdir()).resolve()
        if temp_parent.is_relative_to(root):
            temp_parent = root.parent
        if temp_parent.is_relative_to(root):
            raise RuntimeError("Private transaction storage must be outside the content root.")
        private = tempfile.TemporaryDirectory(prefix="stash-mcp-draft-", dir=temp_parent)
        enclosure = Path(private.name)
        checkout = enclosure / "content"
        try:
            _local_git(
                enclosure, "clone", "--no-checkout", "--no-tags",
                "--separate-git-dir", str(enclosure / "git"), "--", str(root), str(checkout),
            )
            _local_git(checkout, "checkout", "--detach", base)
            for key in ("user.name", "user.email"):
                value = self._run(["git", "config", "--get", key]).stdout.rstrip("\n")
                if value:
                    _local_git(checkout, "config", "--local", key, value)
            return GitDraft(checkout, root, base, branch, private)
        except BaseException:
            private.cleanup()
            raise

    @staticmethod
    def discard_draft(draft: GitDraft) -> None:
        """Only the directory allocated by create_draft is removed."""
        draft.temporary.cleanup()

    def _publish_tree(self, draft: GitDraft, revision: str, admin: Path) -> None:
        """Fast-forward HEAD and update only the changed tree entries.

        Git holds the live ref lock from the old-OID verification through
        checkout. Its two-tree merge takes the real index lock and preserves
        unrelated index/working-tree changes. It refuses untracked obstacles,
        including ignored files.
        """
        root = self.content_dir
        with subprocess.Popen(
            ["git", "update-ref", "-m", "Stash transaction", "--stdin"],
            cwd=root, env=_git_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        ) as refs:
            def command(name: str) -> None:
                refs.stdin.write(name + "\n")
                refs.stdin.flush()
                if refs.stdout.readline().strip() != f"{name}: ok":
                    details = refs.stderr.read().strip()
                    raise RuntimeError(f"Could not publish Git transaction: {details}")

            try:
                command("start")
                refs.stdin.write(f"update HEAD {revision} {draft.base}\n")
                command("prepare")
                if self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip() != draft.branch:
                    raise RuntimeError("The live branch changed since the transaction started.")
                # Preflight normal collisions before creating a recovery marker.
                _local_git(root, "read-tree", "-n", "-m", "-u", draft.base, revision)
                journal = self._write_publication_intent(
                    admin, {"base": draft.base, "revision": revision, "branch": draft.branch}
                )
                try:
                    _local_git(root, "read-tree", "-m", "-u", draft.base, revision)
                    command("commit")
                except Exception as exc:
                    # An interrupted reply may follow a successful ref commit.
                    # Never undo the tree once HEAD contains the published revision.
                    if self._run(["git", "rev-parse", "HEAD"]).stdout.strip() != revision:
                        raise RuntimeError(
                            f"Git publication interrupted. Inspect the journal at {journal}."
                        ) from exc
                try:
                    journal.unlink()
                except OSError:
                    # Publication succeeded. The next writer can clear this
                    # marker after verifying the ref and branch.
                    logger.warning("Published %s; could not remove %s", revision, journal)
            finally:
                # EOF aborts a prepared-but-uncommitted reference transaction.
                with suppress(BrokenPipeError):
                    refs.stdin.close()

    def publish_draft(
        self, draft: GitDraft, message: str, author: str | None = None,
    ) -> tuple[str, list[ChangedFile]]:
        """Commit only the private draft and publish if its live base is still current."""
        root = self._require_worktree_root()
        if root != draft.live_root:
            raise RuntimeError("The draft belongs to a different live checkout.")
        with self.publication_lock():
            self.check_publication_state()
            head = _local_git(root, "rev-parse", "HEAD").strip()
            branch = self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
            if head != draft.base or branch != draft.branch:
                raise RuntimeError("The live HEAD or branch changed since the transaction started.")
            admin = self._admin_dir()
            if any((admin / name).exists() for name in (
                "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                "rebase-apply", "sequencer",
            )):
                raise RuntimeError("Finish the existing Git operation before publishing.")

            _local_git(draft.path, "add", "-A")
            ignored = _local_git(
                draft.path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
            )
            if ignored:
                raise RuntimeError("Remove or unignore ignored files in the draft before commit.")
            diff = _local_git(
                draft.path, "diff", "--cached", "--no-renames", "--name-status", "-z", draft.base,
            )
            changes, _ = _parse_name_status_tokens(diff.split("\0"))
            if not changes:
                return draft.base, []
            # A Git directory may have been relocated into a touched path
            # since the owner edited the draft. Recheck under the writer lock.
            live = FileSystem(root)
            with live.git_metadata_snapshot():
                for change in changes:
                    live._resolve_path(change.path)
                    if change.status == "T":
                        change.status = "M"
            touched = {change.path for change in changes}
            status = _local_git(
                root, "status", "--porcelain=v1", "-z", "--no-renames",
                "--untracked-files=all", "--ignored",
            )
            for record in status.split("\0"):
                if record and record[3:] in touched:
                    raise RuntimeError(f"Live changes conflict with the draft at {record[3:]!r}.")

            # A retry after a failed publication replaces the private commit,
            # keeping the same live parent even if the draft has since changed.
            args = ["commit", "-m", message]
            if _local_git(draft.path, "rev-parse", "HEAD").strip() != draft.base:
                args.append("--amend")
                if not author:
                    args.append("--reset-author")
            if author:
                args.extend(["--author", author])
            _local_git(draft.path, *args)
            revision = _local_git(draft.path, "rev-parse", "HEAD").strip()
            if _local_git(draft.path, "rev-parse", "HEAD^").strip() != draft.base:
                raise RuntimeError("The private commit is not a direct fast-forward of its base.")
            _local_git(
                root, "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
                "--no-recurse-submodules", "--", str(draft.path), revision,
            )
            self._publish_tree(draft, revision, admin)
            return revision, changes

    def push_commit(self, remote: str, branch: str, commit_sha: str) -> None:
        """Push the exact published revision (also safe to retry after a failed push)."""
        if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", commit_sha):
            raise ValueError("A full commit object ID is required.")
        ref = f"refs/heads/{branch}"
        _local_git(self.content_dir, "check-ref-format", ref)
        result = self._run_remote(["push", "--", remote, f"{commit_sha}:{ref}"], remote, push=True)
        if result.returncode:
            raise RuntimeError(f"git push failed: {result.stderr.strip()}")

    def commit(self, message: str, author: str | None = None) -> None:
        """Stage all changes and create a commit with *message*.

        Args:
            message: Commit message.
            author: Optional author string in ``"Name <email>"`` format.
                When provided, the commit is recorded with this author identity
                instead of the repository's configured ``user.name``/``user.email``.

        Raises:
            RuntimeError: If staging or committing fails.
        """
        add_result = self._run(["git", "add", "-A"])
        if add_result.returncode != 0:
            raise RuntimeError(f"git add -A failed: {add_result.stderr.strip()}")

        commit_args = ["git", "commit", "-m", message]
        if author:
            commit_args.extend(["--author", author])
        commit_result = self._run(commit_args)
        if commit_result.returncode != 0:
            raise RuntimeError(f"git commit failed: {commit_result.stderr.strip()}")

        logger.info("Committed: %s", message)

    def reset_hard(self) -> None:
        """Discard all uncommitted changes with ``git reset --hard HEAD``.

        Raises:
            RuntimeError: If the reset fails.
        """
        result = self._run(["git", "reset", "--hard", "HEAD"])
        if result.returncode != 0:
            raise RuntimeError(f"git reset --hard failed: {result.stderr.strip()}")
        logger.info("Hard reset to HEAD completed.")

    def push(self, remote: str, branch: str) -> None:
        """Push *branch* to *remote*.

        Args:
            remote: Remote name (e.g. ``"origin"``).
            branch: Branch name (e.g. ``"main"``).

        Raises:
            RuntimeError: If the push fails.
        """
        result = self._run_remote(["push", remote, branch], remote, push=True)
        if result.returncode != 0:
            raise RuntimeError(f"git push failed: {result.stderr.strip()}")
        logger.info("Pushed %s to %s/%s.", branch, remote, branch)

    @classmethod
    def clone(
        cls,
        url: str,
        target_dir: Path,
        branch: str = "main",
        token: str | None = None,
        recursive: bool = False,
    ) -> "GitBackend":
        """Clone a remote repository into *target_dir*.

        A token is supplied only to the matching HTTPS remote for the
        duration of the operation. The stored origin URL has no credentials.

        Args:
            url: HTTPS URL of the repository to clone.
            target_dir: Directory to clone into (must not exist or be empty).
            branch: Branch to checkout after cloning.
            token: Optional personal-access token for private repos.
            recursive: When True, clone with ``--recurse-submodules``.

        Returns:
            A :class:`GitBackend` instance pointed at the cloned repository.

        Raises:
            RuntimeError: If the clone fails (with an actionable message).
        """
        _check_remote_url(url)
        target_dir.parent.mkdir(parents=True, exist_ok=True)

        clone_args = ["clone", "--branch", branch]
        if recursive:
            clone_args.append("--recurse-submodules")
        clone_args.extend(["--", url, str(target_dir)])
        result = _network_git(clone_args, cwd=Path.cwd(), url=url, token=token)

        if result.returncode != 0:
            raise RuntimeError(_network_error("clone", result.stderr or ""))

        logger.info("Cloned repository (branch=%s) into %s", branch, target_dir)
        return cls(target_dir, sync_token=token, credential_url=url)

    def pull(self, remote: str, branch: str, recursive: bool = False) -> PullResult:
        """Pull from *remote*/*branch* and return a :class:`PullResult`.

        Determines which files changed by comparing HEAD before and after the
        pull, so callers can emit precise content-change events.

        Args:
            remote: Remote name (e.g. ``"origin"``).
            branch: Branch name (e.g. ``"main"``).
            recursive: If True, pass ``--recurse-submodules``.

        Returns:
            :class:`PullResult` with success flag, categorised file lists,
            and the raw git output message.
        """
        with self.publication_lock():
            self.check_publication_state()
            return self._pull(remote, branch, recursive)

    def _pull_head(self) -> str:
        result = self._run(["git", "rev-parse", "--verify", "-q", "HEAD"])
        return result.stdout.strip()

    @staticmethod
    def _pull_in_progress(root: Path, admin: Path) -> bool:
        markers = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                   "rebase-apply", "sequencer")
        return any((admin / name).exists() for name in markers) or bool(
            _local_git(root, "ls-files", "--unmerged", "-z")
        )

    def _submodules_updated(self) -> bool:
        # foreach enumerates populated checkouts at all depths, including
        # locally inactive ones. NUL separators preserve arbitrary paths.
        try:
            rows = _local_git(
                self.content_dir, "submodule", "foreach", "--quiet", "--recursive",
                r'printf "%s\0%s\0%s\0" "$toplevel" "$sm_path" "$sha1"',
            ).split("\0")[:-1]
            inactive = set()
            for parent, name, expected in zip(rows[::3], rows[1::3], rows[2::3], strict=True):
                module = Path(parent) / name
                if inactive.intersection(module.parents):
                    continue
                status = _local_git(Path(parent), "--literal-pathspecs", "submodule", "status",
                                    "--", name)
                if status.startswith("-"):  # deliberately inactive in this worktree
                    inactive.add(module)
                    continue
                admin = Path(_local_git(module, "rev-parse", "--absolute-git-dir").rstrip("\n"))
                if self._pull_in_progress(module, admin):
                    return False
                # Native pull --rebase may leave local commits on top of the gitlink.
                _local_git(module, "merge-base", "--is-ancestor", expected, "HEAD")
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def _failure_snapshot(self) -> tuple | None:
        """Recognize an unchanged checkout after a synchronous local Git refusal.

        Check actual filesystem identities even for clean tracked files: Git
        filters can map different working bytes to the same index object. Include
        ignored files, which Git may replace. Nested worktrees and sparse or
        assume-unchanged entries need manual verification after a failed update.
        """
        root = self.content_dir
        index = _local_git(root, "ls-files", "-v", "--stage", "-z")
        paths = set()
        for entry in index.split("\0"):
            if not entry:
                continue
            if not entry.startswith("H ") or entry.startswith("H 160000 "):
                return None
            paths.add(entry.split("\t", 1)[1])
        status = _local_git(
            root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
            "--ignored=traditional", "--ignore-submodules=none",
        )
        paths.update(record[3:] for record in status.split("\0") if record)
        identities = {}
        for path in paths:
            try:
                info = (root / path).lstat()
            except FileNotFoundError:
                identities[path] = None
                continue
            except OSError:
                return None
            # A nested, untracked repository or a collapsed ignored directory
            # cannot be certified from the directory's timestamps.
            if stat.S_ISDIR(info.st_mode):
                return None
            identities[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                info.st_ctime_ns, info.st_mtime_ns)
        return index, status, identities

    def _ordinary_tracking_is_current(self, remote: str, branch: str, revision: str) -> bool:
        # Dry/preview fetches must preserve the old tracking reflog for a real
        # pull --rebase. Only skip the native pull when its ordinary mapping
        # already points at the selected revision. Delegate nonstandard fetch
        # policies (including pruning) and recursive repositories to Git.
        if (self.content_dir / ".gitmodules").exists():
            return False
        refmap = self._run(["git", "config", "--get-all", f"remote.{remote}.fetch"])
        if refmap.stdout.splitlines() != [f"+refs/heads/*:refs/remotes/{remote}/*"]:
            return False
        policy = self._run(["git", "config", "--get-regexp",
                            r"^(fetch\.(prune|prunetags|recursesubmodules)|"
                            r"submodule\.recurse|remote\..*\.(prune|prunetags))$"])
        if policy.returncode != 1:  # any configured override, or unreadable config
            return False
        ref = f"refs/remotes/{remote}/{branch.removeprefix('refs/heads/')}"
        tracked = self._run(["git", "rev-parse", "--verify", "--end-of-options", ref])
        return tracked.returncode == 0 and tracked.stdout.strip() == revision

    def _pull(self, remote: str, branch: str, recursive: bool) -> PullResult:
        admin = self._admin_dir()
        if self._pull_in_progress(self.content_dir, admin):
            return PullResult(
                success=False, message="Finish the existing Git operation before sync."
            )
        old_head = self._pull_head()
        current_branch = self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
        recursion = ["--recurse-submodules"] if recursive else []
        # Fetch the parent objects without altering the tracking ref that Git
        # uses to find the original fork point for a rebase. A checkout-local
        # scratch ref also avoids racing unrelated writers of FETCH_HEAD.
        ref = "refs/worktree/stash-mcp/prefetch"
        fetched = self._run_remote([
            "fetch", "--refmap=", "--no-write-fetch-head", "--no-recurse-submodules",
            "--", remote, f"+{branch}:{ref}",
        ], remote)
        if fetched.returncode:
            return PullResult(success=False, message=_network_error("pull", fetched.stderr))
        try:
            revision = _local_git(
                self.content_dir, "rev-parse", "--verify", ref + "^{commit}"
            ).strip()
        finally:
            _local_git(self.content_dir, "update-ref", "-d", ref)
        if (old_head == revision and not recursive
                and self._ordinary_tracking_is_current(remote, branch, revision)):
            return PullResult(success=True, message="Already up to date.")

        configured = self._run(["git", "config", "--bool", "--get", "submodule.recurse"])
        updates_submodules = recursive or configured.stdout.strip() == "true"
        before = self._failure_snapshot()
        journal = self._write_publication_intent(admin, {
            "operation": "pull", "base": old_head, "branch": current_branch,
            "revision": revision, "recursive": updates_submodules,
        })
        # Keep the original remote and refspec: native pull rechecks the ref
        # and applies the configured merge/rebase, fork point and submodule
        # policies. The remote may have advanced since the preparatory fetch.
        result = self._run_remote(["pull", *recursion, "--", remote, branch], remote)
        new_head = self._pull_head()
        in_progress = self._pull_in_progress(self.content_dir, admin)
        if not result.returncode and updates_submodules and not self._submodules_updated():
            in_progress = True
        if result.returncode or in_progress:
            error = _network_error("pull", result.stderr) if result.returncode else (
                "Git pull left an unfinished checkout, merge, rebase or submodule update."
            )
            branch_after = self._run(["git", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
            # A killed Git parent can leave a checkout subprocess running.
            # Only clear refusals from a normally exited command.
            if (
                0 < result.returncode <= 128
                and before is not None and not in_progress and old_head == new_head
                and current_branch == branch_after and before == self._failure_snapshot()
            ):
                journal.unlink()
            else:
                error += f" Checkout needs recovery. Inspect {journal} before resuming."
            logger.warning("%s", error)
            return PullResult(success=False, message=error)
        journal.unlink()

        added: list[str] = []
        modified: list[str] = []
        deleted: list[str] = []

        if old_head and new_head and old_head != new_head:
            diff_result = self._run(
                ["git", "diff", "--name-status", old_head, new_head]
            )
            if diff_result.returncode == 0:
                added, modified, deleted = _parse_pull_file_statuses(diff_result.stdout)

        all_changed = added + modified + deleted
        return PullResult(
            success=True,
            changed_files=all_changed,
            added_files=added,
            modified_files=modified,
            deleted_files=deleted,
            message=result.stdout.strip(),
        )
