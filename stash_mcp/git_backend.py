"""Git backend for Stash-MCP: blame, log, diff, and periodic pull operations."""

import logging
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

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
        except (OSError, UnicodeError):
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
        args = ["git", "blame", "--porcelain"]
        if start_line is not None and end_line is not None:
            args.extend(["-L", f"{start_line},{end_line}"])
        args.append(path)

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
            "log",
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
        result = self._run(["git", "diff", ref, "--", path])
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
        # Snapshot HEAD before pulling so we can diff afterwards
        head_before_result = self._run(["git", "rev-parse", "HEAD"])
        old_head = (
            head_before_result.stdout.strip()
            if head_before_result.returncode == 0
            else None
        )

        pull_args = ["pull", remote, branch]
        if recursive:
            pull_args.append("--recurse-submodules")

        result = self._run_remote(pull_args, remote)
        if result.returncode != 0:
            error = _network_error("pull", result.stderr or "")
            logger.warning("%s", error)
            return PullResult(success=False, message=error)

        # Determine which files changed
        head_after_result = self._run(["git", "rev-parse", "HEAD"])
        new_head = (
            head_after_result.stdout.strip()
            if head_after_result.returncode == 0
            else None
        )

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
