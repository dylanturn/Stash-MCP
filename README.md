<p align="center">
  <img src="assets/logo/stash-mcp-icon-dark.svg" alt="Stash-MCP" width="128" height="128">
</p>

<h1 align="center">Stash-MCP</h1>

<p align="center">
  A file-backed content server that exposes documents to AI agents via the Model Context Protocol.<br>
  Files on disk are the source of truth — agents read them as MCP resources and update them through MCP tools.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> •
  <a href="#features">Features</a> •
  <a href="#the-ui">The UI</a> •
  <a href="#usage">Usage</a> •
  <a href="#configuration">Configuration</a> •
  <a href="USAGE.md">Full Docs</a>
</p>

<p align="center">
  <img src="assets/images/ui-markdown-mermaid.png" alt="Stash-MCP rendering a project plan with a Mermaid architecture diagram" width="900">
</p>

---

## Features

- **Centralized knowledge store** — One place to stash documentation, notes, specs, and reference material that any connected agent can access
- **File-first design** — Files on disk are the source of truth for content. Inspect, edit, or manage content directly on the filesystem
- **MCP native** — Content is exposed as MCP resources (read path) and MCP tools (write path), so agents can both consume and update documentation
- **Rich rendering** — Markdown with Mermaid diagrams, syntax-highlighted code, and a built-in OpenAPI viewer for `.json` specs
- **Semantic search** *(opt-in)* — Vector-based search across all stashed content; local embeddings run on ONNX Runtime (no PyTorch/CUDA in the image), with pluggable remote providers
- **Git tracking** *(opt-in)* — File history, diffs, and blame are exposed as MCP tools; writes are gated behind atomic git-committed transactions
- **Read-only mode** — Serve reference docs to agents without allowing any modifications
- **Simple deployment** — Single Docker container with a volume mount. No external dependencies

## The UI

Stash-MCP ships with a browser UI so humans can curate the content their agents read. With Git tracking enabled, the UI shows agent edits when the owning session commits its transaction. With tracking disabled, agent edits appear as soon as they are written.

<table>
  <tr>
    <td width="50%"><img src="assets/images/ui-browse-readme.png" alt="File tree with Markdown rendered alongside"></td>
    <td width="50%"><img src="assets/images/ui-markdown-top.png" alt="Markdown rendering with tables and status callouts"></td>
  </tr>
  <tr>
    <td align="center"><sub>Browse the content tree with rendered Markdown</sub></td>
    <td align="center"><sub>Tables, callouts, and headings, with an on-page outline</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="assets/images/ui-openapi.png" alt="OpenAPI 3.0.3 spec rendered as grouped endpoints"></td>
    <td width="50%"><img src="assets/images/ui-edit.png" alt="In-browser editor with raw Markdown and metadata sidebar"></td>
  </tr>
  <tr>
    <td align="center"><sub>OpenAPI <code>.json</code> specs render as a grouped endpoint list</sub></td>
    <td align="center"><sub>Edit content in-browser with a live metadata sidebar</sub></td>
  </tr>
</table>

## Architecture

<p align="center">
  <img src="assets/images/architecture.svg" alt="Stash-MCP architecture diagram" width="820">
</p>

| Component | Technology |
|-----------|------------|
| Package management | uv (or pip/venv) |
| MCP server | FastMCP |
| REST API | FastAPI |
| Content UI | HTML/CSS (FastAPI) |
| Semantic search | numpy + fastembed/ONNX Runtime (local models); Pydantic AI (remote providers) — optional |
| Containerization | Docker + Compose |
| Persistence | Filesystem (volume mount) |

## Quick Start

### Docker Compose (recommended for servers)

```bash
docker-compose up -d        # start
docker-compose logs -f      # tail logs
docker-compose down         # stop
```

Endpoints:

| Endpoint | Purpose |
|---|---|
| `http://localhost:8000/ui` | Web UI |
| `http://localhost:8000/mcp` | MCP (Streamable HTTP) |
| `http://localhost:8000/api/...` | REST API |
| `http://localhost:8000/api/health` | Health check |

The Compose examples publish port 8000 on the host’s loopback interface and store your content in `./content`. For remote clients, put an authenticated reverse proxy in front of the service.

### Local development

```bash
uv sync                       # install deps
uv run -m stash_mcp.main      # run the server
uv run pytest                 # run tests
uv run ruff check .           # lint
```

## Connecting MCP clients

Once the server is running, connect Claude Desktop, Claude Code, Cursor, or any other MCP client using one of the methods below.

**Claude Desktop via `mcp-proxy`** — bridges Desktop's stdio transport to Stash-MCP's Streamable HTTP endpoint:

```json
{
  "mcpServers": {
    "stash": {
      "command": "uvx",
      "args": ["mcp-proxy", "--transport", "streamablehttp", "http://localhost:8000/mcp"]
    }
  }
}
```

> **Note:** `uvx` must be on the PATH that Claude Desktop sees. On macOS, GUI apps may not inherit your shell PATH — use the full path if needed (e.g. `/Users/you/.local/bin/uvx`).

`npx mcp-remote` works as an alternative if you have Node.js but not uv:

```json
{
  "mcpServers": {
    "stash": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://localhost:8000/mcp"]
    }
  }
}
```

**Native Streamable HTTP** (Claude Code, Cursor, anything that supports HTTP MCP natively):

```json
{
  "mcpServers": {
    "stash": { "url": "http://localhost:8000/mcp" }
  }
}
```

Or from the CLI:

```bash
claude mcp add --transport http stash http://localhost:8000/mcp
```

**Local stdio (no container)** — run the server as a stdio subprocess directly from your MCP client config:

```json
{
  "mcpServers": {
    "stash": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/Stash-MCP", "-m", "stash_mcp.server"],
      "env": { "STASH_CONTENT_ROOT": "/path/to/your/content" }
    }
  }
}
```

## Usage

### MCP resources (read)

Every file in the content directory is exposed as an MCP resource under the `stash://` scheme:

