"""API key validity while Streamable HTTP responses remain connected."""

import time
from unittest.mock import AsyncMock

import anyio
import pytest

from stash_mcp import oauth_mcp_sessions
from stash_mcp.oauth_mcp_sessions import BoundMCPSessions

_SSE = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
}
_EOF = {"type": "http.response.body", "body": b""}


def chunk(body):
    return {"type": "http.response.body", "body": body, "more_body": True}


async def serve(app, sink, *, method="GET", stateful=True, is_active=None, expires_at=None):
    async def receive():
        await anyio.sleep_forever()

    await BoundMCPSessions("example-secret").handle(
        app,
        {"type": "http", "headers": [], "method": method},
        receive,
        sink,
        issuer="local-api-keys",
        subject="example",
        expires_at=time.time() + 60 if expires_at is None else expires_at,
        is_active=is_active,
        stateful=stateful,
    )


@pytest.mark.parametrize("stateful", (True, False))
async def test_each_event_checks_revocation_and_closes_once(stateful):
    active = True
    output = []

    async def check():
        return active

    async def stream(scope, receive, send):
        nonlocal active
        await send(_SSE)
        await send(chunk(b"event one"))
        active = False
        await send(chunk(b"event two"))
        await send(_EOF)

    async def capture(message):
        output.append(message)

    await serve(stream, capture, stateful=stateful, is_active=check)
    assert output == [_SSE, chunk(b"event one"), _EOF]


@pytest.mark.parametrize("outcome", ["revoked", "unavailable", "stalled", "expired"])
async def test_idle_subscription_closes_and_releases_handler(monkeypatch, outcome):
    assert oauth_mcp_sessions._REVOCATION_INTERVAL <= 5
    monkeypatch.setattr(oauth_mcp_sessions, "_REVOCATION_INTERVAL", 0.02)
    output = []
    released = anyio.Event()

    async def stream(scope, receive, send):
        try:
            await send(_SSE)
            await anyio.sleep_forever()
        finally:
            released.set()

    async def capture(message):
        output.append(message)

    async def check():
        if outcome == "unavailable":
            raise OSError("Store unavailable")
        if outcome == "stalled":
            await anyio.sleep_forever()
        return outcome == "expired"

    expires_at = time.time() + 0.05 if outcome == "expired" else None
    with anyio.fail_after(2):
        await serve(stream, capture, is_active=check, expires_at=expires_at)
    assert output == [_SSE, _EOF]
    assert released.is_set()


async def test_previously_accepted_post_finishes_after_revocation(monkeypatch):
    monkeypatch.setattr(oauth_mcp_sessions, "_REVOCATION_INTERVAL", 0.02)
    output = []
    closed = anyio.Event()
    completed = anyio.Event()
    active = True

    async def stream(scope, receive, send):
        nonlocal active
        await send(_SSE)
        await send(chunk(b"started"))
        active = False
        await closed.wait()
        completed.set()
        await send(chunk(b"private result"))
        await send(_EOF)

    async def check():
        return active

    async def capture(message):
        output.append(message)
        if message == _EOF:
            closed.set()

    with anyio.fail_after(2):
        await serve(stream, capture, method="POST", is_active=check)
    assert completed.is_set()
    assert output == [_SSE, chunk(b"started"), _EOF]


async def test_no_extra_queries_for_regular_response():
    check = AsyncMock(return_value=True)
    output = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def capture(message):
        output.append(message)

    await serve(app, capture, method="POST", is_active=check)
    check.assert_not_awaited()
    assert output[-1]["body"] == b"ok"
