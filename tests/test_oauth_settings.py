"""Configuration contracts for the optional HTTP OAuth server."""

import os

import pytest

from stash_mcp.oauth_settings import OAuthSettings


@pytest.fixture(autouse=True)
def clean_oauth_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("STASH_OAUTH_"):
            monkeypatch.delenv(key)


@pytest.fixture
def enabled(monkeypatch):
    settings = {
        "ENABLED": "true",
        "ISSUER": "https://id.example/tenants/stash/",
        "PUBLIC_BASE_URL": "https://stash.example/",
        "CLIENT_ID": "stash-web",
        "CLIENT_SECRET": "confidential-client-test",
        "SESSION_SECRET": "sufficient-length-for-this-test-123",
    }
    for key, value in settings.items():
        monkeypatch.setenv("STASH_OAUTH_" + key, value)


def test_authentication_defaults_off(monkeypatch):
    assert OAuthSettings.from_env() is None
    monkeypatch.setenv("STASH_OAUTH_ENABLED", "False")
    assert OAuthSettings.from_env() is None


@pytest.mark.parametrize("value", ["", "ture", "yes", "0"])
def test_invalid_flag_fails_closed(value, monkeypatch):
    monkeypatch.setenv("STASH_OAUTH_ENABLED", value)
    with pytest.raises(ValueError, match="STASH_OAUTH_ENABLED"):
        OAuthSettings.from_env()


def test_default_resource_and_scopes_preserve_exact_issuer(enabled):
    config = OAuthSettings.from_env()
    assert config.issuer == "https://id.example/tenants/stash/"
    assert config.public_base_url == "https://stash.example"
    assert config.audience == "https://stash.example/mcp"
    assert config.scopes == ()
    assert config.token_auth_method is None
    assert config.client_secret not in repr(config)
    assert config.session_secret not in repr(config)


def test_resource_override_and_repeated_scopes(enabled, monkeypatch):
    monkeypatch.setenv("STASH_OAUTH_AUDIENCE", "api://stash-api")
    monkeypatch.setenv("STASH_OAUTH_SCOPES", "stash.read  stash.write stash.read")
    config = OAuthSettings.from_env()
    assert config.audience == "api://stash-api"
    assert config.scopes == ("stash.read", "stash.write")


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
def test_browser_client_authentication_method(enabled, monkeypatch, method):
    monkeypatch.setenv("STASH_OAUTH_TOKEN_AUTH_METHOD", method)
    assert OAuthSettings.from_env().token_auth_method == method


@pytest.mark.parametrize(
    ("authority", "expected"),
    [
        ("BÜCHER.example:443", "xn--bcher-kva.example"),
        ("xn--bcher-kva.example:8443", "xn--bcher-kva.example:8443"),
        ("[2001:db8:0::1]:9443", "[2001:db8::1]:9443"),
        ("127.0.0.1", "127.0.0.1"),
    ],
)
def test_public_https_authority_is_canonical(enabled, monkeypatch, authority, expected):
    monkeypatch.setenv("STASH_OAUTH_PUBLIC_BASE_URL", f"https://{authority}/")
    config = OAuthSettings.from_env()
    assert config.public_base_url == f"https://{expected}"
    assert config.audience == f"https://{expected}/mcp"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ISSUER", "http://identity.example"),
        ("ISSUER", "https://user@id.example"),
        ("ISSUER", "https://id.example/path?"),
        ("ISSUER", "https://id.example/#fragment"),
        ("ISSUER", "https://*.example"),
        ("ISSUER", "https://id.example:bad"),
        ("PUBLIC_BASE_URL", "https://stash.example/subpath"),
        ("PUBLIC_BASE_URL", "https://stash.example:65536"),
        ("PUBLIC_BASE_URL", "https://stash.example:bad"),
        ("PUBLIC_BASE_URL", 'https://stash"broken.example'),
        ("PUBLIC_BASE_URL", "https://<stash>.example"),
        ("PUBLIC_BASE_URL", "https://xn--a.example"),
        ("PUBLIC_BASE_URL", "https://127.0.0.999"),
        ("PUBLIC_BASE_URL", "https://127.1"),
        ("PUBLIC_BASE_URL", "https://[::1]suffix"),
        ("PUBLIC_BASE_URL", "https://user:private-only@example.org"),
        ("PUBLIC_BASE_URL", "https://stash.example\\path"),
        ("CLIENT_ID", ""),
        ("CLIENT_SECRET", "    "),
        ("SESSION_SECRET", "short"),
        ("AUDIENCE", "stash-web"),
        ("AUDIENCE", "stash one"),
        ("SCOPES", 'stash."read"'),
        ("SCOPES", "read\nwrite"),
        ("TOKEN_AUTH_METHOD", "private_key_jwt"),
        ("TOKEN_AUTH_METHOD", ""),
    ],
)
def test_invalid_settings_report_the_variable_only(enabled, monkeypatch, name, value):
    key = "STASH_OAUTH_" + name
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key) as error:
        OAuthSettings.from_env()
    if value.strip():
        assert value not in str(error.value)
