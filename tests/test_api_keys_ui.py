"""Browser-session-only key management with real cookie and persistent store boundaries."""

import json
import time

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from stash_mcp.api_keys import APIKeySettings, APIKeyStore
from stash_mcp.api_keys_ui import build_key_router, owner_for_subject
from stash_mcp.filesystem import FileSystem
from stash_mcp.oauth_settings import OAuthSettings
from stash_mcp.oauth_ui import SESSION_COOKIE, BrowserOIDC
from stash_mcp.ui import create_ui_router

ORIGIN = "https://stash.example"
ISSUER = "https://identity.example"
PATH = "/ui/api-keys"


@pytest.fixture
def portal(tmp_path, monkeypatch):
    content = tmp_path / "content"
    content.mkdir()
    monkeypatch.setenv("STASH_MCP_API_KEYS_ENABLED", "true")
    monkeypatch.setenv("STASH_MCP_API_KEYS_DIR", str(tmp_path / "state"))
    settings = APIKeySettings.from_env(content)
    store = APIKeyStore(settings)
    oauth = OAuthSettings(
        issuer=ISSUER,
        public_base_url=ORIGIN,
        audience=ORIGIN + "/mcp",
        client_id="ui",
        client_secret="fixture",
        session_secret="local-fixture-secret" * 2,
    )
    browser = BrowserOIDC(oauth, None)
    app = FastAPI()
    app.include_router(build_key_router(browser, store))

    def client(subject=None):
        client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
        if subject is not None:
            session = {"sub": subject, "until": int(time.time()) + 600, "csrf": "csrf-" + subject}
            cookie = browser._session.encrypt(json.dumps(session).encode()).decode()
            client.cookies.set(SESSION_COOKIE, cookie, domain="stash.example", path="/")
        return client

    return client, store


def form(client):
    response = client.get(PATH)
    assert response.status_code == 200
    markup = BeautifulSoup(response.text, "html.parser")
    return {"csrf_token": markup.select_one("form.key-form [name=csrf_token]")["value"]}


def create(client, name="Work laptop", days="30"):
    response = client.post(
        PATH, data={**form(client), "name": name, "days": days}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 201
    return response


def test_management_discloses_new_secret_only_in_create_response(portal):
    client, store = portal
    alice = client("alice")
    created = create(alice, name='Office <laptop> "A"')
    markup = BeautifulSoup(created.text, "html.parser")
    secret = markup.select_one(".key-secret").get_text()
    assert secret and secret not in str(created.headers)
    assert secret not in "".join(a["href"] for a in markup.select("a[href]"))
    assert markup.find("script") is None and markup.find("laptop") is None
    for page in (created, alice.get(PATH)):
        assert page.headers["Cache-Control"] == "no-store"
        assert page.headers["X-Frame-Options"] == "DENY"
        assert "default-src 'none'" in page.headers["Content-Security-Policy"]
        assert page.headers["Referrer-Policy"] == "same-origin"

    (row,) = store.list_keys(owner=owner_for_subject(ISSUER, "alice"))
    assert row.expires_at - row.created_at == 30 * 86400
    listing = alice.get(PATH)
    assert secret not in listing.text
    key = BeautifulSoup(listing.text, "html.parser").select_one(".key-items li")
    assert row.name in key.get_text()
    confirmation = key.select_one("form")
    assert confirmation["action"] == f"{PATH}/{row.id}/revoke"
    assert alice.get(confirmation["action"]).status_code == 405
    revoked = alice.post(confirmation["action"], data=form(alice), headers={"Origin": ORIGIN})
    assert revoked.status_code == 303 and revoked.headers["Location"] == PATH
    assert "Revoked " in alice.get(PATH).text


def test_only_signed_in_cookie_owner_can_list_create_or_revoke(portal):
    client, store = portal
    alice, bob, anonymous = client("alice"), client("bob"), client()
    create(alice, name="Alice client")
    (key,) = store.list_keys(owner=owner_for_subject(ISSUER, "alice"))
    revoke = f"{PATH}/{key.id}/revoke"
    bearer = {"Authorization": "Bearer unrelated-fixture", "Origin": ORIGIN}
    assert anonymous.get(PATH, headers=bearer).status_code == 403
    assert anonymous.post(PATH, data=form(alice), headers=bearer).status_code == 403
    assert anonymous.post(revoke, data=form(alice), headers=bearer).status_code == 403
    assert key.name not in bob.get(PATH, headers=bearer).text
    assert bob.post(revoke, data=form(bob), headers=bearer).status_code == 404
    assert bob.post(f"{PATH}/unknown/revoke", data=form(bob), headers=bearer).status_code == 404
    assert bob.post(revoke, data=form(alice), headers=bearer).status_code == 403
    assert store.list_keys(owner=owner_for_subject(ISSUER, "alice"))[0].revoked_at is None
    assert (
        alice.post(
            PATH,
            data={**form(alice), "name": "x", "days": 1, "owner": owner_for_subject(ISSUER, "bob")},
            headers=bearer,
        ).status_code
        == 400
    )
    assert not store.list_keys(owner=owner_for_subject(ISSUER, "bob"))
    assert owner_for_subject(ISSUER, "alice") != owner_for_subject(ISSUER + "/other", "alice")


@pytest.mark.parametrize("origin", [None, "null", "https://other.example"])
def test_mutations_require_exact_trusted_origin(portal, origin):
    client, store = portal
    alice = client("alice")
    create(alice)
    owner = owner_for_subject(ISSUER, "alice")
    (key,) = store.list_keys(owner=owner)
    headers = {"Origin": origin} if origin is not None else {}
    assert (
        alice.post(
            PATH,
            data={**form(alice), "name": "x", "days": 30},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        alice.post(f"{PATH}/{key.id}/revoke", data=form(alice), headers=headers).status_code == 403
    )
    assert store.list_keys(owner=owner) == [key]


def test_input_limits_and_csrf_validation(portal):
    client, store = portal
    alice = client("alice")
    headers = {"Origin": ORIGIN}
    valid = {**form(alice), "name": "client", "days": 7}
    for bad in [
        {"name": " "},
        {"name": "x" * 101},
        {"days": 366},
        {"days": 0},
        {"days": "1e2"},
        {"name": "line\nbreak"},
    ]:
        assert alice.post(PATH, data={**valid, **bad}, headers=headers).status_code == 400
    assert alice.post(PATH, data={**valid, "csrf_token": ""}, headers=headers).status_code == 403
    assert alice.post(PATH, json=valid, headers=headers).status_code == 415
    assert alice.post(PATH, data={**valid, "name": "x" * 4097}, headers=headers).status_code == 413
    assert not store.list_keys(owner=owner_for_subject(ISSUER, "alice"))


@pytest.mark.parametrize("oauth,keys", [(False, False), (True, False), (False, True), (True, True)])
def test_toolbar_link_requires_both_features(tmp_path, oauth, keys):
    app = FastAPI()
    app.include_router(
        create_ui_router(FileSystem(tmp_path), oauth_enabled=oauth, api_keys_enabled=keys)
    )
    with TestClient(app) as client:
        page = BeautifulSoup(client.get("/ui/browse/").text, "html.parser")
        link = page.select_one('header.top-bar a[href="/ui/api-keys"]')
        assert bool(link) is (oauth and keys)
        if link:
            assert link.get_text() == "MCP API keys"
