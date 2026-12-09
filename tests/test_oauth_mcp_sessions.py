"""OAuth principal binding at the real MCP Streamable HTTP boundary."""

import time
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from fastmcp import FastMCP

from stash_mcp.oauth_mcp_sessions import BoundMCPSessions

_ACCEPT = "application/json, text/event-stream"
_INITIALIZE = {
    "jsonrpc": "2.0",
    "method": "initialize",
    "id": 1,
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1"},
    },
}
_LIST = {"jsonrpc": "2.0", "method": "tools/list", "id": 2}


@asynccontextmanager
async def _transport(*, stateful=True, server=None, json_response=True, on_expire=None):
    server = server or FastMCP("Session test")
    app = server.http_app(path="/mcp", stateless_http=not stateful, json_response=json_response)
    sessions = BoundMCPSessions("integration-test-secret")
    principals = {
        "alice": ("issuer-one", "alice", "editor", 60),
        "renewed": ("issuer-one", "alice", "editor", 60),
        "short": ("issuer-one", "alice", "editor", 0.05),
        "bob": ("issuer-one", "bob", "editor", 60),
        "different-client": ("issuer-one", "alice", "reviewer", 60),
        "different-issuer": ("issuer-two", "alice", "editor", 60),
    }

    async def after_auth(scope, receive, send):
        token = dict(scope["headers"])[b"authorization"].decode().removeprefix("Bearer ")
        issuer, subject, client_id, lifetime = principals[token]

        async def capture(message):
            if on_expire and token == "short" and message["type"] == "http.response.body":
                if not message.get("more_body"):
                    on_expire.set()
            await send(message)

        await sessions.handle(
            app,
            scope,
            receive,
            capture,
            stateful=stateful,
            issuer=issuer,
            subject=subject,
            client_id=client_id,
            expires_at=time.time() + lifetime,
        )

    async with (
        app.lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=after_auth),
            base_url="http://localhost",
            headers={"accept": _ACCEPT, "authorization": "Bearer alice"},
        ) as client,
    ):
        yield client


async def test_stateful_transport_binds_tools_replay_and_termination_to_one_principal():
    async with _transport() as client:
        init = await client.post("/mcp", json=_INITIALIZE)
        assert init.status_code == 200
        session = init.headers["mcp-session-id"]
        owner = {"mcp-session-id": session, "authorization": "Bearer renewed"}
        ready = await client.post(
            "/mcp",
            headers=owner,
            json={
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
        )
        assert ready.status_code == 202
        for other in ("bob", "different-client", "different-issuer"):
            headers = {**owner, "authorization": f"Bearer {other}"}
            assert (await client.post("/mcp", headers=headers, json=_LIST)).status_code == 404
            assert (await client.get("/mcp", headers=headers)).status_code == 404
            assert (
                await client.get("/mcp", headers={**headers, "last-event-id": "example"})
            ).status_code == 404
            assert (await client.delete("/mcp", headers=headers)).status_code == 404
        tools = await client.post("/mcp", headers=owner, json=_LIST)
        assert tools.status_code == 200 and "tools" in tools.json()["result"]
        assert tools.headers["mcp-session-id"] == session

        # An expired standalone SSE connection closes. The same principal can
        # establish a new subscription, without opening a new MCP session.
        with anyio.fail_after(5):
            for _ in range(2):
                stream = await client.get(
                    "/mcp", headers={**owner, "authorization": "Bearer short"}
                )
                assert stream.status_code == 200
                assert stream.headers["content-type"].startswith("text/event-stream")
        assert (await client.delete("/mcp", headers=owner)).status_code == 200
        assert (await client.post("/mcp", headers=owner, json=_LIST)).status_code == 404


async def test_unknown_and_duplicate_handles_do_not_reach_the_session():
    async with _transport() as client:
        session = (await client.post("/mcp", json=_INITIALIZE)).headers["mcp-session-id"]
        altered = session[:-1] + ("0" if session[-1] != "0" else "1")
        for values in ([altered], [session.split(".")[0]], [session, session], ["x" * 512]):
            response = await client.post(
                "/mcp", json=_LIST, headers=[("mcp-session-id", value) for value in values]
            )
            assert response.status_code == 404
            assert response.json()["error"]["message"] == "Session not found"


async def test_stateless_initialization_does_not_issue_a_handle():
    async with _transport(stateful=False) as client:
        result = await client.post("/mcp", json=_INITIALIZE)
        assert result.status_code == 200
        assert "mcp-session-id" not in result.headers


@pytest.mark.parametrize("stateful", [True, False])
async def test_expired_sse_post_finishes_authorized_work_without_sending_late_data(stateful):
    closed = anyio.Event()
    committed = anyio.Event()
    server = FastMCP("Writes")

    @server.tool
    async def write_note() -> str:
        await closed.wait()
        await anyio.sleep(0.02)
        committed.set()
        return "note saved"

    async with _transport(
        stateful=stateful, server=server, json_response=False, on_expire=closed
    ) as client:
        init = await client.post("/mcp", json=_INITIALIZE)
        assert init.status_code == 200
        headers = {"mcp-session-id": init.headers["mcp-session-id"]} if stateful else {}
        await client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        with anyio.fail_after(3):
            result = await client.post(
                "/mcp",
                headers={**headers, "authorization": "Bearer short"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "write_note", "arguments": {}},
                },
            )
            await committed.wait()
        assert result.status_code == 200 and "note saved" not in result.text