```python
resources = await client.list_resources()
content   = await client.read_resource("stash://docs/architecture.md")
```

### MCP tools (write)

Agents create, edit, move, and delete content through MCP tools. Modifications are guarded by an optimistic-concurrency check: `read_content` returns the file's SHA-256, which `edit_content`, `overwrite_content`, and `delete_content` require:

```python
await client.call_tool("create_content", {
    "path": "docs/new-doc.md",
    "content": "# New Document\n\nContent here..."
})

result = await client.call_tool("read_content", {"path": "docs/existing-doc.md"})

await client.call_tool("edit_content", {
    "file_path": "docs/existing-doc.md",
    "sha": result.data["sha"],
    "edits": [{"old_string": "old text", "new_string": "new text"}]
})

await client.call_tool("delete_content", {
    "path": "docs/old-doc.md",
    "sha": "<sha from read_content>"
})
```

`upload_content` stores text documents (Markdown, HTML, JSON, YAML, CSV, SVG and the other text formats the store indexes) and images (PNG, JPEG, GIF, WebP, BMP, ICO) from base64-encoded bytes, byte-for-byte. Anything else is refused: executables, archives, PDFs and compiled code cannot be uploaded. Content must match the extension, so text must be UTF-8 and an image must carry its format's signature; a binary renamed to `.png` or `.md` is rejected. It creates new files; to replace one, pass the `sha` it returned (the SHA-256 of the stored bytes). Uploads are capped by `STASH_MAX_UPLOAD_BYTES` (default 10 MiB). There is no tool for reading an image's bytes back, so keep that `sha`:

```python
import base64

result = await client.call_tool("upload_content", {
    "path": "assets/diagram.png",
    "data_base64": base64.b64encode(open("diagram.png", "rb").read()).decode()
})
# result.data -> {"path": ..., "created": True, "size_bytes": ..., "mime_type": "image/png", "sha": ...}

await client.call_tool("delete_content", {
    "path": "assets/diagram.png",
    "sha": result.data["sha"]
})
```

`delete_content` accepts either the `read_content` sha (SHA-256 of the decoded text) or the raw-bytes sha from `upload_content`. Binary files such as images only have the raw-bytes sha. `read_content` refuses files that are not UTF-8 text.

