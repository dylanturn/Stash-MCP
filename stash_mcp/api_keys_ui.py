"""Personal MCP API key management through authenticated browser sessions."""

import asyncio
import hmac
import html
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.responses import HTMLResponse, RedirectResponse

from .api_keys import APIKeyStoreError, owner_for_subject
from .ui import _page

if TYPE_CHECKING:
    from .api_keys import APIKeyStore, KeyInfo
    from .oauth_ui import BrowserOIDC

_PATH = "/ui/api-keys"
_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
}


def _stamp(timestamp: int) -> str:
    date = datetime.fromtimestamp(timestamp, tz=UTC)
    return f'<time datetime="{date.isoformat()}">{date:%Y-%m-%d %H:%M} UTC</time>'


def _screen(title: str, content: str, *, status: int = 200) -> HTMLResponse:
    center = (
        '<main class="key-manager"><nav class="breadcrumbs" aria-label="Breadcrumb">'
        '<a href="/ui/browse/">Browse files</a></nav>'
        f"<h1>{html.escape(title)}</h1>{content}</main>"
    )
    return HTMLResponse(
        _page(title, "", center, oauth_enabled=True, api_keys_enabled=True, interactive=False),
        headers=_HEADERS,
        status_code=status,
    )


def _hidden_csrf(csrf: str) -> str:
    return f'<input type="hidden" name="csrf_token" value="{html.escape(csrf)}">'


def _key_row(info: "KeyInfo", csrf_input: str, now: float) -> str:
    name = html.escape(info.name)
    action = ""
    if info.revoked_at is not None:
        status = "Revoked " + _stamp(info.revoked_at)
    elif info.expires_at <= now:
        status = "Expired " + _stamp(info.expires_at)
    else:
        status = "Expires " + _stamp(info.expires_at)
        target = _PATH + "/" + quote(info.id, safe="") + "/revoke"
        action = (
            f'<details><summary aria-label="Revoke {name}">Revoke</summary>'
            f'<form method="post" action="{html.escape(target)}">{csrf_input}'
            '<button class="btn btn-discard" type="submit" '
            f'aria-label="Confirm revocation of {name}">'
            "Confirm revocation</button></form></details>"
        )
    return (
        f'<li class="change-card key-row"><div><strong>{name}</strong> '
        f'<code class="commit-id">{html.escape(info.id)}</code>'
        f'<p class="change-meta">Created {_stamp(info.created_at)} · {status}</p>'
        f"</div>{action}</li>"
    )


def _reject(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail, headers=_HEADERS)


async def _store_call(operation, *args, **kwargs):
    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    except APIKeyStoreError:
        raise _reject(503, "The API key store is unavailable.") from None


def build_key_router(browser: "BrowserOIDC", store: "APIKeyStore") -> APIRouter:
    """Mount only when OAuth for browser sessions and MCP API keys are both enabled."""
    router = APIRouter(include_in_schema=False)

    async def browser_owner(request: Request) -> str:
        subject = browser.principal(request)
        if subject is None:
            raise _reject(403, "Sign in to Stash to manage personal API keys.")
        origins = request.headers.getlist("origin")
        if (request.method == "POST" or origins) and origins != [browser.settings.public_base_url]:
            raise _reject(403, "This request must come from the Stash origin.")
        return owner_for_subject(browser.settings.issuer, subject)

    async def read_form(request: Request, fields: set[str]) -> dict[str, str]:
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            raise _reject(415, "Submit this request using the key management form.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise _reject(413, "The submitted form is too large.")
            body.extend(chunk)
        try:
            pairs = parse_qsl(
                body.decode(),
                strict_parsing=True,
                keep_blank_values=True,
                max_num_fields=len(fields) + 1,
                errors="strict",
            )
        except (ValueError, UnicodeError):
            raise _reject(400, "Invalid key management form.") from None
        form = dict(pairs)
        expected = browser.logout_csrf(request)
        given = form.pop("csrf_token", "")
        if not expected or not hmac.compare_digest(expected.encode(), given.encode()):
            raise _reject(403, "Reload the key management page and try again.")
        if len(pairs) != len(fields) + 1 or set(form) != fields:
            raise _reject(400, "Invalid key management form.")
        return form

    @router.get(_PATH, response_class=HTMLResponse)
    async def list_keys(request: Request, owner: str = Depends(browser_owner)):
        csrf = browser.logout_csrf(request)
        if not csrf:
            raise _reject(403, "Sign in to Stash to manage personal API keys.")
        csrf_input = _hidden_csrf(csrf)
        keys = await _store_call(store.list_keys, owner=owner)
        now = time.time()
        listing = (
            '<ul class="key-items">'
            + "".join(_key_row(key, csrf_input, now) for key in keys)
            + "</ul>"
            if keys
            else '<p class="history-empty">You haven’t created any keys yet.</p>'
        )
        return _screen(
            "MCP API keys",
            "<p>Connect an MCP client using a personal key as its bearer token.</p>"
            '<section class="change-card"><h2>Create a key</h2>'
            f'<form class="key-form" method="post" action="{_PATH}" autocomplete="off">{csrf_input}'
            '<label>Name<input class="path-input" name="name" required maxlength="100" '
            'placeholder="e.g. Work laptop"></label>'
            '<label>Lifetime in days<input class="path-input" type="number" name="days" '
            'value="90" min="1" max="365" required></label>'
            '<button class="btn btn-save" type="submit">Create key</button></form></section>'
            f"<section><h2>Your keys</h2>{listing}</section>",
        )

    @router.post(_PATH, response_class=HTMLResponse)
    async def create_key(request: Request, owner: str = Depends(browser_owner)):
        form = await read_form(request, {"name", "days"})
        name, days = form["name"].strip(), form["days"]
        if not name.isprintable() or not 1 <= len(name) <= 100:
            raise _reject(400, "Use a name of 1 to 100 printable characters.")
        if not (days.isascii() and days.isdecimal() and len(days) <= 3 and 1 <= int(days) <= 365):
            raise _reject(400, "Choose a lifetime from 1 to 365 days.")
        info, secret = await _store_call(store.create, name, owner=owner, days=int(days))
        return _screen(
            "MCP API key created",
            f"<p><strong>{html.escape(info.name)}</strong> expires {_stamp(info.expires_at)}.</p>"
            "<section><h2>Copy your key</h2><p>Save it in your MCP client or password manager. "
            "This is the only time Stash displays the key.</p>"
            '<pre class="meta-field-path key-secret">'
            f'<code>{html.escape(secret)}</code></pre></section>'
            f'<a class="history-back" href="{_PATH}">Back to your keys</a>',
            status=201,
        )

    @router.post(_PATH + "/{key_id}/revoke")
    async def revoke_key(request: Request, key_id: str, owner: str = Depends(browser_owner)):
        await read_form(request, set())
        if len(key_id) > 128 or not await _store_call(store.revoke, key_id, owner=owner):
            raise _reject(404, "Key unavailable.")
        return RedirectResponse(_PATH, status_code=303, headers=_HEADERS)

    return router
