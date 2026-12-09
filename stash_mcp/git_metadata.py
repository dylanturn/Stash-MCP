"""Identify Git administration paths that can have ordinary names in a content tree."""

import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock


class GitLayoutError(Exception):
    """The administrative boundary could not be established."""


class GitLayoutChangedError(GitLayoutError):
    """The layout changed while a reader was validating it."""


def _stamp(path: Path) -> tuple | None:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        try:
            info = path.lstat()  # Keep a dangling metadata symlink's reserved target.
        except (FileNotFoundError, NotADirectoryError):
            return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns


def _pointer(path: Path, prefix: bytes = b"") -> Path | None:
    # Git limits a gitfile to 1 MiB. Avoid opening special files or following
    # pointers through an unbounded read (including a malformed commondir).
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise GitLayoutError("Git metadata pointer is not a regular file.")
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise GitLayoutError("Git metadata pointer exceeds the supported size.")
    if not data.startswith(prefix):
        return None
    value = data[len(prefix):].rstrip(b"\r\n")
    if not value or b"\0" in value:
        return None
    return path.parent / os.fsdecode(value)


class GitMetadata:
    """Refresh from directory and pointer stamps, independent of content file count.

    A cold scan enumerates the store once. Subsequent individual checks stat
    the known directories and pointers. Bulk readers use snapshot() to share
    those checks, and a changed directory alone needs to be enumerated again.
    """

    def __init__(self, root: Path):
        self.root = root
        self._lock = Lock()
        self._stamps: dict[Path, tuple | None] = {}
        self._paths: frozenset[Path] = frozenset()
        self._directories = {}
        self._pinned = ContextVar("git_metadata_snapshot", default=None)

    def _scan(self) -> None:
        stamps = {}
        protected = set()
        listings = {}

        def remember(path: Path):
            # Record the first stamp, so changes during discovery trigger a retry.
            if path not in stamps:
                stamps[path] = _stamp(path)
            return stamps[path]

        def admin(directory: Path) -> None:
            protected.add(directory)
            directory = directory.resolve()
            protected.add(directory)
            common_file = directory / "commondir"
            if remember(common_file):
                protected.add(common_file.resolve())
                common = _pointer(common_file)
                if common is not None:
                    remember(common)
                    protected.add(common)
                    protected.add(common.resolve())

        def marker(path: Path) -> None:
            entry = remember(path)
            if entry is None:
                return
            protected.add(path.resolve())
            if stat.S_ISDIR(entry[2]):
                admin(path)
            elif stat.S_ISREG(entry[2]):
                gitdir = _pointer(path, b"gitdir: ")
                if gitdir is not None:
                    remember(gitdir)
                    admin(gitdir)

        def kind(path: Path, predicate) -> bool:
            stamp = remember(path)
            return stamp is not None and predicate(stamp[2])

        def detached_admin(directory: Path) -> bool:
            if not kind(directory / "HEAD", stat.S_ISREG):
                return False
            return (
                kind(directory / "objects", stat.S_ISDIR)
                and kind(directory / "refs", stat.S_ISDIR)
            ) or (
                kind(directory / "commondir", stat.S_ISREG)
                and kind(directory / "gitdir", stat.S_ISREG)
            )

        # The configured store may itself be a subdirectory of a worktree.
        for parent in self.root.parents:
            marker(parent / ".git")
            if detached_admin(parent):
                admin(parent)

        pending = [self.root]
        while pending:
            directory = pending.pop()
            stamp = remember(directory)
            if directory in protected:
                continue
            # Stamp the directory BEFORE enumeration. A marker added during the
            # scan must invalidate our snapshot, rather than being missed until
            # some unrelated file is subsequently created or removed.
            cached = self._directories.get(directory)
            if cached is None or cached[0] != stamp:
                markers, children = [], []
                has_head = False
                with os.scandir(directory) as entries:
                    for entry in entries:
                        name = entry.name
                        if name == "HEAD":
                            has_head = True
                        if name.casefold() == ".git":
                            markers.append(directory / name)
                        elif entry.is_dir(follow_symlinks=False):
                            children.append(directory / name)
                cached = stamp, markers, children, has_head
            listings[directory] = cached
            _, markers, children, has_head = cached
            for path in markers:
                marker(path)
            if has_head and detached_admin(directory):
                # Detached administration directories and bare repositories can
                # remain after their worktree pointer was moved or removed.
                admin(directory)
                continue
            pending.extend(children)

        self._stamps = stamps
        self._directories = listings
        self._paths = frozenset(protected)

    def _current(self) -> frozenset[Path]:
        try:
            with self._lock:
                for _ in range(3):
                    if self._stamps and all(
                        _stamp(path) == stamp for path, stamp in self._stamps.items()
                    ):
                        return self._paths
                    self._scan()
                raise GitLayoutChangedError(
                    "The Git directory layout is changing. Retry the request."
                )
        except (OSError, RuntimeError, ValueError) as exc:
            raise GitLayoutError("Cannot inspect the content store's Git layout.") from exc

    def paths(self) -> frozenset[Path]:
        snapshot = self._pinned.get()
        return self._current() if snapshot is None else snapshot

    @contextmanager
    def snapshot(self):
        """Reuse the boundary in a short read, then verify it before returning results."""
        if self._pinned.get() is not None:
            yield
            return
        current = self._current()
        token = self._pinned.set(current)
        try:
            yield
            if self._current() != current:
                raise GitLayoutChangedError(
                    "Git metadata changed during the request. Retry the request."
                )
        finally:
            self._pinned.reset(token)
