"""Operator CLI output and lifecycle tests with isolated key stores."""

import json
import time
from types import SimpleNamespace

import pytest

from stash_mcp.api_keys import APIKeySettings, APIKeyStore, owner_for_subject
from stash_mcp.api_keys_cli import main
from stash_mcp.config import Config


@pytest.fixture
def content(tmp_path, monkeypatch):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    monkeypatch.setattr(Config, "CONTENT_DIR", content_dir)
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", "true")
    monkeypatch.delenv("STASH_MCP_API_KEYS_DIR", raising=False)
    return content_dir


def test_operator_create_list_revoke(content, capsys):
    started = int(time.time())
    assert main(["create", "--name", "CI agent"]) == 0
    created = capsys.readouterr()
    (token,) = created.out.splitlines()
    store = APIKeyStore(APIKeySettings.from_env(content))
    (info,) = store.list_keys()
    assert info.owner == "operator"
    assert info.name == "CI agent"
    assert started + 90 * 86400 <= info.expires_at <= time.time() + 90 * 86400
    assert info.id in created.err
    assert token and token not in created.err

    # Both operator and user-created keys are visible to the local operator.
    other, other_token = store.create("Web key", owner="provider:user", days=1)
    assert main(["list"]) == 0
    listed = capsys.readouterr()
    assert not listed.err
    assert info.id in listed.out and other.id in listed.out
    assert '"CI agent"\t"operator"' in listed.out
    assert '"Web key"\t"provider:user"' in listed.out
    assert listed.out.count("\tactive\n") == 2
    assert token not in listed.out and other_token not in listed.out

    assert main(["revoke", other.id]) == 0
    revoked = capsys.readouterr()
    assert not revoked.out and other_token not in revoked.err
    assert store.list_keys(owner="provider:user")[0].revoked_at is not None
    assert main(["revoke", other.id]) != 0
    assert not capsys.readouterr().out
    assert main(["list"]) == 0
    assert "\trevoked\n" in capsys.readouterr().out


@pytest.mark.parametrize("days", ["0", "366"])
def test_invalid_lifetime_never_prints_a_key(content, days, capsys):
    assert main(["create", "--name", "Unissued", "--days", days]) != 0
    output = capsys.readouterr()
    assert not output.out and output.err
    assert not APIKeyStore(APIKeySettings.from_env(content)).list_keys()


@pytest.mark.parametrize("enabled", ["false", "tru"])
def test_disabled_or_invalid_configuration_creates_no_store(content, monkeypatch, capsys, enabled):
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", enabled)
    assert main(["create", "--name", "Unissued"]) != 0
    result = capsys.readouterr()
    assert not result.out and "STASH_MCP_API_KEYS_ENABLED" in result.err
    assert not (content.parent / ".stash-mcp-keys").exists()


def test_listing_escapes_untrusted_terminal_text(content, monkeypatch, capsys):
    key = SimpleNamespace(
        id="public-id",
        name="two\nlines",
        owner="subject\x1b[0m\u202e",
        created_at=1,
        expires_at=2,
        revoked_at=None,
    )
    monkeypatch.setattr(APIKeyStore, "list_keys", lambda self, *, owner=None: [key])
    assert main(["list"]) == 0
    header, row = capsys.readouterr().out.splitlines()
    assert "STATUS" in header
    assert json.dumps(key.name) in row and json.dumps(key.owner) in row
    assert not any(c in row for c in ("\x1b", "\u202e"))
    assert row.endswith("\texpired")


def test_subject_filter_matches_only_web_keys_for_configured_issuer(content, monkeypatch, capsys):
    issuer = "https://id.example/realm"
    store = APIKeyStore(APIKeySettings.from_env(content))
    current, _ = store.create("Current", owner=owner_for_subject(issuer, "user-1"))
    previous, _ = store.create("Old issuer", owner=owner_for_subject(issuer + "-old", "user-1"))
    other, _ = store.create("Other user", owner=owner_for_subject(issuer, "user-2"))
    operator, _ = store.create("Local", owner="operator")
    monkeypatch.delenv("STASH_OAUTH_ISSUER", raising=False)
    assert main(["list", "--subject", "user-1"]) != 0
    error = capsys.readouterr()
    assert "STASH_OAUTH_ISSUER" in error.err and not error.out
    assert main(["list"]) == 0
    assert operator.id in capsys.readouterr().out

    monkeypatch.setenv("STASH_OAUTH_ISSUER", issuer)
    assert main(["list", "--subject", "user-1"]) == 0
    output = capsys.readouterr().out
    assert current.id in output
    assert not any(key.id in output for key in (previous, other, operator))
