"""Private, persistent credentials for HTTP MCP clients."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

API_KEY_PREFIX = "stash_mcp_"
_DATABASE = "api-keys.sqlite3"
_KEY_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"stash_mcp_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}")
_SESSION_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
_APP_ID = 0x53544B59  # STKY
_FIELDS = "id, name, owner, created_at, expires_at, revoked_at"


def owner_for_subject(issuer: str, subject: str) -> str:
    """Scope the stable OIDC subject to its issuer and the browser owner namespace."""
    identity = json.dumps([issuer, subject], separators=(",", ":")).encode()
    return "oidc:" + hashlib.sha256(identity).hexdigest()


class APIKeyStoreError(RuntimeError):
    """The key store is inaccessible or unsafe to use."""


class _Secret(str):
    """Keep explicit string use available while redacting diagnostic representations."""

    def __repr__(self) -> str:
        return "<redacted>"


def _now() -> int:
    return int(time.time())


# Compare paths relative to every existing ancestor by inode as well as by name.
# Bind mounts keep inode identities but can give a tree unrelated absolute paths.
def _ancestor_paths(path: Path) -> dict[tuple[int, int], list[Path]]:
    result: dict[tuple[int, int], list[Path]] = {}
    for ancestor in (path, *path.parents):
        try:
            info = ancestor.stat()
        except FileNotFoundError:
            continue
        result.setdefault((info.st_dev, info.st_ino), []).append(path.relative_to(ancestor))
    return result


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


@dataclass(frozen=True)
class APIKeySettings:
    directory: Path
    content_dir: Path

    @classmethod
    def from_env(cls, content_dir: Path) -> "APIKeySettings | None":
        enabled = os.environ.get("STASH_MCP_API_KEYS_ENABLED", "false").lower()
        if enabled == "false":
            return None
        if enabled != "true":
            raise ValueError("STASH_MCP_API_KEYS_ENABLED must be true or false")
        if os.name != "posix":
            raise APIKeyStoreError("MCP API key storage requires a POSIX filesystem and host.")
        content_dir = content_dir.absolute()
        directory = Path(
            os.environ.get("STASH_MCP_API_KEYS_DIR", content_dir.parent / ".stash-mcp-keys")
        )
        settings = cls(directory, content_dir)
        settings._validate()
        return settings

    def _validate(self) -> None:
        if not self.directory.is_absolute() or ".." in self.directory.parts:
            raise ValueError("STASH_MCP_API_KEYS_DIR must be an absolute path without '..'")
        try:
            key_ancestors = _ancestor_paths(self.directory.resolve())
            content_ancestors = _ancestor_paths(self.content_dir.resolve())
        except (OSError, RuntimeError) as exc:
            raise APIKeyStoreError("Cannot resolve the API key or content directory.") from exc
        aliases_overlap = any(
            _overlap(key_suffix, content_suffix)
            for inode in key_ancestors.keys() & content_ancestors.keys()
            for key_suffix in key_ancestors[inode]
            for content_suffix in content_ancestors[inode]
        )
        if _overlap(self.directory, self.content_dir.absolute()) or aliases_overlap:
            raise ValueError("The API key directory and the content directory must be disjoint.")


@dataclass(frozen=True)
class KeyInfo:
    id: str
    name: str
    owner: str
    created_at: int
    expires_at: int
    revoked_at: int | None


def _private_entry(path: Path, *, directory: bool = False) -> tuple[int, int]:
    info = path.lstat()
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not valid_type
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (not directory and info.st_nlink != 1)
    ):
        raise APIKeyStoreError(
            "The API key store requires an owner-only directory and private regular files."
        )
    return info.st_dev, info.st_ino


def _check_parents(directory: Path) -> None:
    # A writable parent could let another OS user replace the private directory.
    # Sticky system directories such as /tmp protect entries owned by this user.
    # In a rootless mount namespace, the system root can carry the overflow UID.
    trusted_owners = {0, os.geteuid(), Path(directory.anchor).stat().st_uid}
    for parent in directory.parents:
        try:
            info = parent.stat()
        except FileNotFoundError:
            continue  # The service will create missing parents.
        if info.st_uid not in trusted_owners or (
            info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        ):
            raise APIKeyStoreError("An API key store parent permits replacement by another user.")


@contextmanager
def _initialization_lock(directory: Path) -> Iterator[None]:
    # Serialize first creation across processes without another on-disk credential file.
    # Import only on enabled POSIX hosts.
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _valid_text(value: str, maximum: int, label: str) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError(f"{label} must be printable text")
    value = value.strip()
    if not 1 <= len(value) <= maximum:
        raise ValueError(f"{label} must contain 1 to {maximum} characters")
    return value


class APIKeyStore:
    """Use a short-lived SQLite connection per operation; share the instance across threads."""

    def __init__(self, settings: APIKeySettings):
        if os.name != "posix":
            raise APIKeyStoreError("MCP API key storage requires a POSIX filesystem and host.")
        settings._validate()
        try:
            if settings.directory.is_symlink():
                raise APIKeyStoreError("The API key directory must not be a symbolic link.")
            self._directory = settings.directory.resolve()
            _check_parents(self._directory)
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._dir_identity = _private_entry(self._directory, directory=True)
            self._path = self._directory / _DATABASE
            self._uri = self._path.as_uri() + "?mode=rw"
            self._secret: _Secret | None = None
            with _initialization_lock(self._directory):
                self._initialize()
        except OSError as exc:
            raise APIKeyStoreError("Cannot initialize the private API key directory.") from exc

    def _initialize(self) -> None:
        self._check_entries()
        if not self._path.exists() and (self._directory / (_DATABASE + "-journal")).exists():
            raise APIKeyStoreError("The API key database is missing.")
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            new = False
        else:
            os.close(fd)
            new = True

        self._db_identity = _private_entry(self._path)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if new:
                db.execute(
                    "CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), "
                    "secret TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE keys (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                    "owner TEXT NOT NULL, digest BLOB NOT NULL CHECK(typeof(digest)='blob' "
                    "AND length(digest)=32), created_at INTEGER NOT NULL, "
                    "expires_at INTEGER NOT NULL CHECK(typeof(expires_at)='integer'), "
                    "revoked_at INTEGER)"
                )
                db.execute("CREATE INDEX key_owners ON keys(owner, created_at)")
                db.execute("INSERT INTO settings VALUES (1, ?)", (secrets.token_urlsafe(32),))
                db.execute(f"PRAGMA application_id={_APP_ID}")
                db.execute("PRAGMA user_version=1")
            else:
                marker = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if (marker, version) != (_APP_ID, 1):
                    raise APIKeyStoreError("Unrecognized API key database or schema version.")
                db.execute(f"SELECT {_FIELDS}, digest FROM keys LIMIT 0")
            self._secret = _Secret(self._read_secret(db))

    @property
    def session_secret(self) -> str:
        assert self._secret is not None
        return self._secret

    def _check_entries(self) -> None:
        for child in self._directory.iterdir():
            if child.name not in {_DATABASE, _DATABASE + "-journal"}:
                raise APIKeyStoreError("The API key directory must be dedicated to the store.")
            try:
                _private_entry(child)
            except FileNotFoundError:
                if child.name == _DATABASE:
                    raise
                # A concurrent SQLite transaction just removed its rollback journal.

    @staticmethod
    def _read_secret(db: sqlite3.Connection) -> str:
        row = db.execute("SELECT secret FROM settings WHERE id=1").fetchone()
        if row is None or not isinstance(row[0], str) or not _SESSION_SECRET.fullmatch(row[0]):
            raise APIKeyStoreError("The API key database is missing its session binding secret.")
        return row[0]

    def _check_identity(self) -> None:
        if (
            _private_entry(self._directory, directory=True) != self._dir_identity
            or _private_entry(self._path) != self._db_identity
        ):
            raise APIKeyStoreError("The API key store changed on disk. Restart after verification.")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            self._check_identity()
            self._check_entries()
            _check_parents(self._directory)
            with closing(sqlite3.connect(self._uri, uri=True, timeout=10)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                if self._secret is not None and not hmac.compare_digest(
                    self._read_secret(db), self._secret
                ):
                    raise APIKeyStoreError("The API key database identity changed.")
                yield db
                self._check_identity()
        except (OSError, sqlite3.Error) as exc:
            raise APIKeyStoreError("The private API key store is unavailable.") from exc

    def create(self, name: str, *, owner: str, days: int = 90) -> tuple[KeyInfo, str]:
        name = _valid_text(name, 100, "Key name")
        owner = _valid_text(owner, 512, "Key owner")
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("Key lifetime must be an integer from 1 to 365 days")
        key_id = secrets.token_hex(16)
        token = _Secret(f"{API_KEY_PREFIX}{key_id}.{secrets.token_urlsafe(32)}")
        digest = hashlib.sha256(token.encode("ascii")).digest()
        created = _now()
        expires = created + days * 86400
        with self._connection() as db:
            db.execute(
                "INSERT INTO keys(id, name, owner, digest, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key_id, name, owner, digest, created, expires),
            )
        return KeyInfo(key_id, name, owner, created, expires, None), token

    def list_keys(self, *, owner: str | None = None) -> list[KeyInfo]:
        query = f"SELECT {_FIELDS} FROM keys"
        args = ()
        if owner is not None:
            query += " WHERE owner=?"
            args = (owner,)
        with self._connection() as db:
            rows = db.execute(query + " ORDER BY created_at DESC, rowid DESC", args).fetchall()
        return [KeyInfo(*row) for row in rows]

    def revoke(self, id: str, *, owner: str | None = None) -> bool:
        if not isinstance(id, str) or not _KEY_ID.fullmatch(id):
            return False
        statement = "UPDATE keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL"
        args = (_now(), id)
        if owner is not None:
            statement += " AND owner=?"
            args += (owner,)
        with self._connection() as db:
            return db.execute(statement, args).rowcount == 1

    def verify(self, token: str) -> KeyInfo | None:
        match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
        if not match:
            return None
        digest = hashlib.sha256(token.encode("ascii")).digest()
        with self._connection() as db:
            row = db.execute(
                f"SELECT {_FIELDS}, digest FROM keys WHERE id=?", (match[1],)
            ).fetchone()
        stored = row[-1] if row else bytes(32)
        if not isinstance(stored, bytes) or len(stored) != 32:
            raise APIKeyStoreError("Invalid API key record.")
        if not hmac.compare_digest(digest, stored) or row is None:
            return None
        key = KeyInfo(*row[:-1])
        if not isinstance(key.expires_at, int):
            raise APIKeyStoreError("Invalid API key expiration.")
        return key if key.revoked_at is None and key.expires_at > _now() else None

    def is_active(self, id: str) -> bool:
        if not isinstance(id, str) or not _KEY_ID.fullmatch(id):
            return False
        with self._connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM keys WHERE id=? AND revoked_at IS NULL "
                    "AND typeof(expires_at)='integer' AND expires_at>?",
                    (id, _now()),
                ).fetchone()
                is not None
            )
