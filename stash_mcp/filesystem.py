"""Filesystem layer for content management."""

import fnmatch
import logging
import os
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path

from .git_metadata import GitLayoutChangedError, GitLayoutError, GitMetadata

logger = logging.getLogger(__name__)


class FileSystemError(Exception):
    """Base exception for filesystem operations."""
    pass


class FileNotFoundError(FileSystemError):
    """File not found error."""
    pass


class InvalidPathError(FileSystemError):
    """Invalid path error."""
    pass


class ContentLayoutChangedError(InvalidPathError):
    """A fresh filesystem read can retry against the new Git layout."""


def _check_git_path(path: Path) -> None:
    if any(part.casefold() == ".git" for part in path.parts):
        raise InvalidPathError("Git administrative paths are not content")


class FileSystem:
    """Manages filesystem operations for content storage."""

    def __init__(
        self, content_dir: Path, include_patterns: list[str] | None = None,
        *, protected_checkout: "FileSystem | None" = None,
    ):
        """Initialize filesystem layer.

        Args:
            content_dir: Root directory for content storage
            include_patterns: Optional glob patterns to filter discovered files
        """
        _check_git_path(content_dir.absolute())
        self.content_dir = content_dir.resolve()
        _check_git_path(self.content_dir)
        self.content_dir.mkdir(parents=True, exist_ok=True)
        self.include_patterns = include_patterns
        self._metadata = GitMetadata(self.content_dir)
        self._protected_checkout = protected_checkout
        logger.info(f"Filesystem initialized with content_dir: {self.content_dir}")
        if include_patterns:
            logger.info(f"Content path patterns: {include_patterns}")

    @contextmanager
    def git_metadata_snapshot(self):
        """Validate one Git layout for a short operation involving many content paths."""
        try:
            with ExitStack() as stack:
                stack.enter_context(self._metadata.snapshot())
                if self._protected_checkout is not None:
                    stack.enter_context(self._protected_checkout.git_metadata_snapshot())
                yield
        except GitLayoutChangedError as exc:
            raise ContentLayoutChangedError(str(exc)) from exc
        except GitLayoutError as exc:
            raise InvalidPathError(str(exc)) from exc

    def _check_metadata(self, *paths: Path, moving_directory: bool = False) -> None:
        try:
            protected = self._metadata.paths()
        except GitLayoutChangedError as exc:
            raise ContentLayoutChangedError(str(exc)) from exc
        except GitLayoutError as exc:
            raise InvalidPathError(str(exc)) from exc
        for path in paths:
            if path in protected or any(parent in protected for parent in path.parents):
                raise InvalidPathError("Git administrative paths are not content")
            if moving_directory and any(entry.is_relative_to(path) for entry in protected):
                raise InvalidPathError("Cannot move a directory containing Git metadata")

    def _check_live_metadata(self, relative: Path, *, moving_directory: bool = False) -> None:
        if self._protected_checkout is not None:
            live = self._protected_checkout
            try:
                lexical = live.content_dir / relative
                actual = lexical.resolve()
                _check_git_path(actual.relative_to(live.content_dir))
            except (OSError, RuntimeError, ValueError) as exc:
                raise InvalidPathError("Cannot resolve corresponding published path") from exc
            live._check_metadata(lexical, actual, moving_directory=moving_directory)

    def _resolve_path(self, relative_path: str) -> Path:
        """Resolve and validate a relative path.

        Args:
            relative_path: Path relative to content_dir

        Returns:
            Resolved absolute path

        Raises:
            InvalidPathError: If path is invalid or outside content_dir
        """
        # Remove leading slash if present
        if relative_path.startswith("/"):
            relative_path = relative_path[1:]

        # Both spellings matter: a user-supplied name may enter .git directly
        # or an otherwise ordinary symlink may point into it.
        requested = Path(relative_path)
        _check_git_path(requested)
        try:
            full_path = (self.content_dir / requested).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise InvalidPathError(f"Cannot resolve path '{relative_path}'") from exc

        # Security check: ensure path is within content_dir
        try:
            resolved = full_path.relative_to(self.content_dir)
        except ValueError:
            raise InvalidPathError(f"Path '{relative_path}' is outside content directory")

        _check_git_path(resolved)
        self._check_metadata(self.content_dir / requested, full_path)
        self._check_live_metadata(requested)
        if requested != resolved:
            self._check_live_metadata(resolved)
        return full_path

    def _discoverable_file_path(self, relative_path: str) -> Path | None:
        """Return the confined regular file visible under both names of an alias."""
        requested = Path(os.path.normpath(relative_path.lstrip("/")))
        try:
            full_path = self._resolve_path(relative_path)
            resolved = full_path.relative_to(self.content_dir)
            for name in {requested, resolved}:
                if any(part.startswith(".") for part in name.parts):
                    return None
                if not self._matches_patterns(name.as_posix()):
                    return None
            return full_path if full_path.is_file() else None
        except (InvalidPathError, OSError):
            return None

    def is_discoverable(self, relative_path: str) -> bool:
        """Whether discovery and search may expose this file."""
        return self._discoverable_file_path(relative_path) is not None

    @staticmethod
    def _glob_pattern(pattern: str) -> str:
        """Return the pattern to hand to ``Path.glob`` for an include pattern.

        A pattern whose last segment is ``**`` means "every file beneath
        here", which is how ``_matches_patterns`` reads it. ``Path.glob`` only
        agrees from Python 3.13; before that a trailing ``**`` matches
        directories alone, so the listing came back empty. Appending ``/*``
        selects the same files on every version.
        """
        if pattern == "**" or pattern.endswith("/**"):
            return pattern + "/*"
        return pattern

    def _matches_patterns(self, relative_path: str) -> bool:
        """Check if a relative path matches any of the include patterns.

        Returns True if no patterns are set (all files included).
        """
        if not self.include_patterns:
            return True
        parts = Path(relative_path).parts

        @cache
        def matches(index: int, pattern: tuple[str, ...]) -> bool:
            if not pattern:
                return index == len(parts)
            segment, rest = pattern[0], pattern[1:]
            if segment == "**":
                return matches(index, rest) or (
                    index < len(parts) and matches(index + 1, pattern)
                )
            return (
                index < len(parts)
                and fnmatch.fnmatch(parts[index], segment)
                and matches(index + 1, rest)
            )

        return any(
            matches(0, Path(self._glob_pattern(pattern)).parts)
            for pattern in self.include_patterns
        )

    def list_files(self, relative_path: str = "") -> list[tuple[str, bool]]:
        """List files and directories at the given path.

        When include_patterns is set, only files matching patterns and
        directories containing matching files are shown.

        Args:
            relative_path: Path relative to content_dir

        Returns:
            List of (name, is_directory) tuples

        Raises:
            FileNotFoundError: If path doesn't exist
            InvalidPathError: If path is invalid
        """
        with self.git_metadata_snapshot():
            return self._list_files(relative_path)

    def _list_files(self, relative_path: str) -> list[tuple[str, bool]]:
        full_path = self._resolve_path(relative_path)

        if not full_path.exists():
            raise FileNotFoundError(f"Path '{relative_path}' not found")

        if not full_path.is_dir():
            raise InvalidPathError(f"Path '{relative_path}' is not a directory")

        if not self.include_patterns:
            items = []
            for item in sorted(full_path.iterdir()):
                if item.name.startswith("."):
                    continue
                try:
                    child = self._resolve_path(item.relative_to(self.content_dir).as_posix())
                except InvalidPathError:
                    continue
                if item.is_symlink() and any(
                    part.startswith(".") for part in child.relative_to(self.content_dir).parts
                ):
                    continue
                items.append((item.name, child.is_dir()))
            return items

        # With patterns: derive visible entries from all matching files
        all_matching = self.list_all_files(relative_path)
        prefix = (relative_path.rstrip("/") + "/") if relative_path else ""
        visible_files: set[str] = set()
        visible_dirs: set[str] = set()

        for file_path in all_matching:
            # Strip prefix to get the path relative to current directory
            if prefix:
                rest = file_path[len(prefix):]
            else:
                rest = file_path
            parts = rest.split("/")
            if len(parts) == 1:
                visible_files.add(parts[0])
            else:
                visible_dirs.add(parts[0])

        items = []
        for name in sorted(visible_dirs | visible_files):
            if name in visible_dirs:
                items.append((name, True))
            else:
                items.append((name, False))
        return items

    def list_all_files(self, relative_path: str = "") -> list[str]:
        """Recursively list all files under the given path.

        When include_patterns is set, only files matching at least one
        pattern are returned.

        Args:
            relative_path: Path relative to content_dir

        Returns:
            List of relative file paths

        Raises:
            InvalidPathError: If path is invalid
        """
        with self.git_metadata_snapshot():
            return self._list_all_files(relative_path)

    def _list_all_files(self, relative_path: str) -> list[str]:
        full_path = self._resolve_path(relative_path)

        if not full_path.exists():
            return []

        if full_path.is_file():
            if self.is_discoverable(relative_path):
                return [relative_path]
            return []

        if self.include_patterns:
            seen: set[str] = set()
            for pattern in self.include_patterns:
                for item in self.content_dir.glob(self._glob_pattern(pattern)):
                    # POSIX-style separators regardless of host OS, matching
                    # the path contract exposed to MCP clients.
                    rel = item.relative_to(self.content_dir).as_posix()
                    # Filter by relative_path prefix
                    if relative_path:
                        prefix = relative_path.rstrip("/") + "/"
                        if not rel.startswith(prefix) and rel != relative_path:
                            continue
                    if self.is_discoverable(rel):
                        seen.add(rel)
            return sorted(seen)

        files = []
        for parent, directories, names in full_path.walk():
            visible_dirs = []
            for name in directories:
                if name.startswith("."):
                    continue
                try:
                    self._resolve_path((parent / name).relative_to(self.content_dir).as_posix())
                except InvalidPathError:
                    continue
                visible_dirs.append(name)
            directories[:] = visible_dirs
            for name in names:
                rel_path = (parent / name).relative_to(self.content_dir).as_posix()
                if self.is_discoverable(rel_path):
                    files.append(rel_path)

        return sorted(files)

    def read_file(self, relative_path: str) -> str:
        """Read file content.

        Args:
            relative_path: Path relative to content_dir

        Returns:
            File content as string

        Raises:
            FileNotFoundError: If file doesn't exist
            InvalidPathError: If path is invalid or not a file
        """
        full_path = self._resolve_path(relative_path)

        if not full_path.exists():
            raise FileNotFoundError(f"File '{relative_path}' not found")

        if not full_path.is_file():
            raise InvalidPathError(f"Path '{relative_path}' is not a file")

        try:
            return full_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.error(f"Error reading file '{relative_path}': {e}")
            raise FileSystemError(f"Failed to read file: {e}")

    def try_read_text(self, relative_path: str, *, discoverable_only: bool = False) -> str | None:
        """Best-effort UTF-8 read for bulk-scan callers.

        Returns the file content on success, or None if the file does not
        exist, is not a file, is outside the content directory, or fails
        to decode as UTF-8. Decode/IO failures are logged at debug level
        only — this is intended for tools like find_content that walk
        many files and expect occasional skips. When discoverable_only
        is set, also enforce hidden-file and include-pattern filtering.
        """
        try:
            full_path = (
                self._discoverable_file_path(relative_path)
                if discoverable_only else self._resolve_path(relative_path)
            )
            if full_path is None or not full_path.is_file():
                return None
            return full_path.read_text(encoding="utf-8")
        except (InvalidPathError, UnicodeDecodeError, OSError) as e:
            logger.debug("try_read_text skipping '%s': %s", relative_path, e)
            return None

    def write_file(self, relative_path: str, content: str) -> None:
        """Write content to file.

        Args:
            relative_path: Path relative to content_dir
            content: Content to write

        Raises:
            InvalidPathError: If path is invalid
        """
        full_path = self._resolve_path(relative_path)

        # Create parent directories if needed
        full_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            full_path.write_text(content, encoding="utf-8")
            logger.info(f"Wrote file: {relative_path}")
        except Exception as e:
            logger.error(f"Error writing file '{relative_path}': {e}")
            raise FileSystemError(f"Failed to write file: {e}")

    def read_bytes(self, relative_path: str) -> bytes:
        """Read a file's raw bytes (no decoding or newline translation).

        Raises:
            FileNotFoundError: If file doesn't exist
            InvalidPathError: If path is invalid or not a file
        """
        full_path = self._resolve_path(relative_path)

        if not full_path.exists():
            raise FileNotFoundError(f"File '{relative_path}' not found")

        if not full_path.is_file():
            raise InvalidPathError(f"Path '{relative_path}' is not a file")

        try:
            return full_path.read_bytes()
        except Exception as e:
            logger.error(f"Error reading file '{relative_path}': {e}")
            raise FileSystemError(f"Failed to read file: {e}")

    def write_bytes(self, relative_path: str, data: bytes) -> None:
        """Write raw bytes to a file, creating parent directories as needed.

        Raises:
            InvalidPathError: If path is invalid or names an existing directory
        """
        full_path = self._resolve_path(relative_path)

        if full_path.is_dir():
            raise InvalidPathError(f"Path '{relative_path}' is a directory")

        full_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            full_path.write_bytes(data)
            logger.info(f"Wrote file: {relative_path} ({len(data)} bytes)")
        except Exception as e:
            logger.error(f"Error writing file '{relative_path}': {e}")
            raise FileSystemError(f"Failed to write file: {e}")

    def delete_file(self, relative_path: str) -> None:
        """Delete a file.

        Args:
            relative_path: Path relative to content_dir

        Raises:
            FileNotFoundError: If file doesn't exist
            InvalidPathError: If path is invalid or not a file
        """
        full_path = self._resolve_path(relative_path)

        if not full_path.exists():
            raise FileNotFoundError(f"File '{relative_path}' not found")

        if not full_path.is_file():
            raise InvalidPathError(f"Path '{relative_path}' is not a file")

        try:
            full_path.unlink()
            logger.info(f"Deleted file: {relative_path}")
        except Exception as e:
            logger.error(f"Error deleting file '{relative_path}': {e}")
            raise FileSystemError(f"Failed to delete file: {e}")

    def file_exists(self, relative_path: str) -> bool:
        """Check if a file exists.

        Args:
            relative_path: Path relative to content_dir

        Returns:
            True if file exists, False otherwise
        """
        try:
            full_path = self._resolve_path(relative_path)
            return full_path.is_file()
        except InvalidPathError:
            return False

    def move_file(self, source_path: str, dest_path: str) -> None:
        """Move/rename a file.

        Args:
            source_path: Source path relative to content_dir
            dest_path: Destination path relative to content_dir

        Raises:
            FileNotFoundError: If source file doesn't exist
            InvalidPathError: If either path is invalid or not a file
            FileSystemError: If destination already exists or move fails
        """
        src_full = self._resolve_path(source_path)
        dst_full = self._resolve_path(dest_path)

        if not src_full.exists():
            raise FileNotFoundError(f"File '{source_path}' not found")

        if not src_full.is_file():
            raise InvalidPathError(f"Path '{source_path}' is not a file")

        if dst_full.exists():
            raise FileSystemError(f"Destination '{dest_path}' already exists")

        try:
            dst_full.parent.mkdir(parents=True, exist_ok=True)
            src_full.rename(dst_full)
            logger.info(f"Moved file: {source_path} -> {dest_path}")
        except Exception as e:
            logger.error(f"Error moving file '{source_path}' to '{dest_path}': {e}")
            raise FileSystemError(f"Failed to move file: {e}")

    def move_directory(self, source_path: str, dest_path: str) -> list[tuple[str, str]]:
        """Move/rename an entire directory tree.

        Args:
            source_path: Source directory path relative to content_dir
            dest_path: Destination directory path relative to content_dir

        Returns:
            List of (old_path, new_path) tuples for all files that were moved

        Raises:
            FileNotFoundError: If source directory doesn't exist
            InvalidPathError: If source is not a directory, or destination is
                a subdirectory of the source
            FileSystemError: If destination already exists or move fails
        """
        src_full = self._resolve_path(source_path)
        dst_full = self._resolve_path(dest_path)

        if not src_full.exists():
            raise FileNotFoundError(f"Directory '{source_path}' not found")

        if not src_full.is_dir():
            raise InvalidPathError(f"Path '{source_path}' is not a directory")

        try:
            dst_full.relative_to(src_full)
            raise InvalidPathError(
                f"Cannot move '{source_path}' into a subdirectory of itself ('{dest_path}')"
            )
        except InvalidPathError:
            raise
        except ValueError:
            pass  # Good — destination is not under source

        if dst_full.exists():
            raise FileSystemError(f"Destination '{dest_path}' already exists")

        with self.git_metadata_snapshot():
            self._check_metadata(src_full, dst_full, moving_directory=True)
            for relative in {
                Path(source_path.lstrip("/")), Path(dest_path.lstrip("/")),
                src_full.relative_to(self.content_dir), dst_full.relative_to(self.content_dir),
            }:
                self._check_live_metadata(relative, moving_directory=True)

        # A rename moves even hidden entries omitted from content discovery.
        # Protect nested repositories, including worktrees with a .git file.
        def inspection_failed(error: OSError) -> None:
            raise FileSystemError(f"Cannot inspect directory before move: {error}") from error

        for _, directories, files in os.walk(src_full, onerror=inspection_failed):
            if any(name.casefold() == ".git" for name in directories + files):
                raise InvalidPathError("Cannot move a directory containing Git metadata")

        # Collect all files before the move (for resource notifications)
        src_rel = Path(source_path.rstrip("/"))
        dst_rel = Path(dest_path.rstrip("/"))
        moved_files = []
        for file_path in self.list_all_files(source_path):
            new_path = (dst_rel / Path(file_path).relative_to(src_rel)).as_posix()
            moved_files.append((file_path, new_path))

        try:
            dst_full.parent.mkdir(parents=True, exist_ok=True)
            src_full.rename(dst_full)
            logger.info(f"Moved directory: {source_path} -> {dest_path}")
        except Exception as e:
            logger.error(f"Error moving directory '{source_path}' to '{dest_path}': {e}")
            raise FileSystemError(f"Failed to move directory: {e}")

        return moved_files

    def create_directory(self, relative_path: str) -> None:
        """Create a directory.

        Args:
            relative_path: Path relative to content_dir

        Raises:
            InvalidPathError: If path is invalid
        """
        full_path = self._resolve_path(relative_path)

        try:
            full_path.mkdir(parents=True, exist_ok=True)
            logger.info(f"Created directory: {relative_path}")
        except Exception as e:
            logger.error(f"Error creating directory '{relative_path}': {e}")
            raise FileSystemError(f"Failed to create directory: {e}")
