"""Exercise the on-disk API key store using independent instances and real SQLite."""

import hashlib
import os
import secrets
import shutil
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from stash_mcp import api_keys
from stash_mcp.api_keys import API_KEY_PREFIX, APIKeySettings, APIKeyStore, APIKeyStoreError


@pytest.fixture
def settings(tmp_path):
    if os.name != "posix":
        pytest.skip("The key store requires POSIX file modes")
    return APIKeySettings(tmp_path / "keys", tmp_path / "content")


def test_disabled_ignores_key_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("STASH_MCP_API_KEYS_ENABLED", raising=False)
    monkeypatch.setenv("STASH_MCP_API_KEYS_DIR", "unused")
    assert APIKeySettings.from_env(tmp_path / "content") is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("value", ["", "1", "yes", "false ", "unexpected"])
def test_rejects_invalid_switch(tmp_path, monkeypatch, value):
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", value)
    with pytest.raises(ValueError, match="must be true or false"):
        APIKeySettings.from_env(tmp_path / "content")


def test_default_directory_and_disjoint_roots(tmp_path, settings, monkeypatch):
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", "TRUE")
    monkeypatch.delenv("STASH_MCP_API_KEYS_DIR", raising=False)
    assert APIKeySettings.from_env(settings.content_dir).directory == tmp_path / ".stash-mcp-keys"
    settings.content_dir.mkdir()
    alias = tmp_path / "content-alias"
    alias.symlink_to(settings.content_dir)
    for directory in (
        settings.content_dir,
        settings.content_dir / "nested",
        tmp_path,
        alias,
        alias / "nested",
        Path("relative"),
        settings.directory / ".." / "keys",
    ):
        monkeypatch.setenv("STASH_MCP_API_KEYS_DIR", str(directory))
        with pytest.raises(ValueError):
            APIKeySettings.from_env(settings.content_dir)


def test_bind_mount_identity_of_existing_ancestors(settings, tmp_path, monkeypatch):
    # Simulate two mountpoints exposing the same directory inode. Deeper, as-yet
    # uncreated child paths must compare relative to their shared directory inode.
    settings.directory.mkdir()
    mount = tmp_path / "mount"
    mount.mkdir()
    original_stat = Path.stat

    def mount_stat(path, *args, **kwargs):
        return original_stat(settings.directory if path == mount else path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", mount_stat)
    for content in (mount, mount / "docs"):
        with pytest.raises(ValueError, match="disjoint"):
            APIKeySettings(settings.directory, content)._validate()
        with pytest.raises(ValueError, match="disjoint"):
            APIKeySettings(content, settings.directory)._validate()
    APIKeySettings(settings.directory / "keys", mount / "docs")._validate()


def test_key_lifecycle_and_persistence(settings, monkeypatch):
    monkeypatch.setattr(api_keys, "_now", lambda: 1_000)
    store = APIKeyStore(settings)
    alice, token = store.create("  Work laptop  ", owner="alice", days=365)
    bob, other_token = store.create("Device", owner="bob")
    assert alice.name == "Work laptop"
    assert alice.created_at == 1_000 and alice.expires_at == 1_000 + 365 * 86400
    assert bob.expires_at == 1_000 + 90 * 86400
    assert token.startswith(API_KEY_PREFIX + alice.id + ".") and token != other_token
    assert store.list_keys() == [bob, alice] and store.list_keys(owner="alice") == [alice]
    assert store.list_keys(owner="unknown") == []
    assert store.verify(token) == alice and store.is_active(alice.id)
    for wrong in (
        "",
        token + "0",
        token.upper(),
        token.replace(alice.id, bob.id),
        token.replace(alice.id, "0" * 32),
    ):
        assert store.verify(wrong) is None
    assert not store.revoke(alice.id, owner="bob")
    restart = APIKeyStore(settings)
    assert restart.session_secret == store.session_secret
    assert restart.verify(token) == alice
    assert restart.revoke(alice.id, owner="alice")
    assert not store.is_active(alice.id) and store.verify(token) is None
    assert not store.revoke(alice.id) and not store.revoke("missing")
    assert store.list_keys(owner="alice")[0].revoked_at == 1_000
    monkeypatch.setattr(api_keys, "_now", lambda: bob.expires_at - 1)
    assert store.verify(other_token) == bob
    monkeypatch.setattr(api_keys, "_now", lambda: bob.expires_at)
    assert store.verify(other_token) is None and not store.is_active(bob.id)
    assert store.list_keys(owner="bob") == [bob]


def test_private_storage_and_redacted_representation(settings):
    store = APIKeyStore(settings)
    record, token = store.create("worker", owner="operator")
    (path,) = settings.directory.iterdir()
    assert stat.S_IMODE(settings.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert token.encode() not in path.read_bytes()
    with closing(sqlite3.connect(path)) as db:
        (digest,) = db.execute("SELECT digest FROM keys WHERE id=?", (record.id,)).fetchone()
    assert digest == hashlib.sha256(token.encode()).digest()
    assert token not in repr((token, record, store, store.list_keys()))
    assert store.session_secret not in repr((store, vars(store), store.session_secret))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("name", "  "),
        ("name", "x" * 101),
        ("name", "bad\nname"),
        ("owner", ""),
        ("owner", "x" * 513),
        ("days", True),
        ("days", 0),
        ("days", 366),
        ("days", 1.5),
    ],
)
def test_invalid_creation_is_atomic(settings, field, value):
    store = APIKeyStore(settings)
    args = {"name": "work", "owner": "tester", "days": 1, field: value}
    with pytest.raises(ValueError):
        store.create(**args)
    assert store.list_keys() == []