With git tracking enabled, three additional read tools are exposed: `log_content`, `diff_content`, and `blame_content`. See [Git Tracking](#git-tracking).

### REST API

The same content is accessible over HTTP:

```bash
curl http://localhost:8000/api/content                          # list
curl http://localhost:8000/api/content/docs/architecture.md     # read
curl -X PUT http://localhost:8000/api/content/docs/new.md \
     -H "Content-Type: application/json" \
     -d '{"content": "# New Doc"}'                              # write
curl -X DELETE http://localhost:8000/api/content/docs/old.md    # delete
```

### Web UI

Open `http://localhost:8000/ui` to browse the content tree, view rendered Markdown and OpenAPI specs, edit documents, and search content (semantic search when enabled, filename filtering otherwise). See [The UI](#the-ui) for screenshots.

**Document previews.** Markdown supports headings, tables, code fences, links, images and collapsible details. Stash filters author-supplied HTML before displaying it. For a scripted prototype, open a self-contained HTML document. Its inline scripts can operate its own controls inside a sandboxed frame. HTML fragments embedded in Markdown keep their selected content, local styles and supported assets inside a separate frame. Preview scripts cannot call the Stash API or load remote dependencies.

Fenced and standalone Mermaid diagrams support drag-to-pan, pinch, zoom and reset. Fenced Gantt charts are read-only. In a writable standalone Gantt chart, Shift-drag a task and choose **Save changes** to update its dates. A stale chart asks you to reload before saving over a newer revision.

## Configuration

Core environment variables:

- `STASH_CONTENT_ROOT` — Content directory path (default: `/data/content`)
- `STASH_HOST` — Server host (default: `0.0.0.0`)
- `STASH_PORT` — Server port (default: `8000`)
- `STASH_LOG_LEVEL` — Logging level (default: `info`)

The rest of this section covers optional modes — read-only, git tracking, sync, transactions, search, and metrics — and the full env var reference.

### Optional OAuth for HTTP clients

Set `STASH_OAUTH_ENABLED=true` to require authentication for the HTTP MCP endpoint, REST API and browser UI. OAuth defaults to off. The standalone stdio transport uses the permissions of the process that launches it.

**Configure the identity provider**

1. Register a confidential web client with the exact HTTPS callback `https://stash.example.org/auth/callback`. Enable OIDC authorization code flow with S256 PKCE, RS256 ID tokens and either `client_secret_basic` or `client_secret_post`. If the provider advertises both token endpoint authentication methods, set `STASH_OAUTH_TOKEN_AUTH_METHOD` to the method registered for the web client. Restrict application access to the users or groups who should have access to this content store.
2. Register a protected API resource for `https://stash.example.org/mcp`. Configure the provider to issue RS256 JWT access tokens for this resource and publish its signing keys through OIDC discovery. Stash checks the issuer, intended audience, subject, expiration and any required scopes. Providers that issue opaque access tokens need a JWT access-token profile for this API.
3. Configure MCP clients separately from the confidential web client. Register the native client's redirect URI and enable S256 PKCE, or use the provider's supported client registration mechanism. A provider without dynamic client registration requires a pre-registered client ID in the MCP client. The browser client secret belongs only on the Stash server.

**Configure Stash and the proxy**

Place the following settings in the service environment or a private Compose `.env` file alongside the chosen Compose configuration. Generate the session secret once with `openssl rand -hex 32`. Store it in your secret manager and share it across replicas. Rotating it signs out browser sessions, invalidates pending login attempts and requires stateful MCP clients to initialize a new session.

```dotenv
STASH_OAUTH_ENABLED=true
STASH_OAUTH_ISSUER=https://identity.example.org/realms/team
STASH_OAUTH_PUBLIC_BASE_URL=https://stash.example.org
STASH_OAUTH_CLIENT_ID=stash-web
STASH_OAUTH_CLIENT_SECRET=<confidential-web-client-secret>
STASH_OAUTH_SESSION_SECRET=<generated-session-secret>
```

The public base URL is the HTTPS origin where Stash serves `/ui`, `/api` and `/mcp`. The issuer must match the provider's discovery document exactly, including any tenant path and trailing slash. Terminate TLS at a reverse proxy, preserve the canonical `Host`, and forward the original HTTPS scheme. Configure Uvicorn's `FORWARDED_ALLOW_IPS` with the trusted proxy peer address if it connects from outside loopback. Forward `Authorization` and `Mcp-Session-Id` on MCP requests. Recreate the container after changing the environment, for example with `docker compose up -d`.

MCP clients discover the canonical resource URL `<public base URL>/mcp` and send it as the OAuth resource indicator. If the provider puts an internal API identifier such as `api://stash` in the token's `aud`, map the canonical resource to that API at the provider and set `STASH_OAUTH_AUDIENCE=api://stash`. The API audience must be distinct from the browser client ID. Acceptable access tokens use an access-token type (`at+jwt` or `token_use=access`), or a JWT with a `scope` or `scp` claim. Configure `STASH_OAUTH_SCOPES` with space-separated scopes, such as `stash.access`, to require all of them on API tokens. Grant the configured scopes to both the web client and the MCP client. The web client sends the canonical resource indicator with the authorization and token requests when scopes are configured. These scopes apply to the whole protected resource. Use `STASH_READ_ONLY=true` to disable writes for all clients.

**Connect and verify**

- Open `https://stash.example.org/ui` and sign in. Stash issues a secure, HTTP-only browser cookie that expires within one hour or when the ID token expires, whichever comes first. The UI's sign-out action clears the local browser session. The identity provider manages its own single sign-on session.
- Point an OAuth-capable MCP client at `https://stash.example.org/mcp`. The initial unauthenticated request returns HTTP 401 with a `WWW-Authenticate` challenge. The public discovery document is `https://stash.example.org/.well-known/oauth-protected-resource/mcp`. REST clients send an API access token in the `Authorization: Bearer` header.
- For a browser-based bearer client on another origin, add its exact HTTPS origin to `STASH_ALLOWED_ORIGINS`. Cookie-backed UI and REST requests use the canonical Stash origin.
- Health probes can use `/api/health` without credentials. The Mermaid renderer shell and its two bundled scripts are also public and contain no stored documents. OpenAPI JSON requires authentication. The optional-auth deployment disables the framework's externally hosted interactive Swagger and ReDoc pages.

### MCP API keys

Set `STASH_MCP_API_KEYS_ENABLED=true` in the service environment or Compose `.env` file to accept API keys on `/mcp` and `/mcp/` over HTTPS. Each key can use the MCP tools and resources the server exposes.

| API keys | OAuth | HTTP access |
| --- | --- | --- |
| Off | Off | Default unauthenticated service. |
| Off | On | Browser sign-in and OAuth bearer tokens. |
| On | Off | API keys for MCP and a public health probe. The browser UI and content REST routes are closed. |
| On | On | MCP accepts API keys or OAuth tokens. The UI and REST API keep their OAuth authentication. |

Signed-in users can create, list and revoke their own keys at `/ui/api-keys` when both options are on. The operator CLI can manage keys across all owners in either API-key mode.

Terminate HTTPS at a reverse proxy, forward `Authorization`, `Mcp-Session-Id`, the original `Host` and `X-Forwarded-Proto: https`, and restrict `FORWARDED_ALLOW_IPS` to your trusted proxy peer. Keep the HTTP listener private. Apply Compose changes with `docker compose up -d --build`.

**Issue a client key**

Use the same service account and key store as the server. This example creates a 90-day key and captures its only plaintext copy in a private temporary file. The public ID and expiry appear separately on standard error. Locally installed servers can invoke `stash-mcp-keys` directly, including before starting the HTTP service.

```bash
key_file=$(mktemp)
docker compose exec -T stash-mcp /app/.venv/bin/stash-mcp-keys create \
  --name "CI agent" --days 90 > "$key_file"
```

Import the file's contents into your client's secret manager. Configure its MCP endpoint with an `Authorization: Bearer` header. This example initializes a session using the saved key and keeps the credential out of shell history and command-line arguments.

```bash
sed 's/^/Authorization: Bearer /' "$key_file" | \
  curl --fail-with-body --silent --show-error --header @- \
    --header 'Accept: application/json, text/event-stream' \
    --header 'Content-Type: application/json' \
    --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{
      "protocolVersion":"2025-06-18","capabilities":{},
      "clientInfo":{"name":"key-check","version":"1"}}}' \
    https://stash.example.org/mcp
rm -f "$key_file"
```

Keys default to 90 days and can be issued for 1–365 days. To rotate, create a replacement, switch the client to it and revoke the old public ID. Revocation blocks new requests immediately. An already open SSE connection checks revocation within five seconds. Keys remain valid independently of the owner's browser session and identity-provider account until expiration or revocation. When offboarding a user, supply the issuer's stable OIDC subject (the `sub` claim) to `list --subject` and revoke each active ID returned. This filter uses the exact `STASH_OAUTH_ISSUER` from the user's login. The unfiltered list includes every owner, including operator-issued keys.

```bash
docker compose exec -T stash-mcp /app/.venv/bin/stash-mcp-keys list
docker compose exec -T stash-mcp /app/.venv/bin/stash-mcp-keys list --subject SUBJECT
docker compose exec -T stash-mcp /app/.venv/bin/stash-mcp-keys revoke KEY_ID
```

**Persist the private key store**

On POSIX hosts, including Linux containers, Stash keeps key verifiers and metadata in a private SQLite file outside the content tree. Compose mounts the dedicated `stash-mcp-keys` volume at `/data/.stash-mcp-keys`. Keep this volume physically separate from the content volume and retain it when replacing containers. A second bind mount of the key directory inside the served content tree would expose private key-store files. The key store stays writable when the content mount or `STASH_READ_ONLY` makes documents read-only.

For a custom location, set `STASH_MCP_API_KEYS_DIR` to an absolute path outside the content tree on a local POSIX filesystem. Use the same directory for the operator CLI and the HTTP service. The service account must own the directory (mode `0700`) and its database (mode `0600`). A subdirectory of the default Compose volume stays persistent. Supply a private persistent mount when choosing a path elsewhere.

### Read-only mode

Set `STASH_READ_ONLY=true` to serve content for reading and search. The MCP server omits write and transaction tools. The REST API and web UI return HTTP 403 for requests to create, update, delete, or move content.

Use read-only mode when serving reference documentation to agents without allowing modifications, or when exposing content from a shared volume that other processes own.

```yaml
environment:
  - STASH_READ_ONLY=true
```

### Git tracking

Set `STASH_GIT_TRACKING=true` to enable Git-aware features. Point the content directory at the root of a Git working tree. Create an initial commit before starting the first transaction.

Stash reserves Git administrative directories across content tools, previews, and search, including when Git stores them under another name or shares them across linked worktrees. Regular documents in a nested repository remain available. These content boundaries also apply when Git tracking is off. On first access Stash scans the store's directory layout. It reuses that information for subsequent reads and checks for layout changes.

What it enables:

- Three additional MCP tools: `log_content`, `diff_content`, and `blame_content`
- Search results enriched with `last_changed_at`, `changed_by`, and `commit_message`
- Writable MCP tools use session-owned [transactions](#transactions). The REST API and browser editor write directly to the served checkout.

```yaml
environment:
  - STASH_GIT_TRACKING=true
```

### Git sync

Set `STASH_GIT_SYNC_ENABLED=true` to have the server periodically pull from a remote git repository. Requires `STASH_GIT_TRACKING=true`.

The server pulls from `STASH_GIT_SYNC_REMOTE`/`STASH_GIT_SYNC_BRANCH` every `STASH_GIT_SYNC_INTERVAL` seconds.

While a pull updates the checkout, live reads can return a retryable error. HTTP clients receive 503 with `Retry-After`. If a pull stops with a possibly incomplete checkout, Stash keeps reads and content writes paused. To recover, stop the Stash processes that share the checkout and wait for Git to exit. Inspect the working tree, index, and any affected submodules. Finish or abort the Git operation and verify that the checkout contains the intended files, including local edits. Then remove the `stash-publication.json` journal at the path given in the server log and restart Stash.

**Authentication.** Set `STASH_GIT_SYNC_TOKEN` in the server environment for HTTPS authentication. Stash supplies the token to Git when it contacts the configured repository. Keep the token available on restart.

When upgrading a token-backed checkout, rotate the old token if untrusted clients could read from the service. On ordinary writable checkouts, Stash removes its old `.git/stash-credential-helper.sh` on startup. For a read-only mount or a linked Git worktree, remove the old Stash helper and its local Git configuration entry from the owning checkout if they remain.

**Auto-clone on startup.** Set `STASH_GIT_SYNC_URL` to the HTTPS URL of the repository. When the content directory is empty, the server clones from that URL using `STASH_GIT_SYNC_BRANCH` and `STASH_GIT_SYNC_TOKEN`, then configures the remote as `STASH_GIT_SYNC_REMOTE`. `STASH_GIT_TRACKING` is auto-enabled after a successful clone, so you don't need to set it explicitly.

```yaml
environment:
  - STASH_GIT_SYNC_ENABLED=true
  - STASH_GIT_SYNC_URL=https://github.com/org/content-repo.git
  - STASH_GIT_SYNC_BRANCH=main
  - STASH_GIT_SYNC_TOKEN=${GITHUB_TOKEN}
```

If the content directory already contains a git repository, the clone is skipped and sync proceeds as normal (the remote must already be configured):

```yaml
environment:
  - STASH_GIT_TRACKING=true
  - STASH_GIT_SYNC_ENABLED=true
  - STASH_GIT_SYNC_REMOTE=origin
  - STASH_GIT_SYNC_BRANCH=main
  - STASH_GIT_SYNC_TOKEN=${GITHUB_TOKEN}
```

### Transactions

With `STASH_GIT_TRACKING=true` and `STASH_READ_ONLY=false`, set the content directory to the root of a Git checkout with an initial commit. A transaction starts a private checkout of the current commit in the server's temporary directory. Existing uncommitted edits in the served checkout stay there.

Workflow:

1. Call `start_content_transaction` and keep the returned transaction ID.
2. Use the usual content tools. Reads, uploads, edits, and moves in the owning MCP session use its draft. Other sessions, the browser, and semantic search continue to use the served content.
3. Call `commit_content_transaction` with a message to publish the changed paths together. Stash checks the branch, the starting commit, and live edits to those paths. A conflict keeps the draft open so the owner can inspect or abort it. Unrelated staged, unstaged, and untracked files stay intact.
4. To abandon the draft, call `abort_content_transaction`. An abort or inactivity timeout removes the private checkout, including new uploads.

When several Stash processes serve the same checkout, enable `STASH_GIT_TRACKING=true` on every process that needs consistent live reads, including read-only replicas. Each process needs read access to the publication state in the checkout's Git directory. Retry a read that overlaps a transaction publication or Git pull after the update finishes. HTTP content writes acquire the shared writer lock after the request body has been received and validated.

**Concurrency and retries.** Each server process admits one draft at a time. Git publication, background pulls, and Stash's direct HTTP writes coordinate through a lock in the checkout's Git directory. An idle draft expires after `STASH_TRANSACTION_TIMEOUT` seconds. If a push fails after local publication, Stash returns the published commit SHA. Retrying commit from the same session with the transaction ID retries that push. After a forced process termination an administrator can remove the abandoned `stash-mcp-draft-*` directory from temporary storage once the owning process has exited.

### Mode matrix

| `STASH_READ_ONLY` | `STASH_GIT_TRACKING` | `STASH_GIT_SYNC_ENABLED` | Behavior |
|---|---|---|---|
| `false` | `false` | — | Default: writes go directly to disk, no git |
| `true`  | `false` | — | Read-only: no write tools registered |
| `false` | `true`  | `false` | Writes committed to local git via transactions |
| `true`  | `true`  | `false` | Read-only + git history/blame tools available |
| `false` | `true`  | `true`  | Writes committed to git + periodic pulls from remote |
| `true`  | `true`  | `true`  | Read-only + git history/blame + auto-sync from remote |

### Docker Compose examples

**Read-only documentation server:**
```yaml
environment:
  - STASH_READ_ONLY=true
```

**Read-only with git history access:**
```yaml
environment:
  - STASH_READ_ONLY=true
  - STASH_GIT_TRACKING=true
```

**Auto-syncing from a remote repo (empty content directory — auto-clones on startup):**
```yaml
environment:
  - STASH_READ_ONLY=true
  - STASH_GIT_SYNC_ENABLED=true
  - STASH_GIT_SYNC_URL=https://github.com/org/content-repo.git
  - STASH_GIT_SYNC_BRANCH=main
  - STASH_GIT_SYNC_TOKEN=${GITHUB_TOKEN}
```

**Auto-syncing from a remote repo (content directory already initialised):**
```yaml
environment:
  - STASH_READ_ONLY=true
  - STASH_GIT_TRACKING=true
  - STASH_GIT_SYNC_ENABLED=true
  - STASH_GIT_SYNC_REMOTE=origin
  - STASH_GIT_SYNC_BRANCH=main
  - STASH_GIT_SYNC_TOKEN=${GITHUB_TOKEN}
```

**Writable with git-tracked transactions:**
```yaml
environment:
  - STASH_GIT_TRACKING=true
  - STASH_GIT_SYNC_ENABLED=true
  - STASH_GIT_SYNC_TOKEN=${GITHUB_TOKEN}
  - STASH_GIT_AUTHOR_DEFAULT=my-agent <agent@example.com>
```

### Search configuration

Semantic search is **disabled by default**. To enable:

- `STASH_SEARCH_ENABLED` — Enable semantic search (default: `false`)
- `STASH_SEARCH_INDEX_DIR` — Directory for search index persistence (default: `/data/.stash-index`)
- `STASH_SEARCH_EMBEDDER_MODEL` — Embedder model string (default: `onnx:BAAI/bge-small-en-v1.5`), see below
- `STASH_MODEL_CACHE_DIR` — Where locally downloaded model weights are cached (default: `/data/models`; mount a volume there so the download happens once)
- `STASH_SEARCH_ONNX_THREADS` — onnxruntime thread count for the `onnx:` backend (default: onnxruntime's, one per host core; set e.g. `2` under container CPU limits)
- `STASH_SEARCH_ONNX_BATCH_SIZE` — Maximum documents per FastEmbed inference batch (default: `32`; lower values reduce bulk-index memory at some throughput cost)
- `STASH_SEARCH_HYBRID_ENABLED` — Fuse BM25 keyword matching with vector search (default: on when `bm25s` is installed — the `search`, `search-contextual` and `search-hybrid` extras include it; the API-provider and torch extras do not)
- `STASH_SEARCH_HEADING_CONTEXT` — Also fold each chunk's `path > heading > subheading` breadcrumb into the embedded text (default: `true`; set `false` for collections under roughly a hundred documents — see [Breadcrumbs](#breadcrumbs))
- `STASH_SEARCH_RERANK_ENABLED` — Rescore the top results with a cross-encoder (default: `false`, see [Reranking](#reranking))
- `STASH_CONTEXTUAL_RETRIEVAL` — Enable Claude-powered contextual chunk enrichment (default: `false`)
- `STASH_CONTEXTUAL_MODEL` — Model for contextual retrieval (default: `claude-haiku-4-5-20251001`)
- `ANTHROPIC_API_KEY` — Required when contextual retrieval is enabled

**Embedding backends.** The model string's prefix selects the backend:

| Prefix | Backend | Install extra | Example |
|---|---|---|---|
| `onnx:` | Local, ONNX Runtime via [fastembed](https://github.com/qdrant/fastembed) — no PyTorch, no CUDA libraries (**default**) | `search` | `onnx:BAAI/bge-small-en-v1.5` (384-dim, 512-token window, ~66 MB — the default), `onnx:BAAI/bge-base-en-v1.5` (768-dim, higher quality, ~210 MB), `onnx:sentence-transformers/all-MiniLM-L6-v2` (fp32, 384-dim, 256-token window, ~90 MB). Any model in `fastembed.TextEmbedding.list_supported_models()` works. |
| `openai:` | OpenAI embeddings API via Pydantic AI | `search-openai` | `openai:text-embedding-3-small` |
| `cohere:` | Cohere embeddings API via Pydantic AI | `search-cohere` | `cohere:embed-english-v3.0` |
| `sentence-transformers:` | Local, PyTorch via sentence-transformers (opt-in; ~5 GB of torch + CUDA wheels) | `search-torch` | `sentence-transformers:all-mpnet-base-v2` |

Model files are downloaded from Hugging Face on first use into `STASH_MODEL_CACHE_DIR/fastembed`. Models that need instruction prefixes (`intfloat/*e5*`, `nomic-*`, `snowflake-arctic-*`, `mixedbread-*`, `BAAI/bge-*-en` v1) get them automatically; override with `STASH_SEARCH_QUERY_PREFIX` / `STASH_SEARCH_DOCUMENT_PREFIX`.

> The default model's published MTEB retrieval score (51.7, against ~42 for `all-MiniLM-L6-v2`) is measured on the full-precision weights; fastembed ships a half-precision ONNX export, which reproduced the PyTorch vectors to within 8e-4 cosine in a side-by-side check here.

**How retrieval works.** Any chunk that would overflow the embedding model's token window is split rather than silently truncated, and each chunk records a `path > heading > subheading` breadcrumb that comes back with the result. Queries run against both the vector index and a BM25 keyword index; the two rankings are fused with Reciprocal Rank Fusion, diversified with MMR, and optionally rescored by a cross-encoder.

Measured against three corpora — a large public documentation tree, a standard IR benchmark with human relevance judgments, and a small private stash:

| corpus | metric | previous defaults | current defaults |
|---|---|---|---|
| Kubernetes docs — 1,097 documents, 54 queries | MRR | 0.380 | **0.592** |
| BEIR SciFact — 5,183 documents, 300 human-judged queries | nDCG@10 | 0.625 | **0.703** |
| Small documentation stash — 52 documents, 42 queries | MRR | 0.740 | **0.810** |

Most of the gain is lexical. Hybrid BM25 fusion is the single largest contributor everywhere — on the Kubernetes corpus it accounts for essentially all of it (+0.152 of +0.156, taking literal-identifier queries from 0.567 to 0.790) — and it only started working at all once a bug that discarded the fused ranking was fixed. The lexical index also covers each chunk's breadcrumb, making headings and file paths keyword-searchable: +0.040 MRR on its own, at no runtime cost. Finally, the 512-token window stops chunks being silently truncated — 82% of default 1000-character chunks exceeded the old model's 256-token limit — which also cuts the index 42% because the splitter no longer has to fragment every document.

Two caveats worth knowing. The embedding model change is the weakest-supported part: it wins clearly on SciFact (+0.040 dense-to-dense) but is roughly neutral on the Kubernetes corpus and *loses* on prose-only subsets there and on a deliberately code-heavy corpus (this repository: 0.938 for the old configuration against 0.875). If your content is mostly source code, `STASH_SEARCH_EMBEDDER_MODEL=onnx:sentence-transformers/all-MiniLM-L6-v2` may serve you better. And the small-stash row above would read 0.865 rather than 0.810 with `STASH_SEARCH_HEADING_CONTEXT=false` — see [Breadcrumbs](#breadcrumbs).

#### Breadcrumbs

Every chunk records where it came from — `path > heading > subheading`. That breadcrumb is always returned with the result, and always indexed by BM25 so a document can be found by its own name. Whether it *also* joins the embedded text is `STASH_SEARCH_HEADING_CONTEXT`, and the right answer depends on how many documents you have:

| corpus | documents | breadcrumb embedded |
|---|---|---|
| this repository's source | 14 | negative |
| a small documentation stash | 52 | −0.055 MRR |
| Kubernetes documentation | 1,097 | **+0.056 MRR** |

With few documents a chunk's own wording nearly identifies its source already, so the breadcrumb's extra tokens only dilute the vector. With many — especially when some are near-identical generated reference pages — knowing the section and path is what tells them apart. It is **on by default** for the larger case; **set it to `false` if your stash is under roughly a hundred documents**, where the free lexical copy is not just sufficient but strictly better.

#### Reranking

A cross-encoder reads the query and the chunk together instead of comparing two independently-made vectors, which reorders the shortlist more accurately. It is **off by default**: on the corpus above it is worth +0.017 MRR (0.865 → 0.882) but takes a query from ~4 ms to ~220 ms on CPU and adds a ~120 MB download. It is strongest on prose questions (0.856 → 0.895) and slightly *negative* on exact-identifier queries (1.000 → 0.958), which the lexical index already answers perfectly. Sensible for agent traffic, where 200 ms disappears next to an LLM turn; less so behind the Web UI's live search.

Model choice matters more than model size:

| `STASH_SEARCH_RERANK_MODEL` | Download | Overall MRR |
|---|---|---|
| *(reranking off)* | — | 0.865 |
| **`Xenova/ms-marco-MiniLM-L-12-v2`** (default) | ~120 MB | **0.882** |
| `Xenova/ms-marco-MiniLM-L-6-v2` | ~80 MB | 0.863 |
| `jinaai/jina-reranker-v1-tiny-en` | ~130 MB | 0.824 |
| `jinaai/jina-reranker-v1-turbo-en` | ~150 MB | 0.816 |

Both jina rerankers scored *worse than not reranking at all* despite being larger than the L-6 model, so pick by measurement rather than by parameter count.

How many candidates to rescore is the latency dial, and more is not better:

| `STASH_SEARCH_RERANK_CANDIDATES` | Overall MRR | ms/query |
|---|---|---|
| 5 | 0.865 | 105 |
| **10** (default) | **0.882** | 222 |
| 20 | 0.880 | 480 |

Shortening the text sent to the cross-encoder is not a useful economy — truncating chunks to 500 characters cut latency to 200 ms but dropped MRR to 0.845, worse than reranking half as many full chunks.

Reranking also runs **only on contested result sets**. When the two best retrieval scores are further apart than `STASH_SEARCH_RERANK_MARGIN` (default `0.1`), retrieval already has a clear winner and the cross-encoder is skipped. On the benchmark that skipped 29% of queries and cut mean latency from 218 ms to 160 ms with identical ranking quality; a wider margin reranks more often (0.3 → 12% skipped, 194 ms), and `0` reranks unconditionally.

> Both benchmarks are small (42 and 24 queries), hand-labelled, and run on one corpus each — one query moves overall MRR by ~0.02–0.04. Treat them as direction, not precision, and prefer measuring on your own content.

- `STASH_SEARCH_RERANK_MODEL` — cross-encoder to use (default: `Xenova/ms-marco-MiniLM-L-12-v2`)
- `STASH_SEARCH_RERANK_CANDIDATES` — how many results to rescore (default: `10`; ~22 ms each)
- `STASH_SEARCH_RERANK_MARGIN` — only rerank when the two best scores are this close (default: `0.1`; `0` reranks every query)

> With reranking on, the `score` field returned by `/api/search` is the cross-encoder's logit — unbounded, sometimes negative, and only comparable within a single result set.

#### Knowing when nothing matched

A search always returns its nearest neighbours, and `score` cannot tell you whether they are any good: it is the value the list was ordered by, and on the default hybrid path that is normalised within the result set, so the best hit scores 1.0 for every query — including one the store has nothing on.

Every result therefore also carries **`similarity`**, the cosine between the query and the chunk, which means the same thing from one query to the next. A cosine still cannot be read on its own — unrelated text scores around 0.65 on `bge-small-en-v1.5` and around 0.25 on `all-MiniLM-L6-v2` — so the server measures a **noise floor** for its own index: it runs a fixed set of probe queries on subjects no one store is likely to hold and takes a robust upper bound (median + 1.75 robust standard deviations) of their best matches. A result at or above the floor matches better than unrelated input does; one below it is a nearest neighbour, not an answer. The floor follows the model and the corpus with nothing to configure, and is recomputed when the index changes (the probes are embedded once per process, about 0.2 s).

- `search_content` shows each result's similarity, marks those below the floor, and opens with `No close match` when every result is below it.
- `/api/search` returns `similarity` and `above_floor` per result and `similarity_floor` for the response. `relevant_only=true` drops everything below the floor, so an uncovered query returns an empty list; `min_similarity=<n>` sets an explicit threshold instead.
- `input_type=text` selects a second floor for raw working text — command output, logs, diffs, source — which sits on a higher baseline than a natural-language question. Use it when asking "is anything in the store related to what I am looking at?":

  ```
  GET /api/search?q=<tool output>&input_type=text&relevant_only=true
  ```

Measured on a 347-document store with `bge-small-en-v1.5` (floors 0.715 for questions, 0.759 for text):

| input | returned something |
|---|---|
| questions the store covers | 55 / 56 |
| questions on unrelated subjects | 0 / 40 |
| tool output on covered subjects | 14 / 15 |
| tool output on unrelated subjects | 0 / 18 |

The probes are English and span common subjects, so the measured floor will be off for a non-English store or one that covers many of those subjects. `STASH_SEARCH_NOISE_FLOOR` and `STASH_SEARCH_NOISE_FLOOR_TEXT` replace the measured value with a fixed one for those cases; a fixed value has to be re-chosen whenever the embedding model changes.

The unrelated inputs are the probes themselves; with the floor computed from one half and tested on the other, 0 / 40 and 0 / 18 cleared it (1 / 40 and 1 / 18 on `all-MiniLM-L6-v2`). The tool-output cases are synthetic, so treat the text floor as a starting point: a caller that must not interrupt can add a margin through `min_similarity`. Only the first ~512 tokens of a long input are embedded, so pass the relevant part rather than a whole log.

When search is enabled, the server exposes:

- An MCP `search_content` tool for agents
- REST endpoints at `/api/search`, `/api/search/status`, and `/api/search/reindex`
- Vector-based search in the Web UI sidebar

The index records a fingerprint of everything that determines its vectors — the embedder model, chunk size and overlap, the heading-breadcrumb setting, contextual retrieval and any document prefix. Change one of those and the stale index is cleared and rebuilt automatically on the next start; retrieval-only settings (MMR, recency, hybrid, reranking) never force a rebuild.

**Upgrading an existing deployment triggers one full re-index**, even if you pin the previous model: this release changes the text that gets embedded (heading breadcrumbs, context-window splitting), and an index written before those existed carries no fingerprint to prove otherwise. The first start after the upgrade also builds the BM25 index for hybrid retrieval. Both happen in the background — the server answers immediately, and `GET /api/search/status` reports progress. To keep the previous model, set `STASH_SEARCH_EMBEDDER_MODEL=onnx:sentence-transformers/all-MiniLM-L6-v2`; for the PyTorch backend, build with `--build-arg SEARCH_EXTRA=search-torch` and use `sentence-transformers:all-MiniLM-L6-v2`.

> **CPU requirement:** numpy ≥ 2.4 wheels (a dependency of every search extra; `uv.lock` pins 2.4.x) are built for the x86-64-v2 baseline (SSE4.2/POPCNT) and fail with `Illegal instruction` on older or generic virtual CPUs. On Proxmox/QEMU VMs with the `kvm64` CPU type, search cannot start regardless of backend — set the VM CPU type to `host` (or `x86-64-v2-AES`) or leave `STASH_SEARCH_ENABLED=false`.

See [USAGE.md](USAGE.md) for detailed search setup instructions.

### Local metrics

Stash-MCP collects **local, opt-out** usage metrics — nothing is sent externally. Metrics are stored in a [TinyFlux](https://github.com/citrusvanilla/tinyflux) time-series CSV file on disk and give operators visibility into tool call rates, response times, error rates, HTTP request patterns, content growth, and search performance.

Metrics are **enabled by default**. To disable:

```yaml
environment:
  - STASH_METRICS_ENABLED=false
```

| Environment Variable | Default | Description |
|---|---|---|
| `STASH_METRICS_ENABLED` | `true` | Set to `false` to disable all metrics collection |
| `STASH_METRICS_PATH` | `{STASH_CONTENT_ROOT}/../metrics.csv` | Path to the TinyFlux CSV database file |
| `STASH_METRICS_RETENTION_DAYS` | `90` | Auto-prune data points older than this many days (`0` = keep forever) |

What is collected:

- **Tool calls** — tool name, duration (ms), success/failure, error type, transport (stdio/http)
- **HTTP requests** — method, endpoint path, status code class (2xx/4xx/5xx), duration (ms)
- **Content events** — create/update/delete/move events with file extension and size
- **Search queries** — provider, hashed query, result count, duration (ms)
- **Server lifecycle** — startup and shutdown events

### Full environment variable reference

| Env Var | Default | Purpose |
|---|---|---|
| `STASH_CONTENT_ROOT` | `/data/content` | Content directory path |
| `STASH_HOST` | `0.0.0.0` | Server host |
| `STASH_PORT` | `8000` | Server port |
| `STASH_MCP_API_KEYS_ENABLED` | `false` | Enable bearer API keys for HTTP MCP. Use `true` or `false`. |
| `STASH_MCP_API_KEYS_DIR` | `.stash-mcp-keys` beside the content root | Absolute path to the private, persistent API key store. |
| `STASH_OAUTH_ENABLED` | `false` | Enable HTTP OAuth/OIDC. Use `true` or `false`. |
| `STASH_OAUTH_ISSUER` | — | Exact HTTPS OpenID Provider issuer, required when enabled. |
| `STASH_OAUTH_PUBLIC_BASE_URL` | — | Public HTTPS Stash origin, required when enabled. |
| `STASH_OAUTH_CLIENT_ID` | — | Confidential browser client ID, required when enabled. |
| `STASH_OAUTH_CLIENT_SECRET` | — | Confidential browser client secret, required when enabled. |
| `STASH_OAUTH_TOKEN_AUTH_METHOD` | Provider discovery | Optional token endpoint authentication method for the browser client, either `client_secret_basic` or `client_secret_post`. |
| `STASH_OAUTH_SESSION_SECRET` | — | Random secret of at least 32 bytes, shared by all replicas and required when enabled. |
| `STASH_OAUTH_AUDIENCE` | `<public base URL>/mcp` | Expected API access-token audience. |
| `STASH_OAUTH_SCOPES` | empty | Space-separated OAuth scopes requested at browser login and required on API access tokens. |
| `STASH_ALLOWED_ORIGINS` | empty | Extra browser clients allowed to access Stash, as comma-separated exact origins such as `https://editor.example.org`. Same-origin UI and native MCP clients work by default. |
| `STASH_LOG_LEVEL` | `info` | Logging level |
| `STASH_READ_ONLY` | `false` | Disable all write tools |
| `STASH_MAX_UPLOAD_BYTES` | `10485760` | Largest file (decoded bytes) `upload_content` accepts |
| `STASH_GIT_TRACKING` | `false` | Enable git read tools and blame-enriched search results |
| `STASH_GIT_SYNC_ENABLED` | `false` | Enable periodic pull from remote (requires `STASH_GIT_TRACKING=true`) |
| `STASH_GIT_SYNC_URL` | — | HTTPS URL of the remote repository; when set, auto-clones into an empty content directory and auto-enables `STASH_GIT_TRACKING` |
| `STASH_GIT_SYNC_REMOTE` | `origin` | Remote name to pull from |
| `STASH_GIT_SYNC_BRANCH` | `main` | Branch to sync |
| `STASH_GIT_SYNC_INTERVAL` | `60` | Seconds between pulls |
| `STASH_GIT_SYNC_RECURSIVE` | `false` | Include submodule updates on pull |
| `STASH_GIT_SYNC_TOKEN` | — | HTTPS token for git authentication |
| `STASH_GIT_AUTHOR_DEFAULT` | `stash-mcp <stash@local>` | Fallback committer/author identity |
| `STASH_TRANSACTION_TIMEOUT` | `300` | Seconds before an active transaction is auto-aborted |
| `STASH_TRANSACTION_LOCK_WAIT` | `120` | Seconds a queued agent waits for the transaction lock |
| `STASH_SEARCH_ENABLED` | `false` | Enable semantic search |
| `STASH_SEARCH_INDEX_DIR` | `/data/.stash-index` | Search index directory |
| `STASH_SEARCH_EMBEDDER_MODEL` | `onnx:BAAI/bge-small-en-v1.5` | Embedder model: `onnx:` (local, ONNX Runtime), `openai:`, `cohere:`, or `sentence-transformers:` (local, PyTorch; needs `search-torch`) |
| `STASH_MODEL_CACHE_DIR` | `/data/models` | Cache for locally downloaded model weights (`onnx:` models go in a `fastembed/` subdir) |
| `STASH_SEARCH_ONNX_THREADS` | — | onnxruntime thread count for the `onnx:` backend (default: one per host core; set under container CPU limits) |
| `STASH_SEARCH_ONNX_BATCH_SIZE` | `32` | Maximum documents per FastEmbed inference batch; bounds memory retained after bulk indexing |
| `STASH_SEARCH_QUERY_PREFIX` | *(model default)* | Instruction prepended to queries; `""` disables |
| `STASH_SEARCH_DOCUMENT_PREFIX` | *(model default)* | Instruction prepended to documents; `""` disables |
| `STASH_SEARCH_HEADING_CONTEXT` | `true` | Also embed each chunk's `path > heading` breadcrumb (always recorded, returned and BM25-indexed regardless) |
| `STASH_SEARCH_HYBRID_ENABLED` | *(on if `bm25s` installed)* | Fuse BM25 keyword search with vector search |
| `STASH_SEARCH_RERANK_ENABLED` | `false` | Rescore top results with a cross-encoder |
| `STASH_SEARCH_RERANK_MODEL` | `Xenova/ms-marco-MiniLM-L-12-v2` | Cross-encoder used for reranking |
| `STASH_SEARCH_RERANK_CANDIDATES` | `10` | How many results to rescore |
| `STASH_SEARCH_RERANK_MARGIN` | `0.1` | Rerank only when the top two scores are this close; `0` = always |
| `STASH_SEARCH_NOISE_FLOOR` | — | Similarity floor for questions (default: measured from the index) |
| `STASH_SEARCH_NOISE_FLOOR_TEXT` | — | Similarity floor for `input_type=text` (default: measured from the index) |
| `STASH_CONTEXTUAL_RETRIEVAL` | `false` | Enable Claude-powered contextual chunk enrichment |
| `STASH_CONTEXTUAL_MODEL` | `claude-haiku-4-5-20251001` | Model for contextual retrieval |
| `ANTHROPIC_API_KEY` | — | Required when contextual retrieval is enabled |
| `STASH_METRICS_ENABLED` | `true` | Collect local usage metrics |
| `STASH_METRICS_PATH` | `{content_root}/../metrics.csv` | TinyFlux CSV database file path |
| `STASH_METRICS_RETENTION_DAYS` | `90` | Auto-prune points older than N days (0 = keep forever) |

## License

MIT License — see [LICENSE](LICENSE) for details.