@pytest.mark.parametrize(
    "unsafe",
    [
        "public-dir",
        "public-file",
        "nondedicated",
        "dir-link",
        "db-link",
        "hardlink",
        "orphan-journal",
        "unrecognized",
        "truncated",
        "writable-parent",
    ],
)
def test_refuses_unsafe_store(settings, tmp_path, unsafe):
    directory = settings.directory
    directory.mkdir(mode=0o700)
    path = directory / "api-keys.sqlite3"
    if unsafe == "public-dir":
        directory.chmod(0o755)
    elif unsafe == "public-file":
        path.touch()
        path.chmod(0o644)
    elif unsafe == "nondedicated":
        (directory / "notes").touch(mode=0o600)
    elif unsafe == "dir-link":
        real_directory = tmp_path / "real"
        directory.rename(real_directory)
        directory.symlink_to(real_directory)
    elif unsafe in {"db-link", "hardlink"}:
        another = tmp_path / "other"
        another.touch(mode=0o600)
        if unsafe == "db-link":
            path.symlink_to(another)
        else:
            os.link(another, path)
    elif unsafe == "orphan-journal":
        (directory / "api-keys.sqlite3-journal").touch(mode=0o600)
    elif unsafe == "unrecognized":
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE unrelated (some_data TEXT)")
    elif unsafe == "truncated":
        path.touch(mode=0o600)
    else:
        tmp_path.chmod(0o777)
    with pytest.raises(APIKeyStoreError):
        APIKeyStore(settings)
    assert not (directory / "api-keys.sqlite3").exists() or unsafe in {
        "public-file",
        "db-link",
        "hardlink",
        "unrecognized",
        "truncated",
    }


@pytest.mark.parametrize("change", ["deleted", "replaced", "identity", "permissions", "directory"])
def test_running_service_refuses_missing_or_changed_store(settings, tmp_path, change):
    store = APIKeyStore(settings)
    key, token = store.create("reader", owner="operator")
    (path,) = settings.directory.iterdir()
    if change == "deleted":
        path.unlink()
    elif change == "replaced":
        replacement = tmp_path / "copy"
        shutil.copy2(path, replacement)
        replacement.replace(path)
    elif change == "identity":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE settings SET secret=?", (secrets.token_urlsafe(32),))
    elif change == "permissions":
        path.chmod(0o640)
    else:
        settings.directory.rename(tmp_path / "old")
        APIKeyStore(settings)
    with pytest.raises(APIKeyStoreError):
        store.verify(token)
    with pytest.raises(APIKeyStoreError):
        store.is_active(key.id)
    with pytest.raises(APIKeyStoreError):
        store.create("another", owner="name")
    if change == "deleted":
        assert not path.exists()


def test_concurrent_clients_share_registry_and_revoke_once(settings):
    def create(idx):
        store = APIKeyStore(settings)
        key, token = store.create(f"device-{idx}", owner="operator")
        return store, key, token

    with ThreadPoolExecutor(max_workers=8) as pool:
        created = list(pool.map(create, range(16)))
        store, key, token = created[0]
        assert len({client.session_secret for client, _, _ in created}) == 1
        assert len({record.id for _, record, _ in created}) == 16
        assert len(store.list_keys()) == 16
        assert all(store.verify(value) == record for _, record, value in created)
        revoked = list(pool.map(lambda item: item[0].revoke(key.id), created))
        assert sum(revoked) == 1 and store.verify(token) is None
