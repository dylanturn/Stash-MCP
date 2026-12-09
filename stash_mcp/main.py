"""FastAPI app entrypoint for Stash-MCP."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from filelock import Timeout
from starlette.types import ASGIApp, Receive, Scope, Send

from .api import add_bearer_cors, create_api
from .api_keys import APIKeySettings, APIKeyStore
from .config import Config
from .events import CONTENT_CREATED, CONTENT_DELETED, CONTENT_UPDATED, ContentEvents
from .filesystem import FileSystem
from .links import LinkIndex
from .mcp_server import create_mcp_server
from .metrics import get_metrics, init_metrics
from .oauth_settings import OAuthSettings
from .ui import create_ui_router

# Configure logging
logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL.upper()),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Mapping from event bus event types to metric event names
_CONTENT_EVENT_METRIC_MAP = {
    "content_created": "created",
    "content_updated": "updated",
    "content_deleted": "deleted",
    "content_moved": "moved",
}


def _maybe_clone_repo() -> None:
    """Clone remote repo into content dir if a clone URL is configured.

    Checks ``STASH_GIT_CLONE_URL`` first (legacy), then falls back to
    ``STASH_GIT_SYNC_URL`` so that a single coherent set of sync env vars is
    sufficient to bootstrap an empty content directory.
    """
    # Determine which URL / parameters to use
    if Config.GIT_CLONE_URL:
        clone_url = Config.GIT_CLONE_URL
        clone_branch = Config.GIT_CLONE_BRANCH
        clone_token = Config.GIT_CLONE_TOKEN
        clone_remote = "origin"  # GitBackend.clone always uses "origin"
        url_env_var = "STASH_GIT_CLONE_URL"
    elif Config.GIT_SYNC_URL:
        clone_url = Config.GIT_SYNC_URL
        clone_branch = Config.GIT_SYNC_BRANCH
        clone_token = Config.GIT_SYNC_TOKEN
        clone_remote = Config.GIT_SYNC_REMOTE
        url_env_var = "STASH_GIT_SYNC_URL"
    else:
        return

    content_dir = Config.CONTENT_DIR

    if content_dir.exists() and any(content_dir.iterdir()):
        git_dir = content_dir / ".git"
        if git_dir.exists():
            logger.info("Content directory already contains a git repo, skipping clone")
            if clone_url == Config.GIT_SYNC_URL:
                # Auto-enable tracking so sync can proceed without requiring
                # STASH_GIT_TRACKING=true to be set explicitly in this case.
                Config.GIT_TRACKING = True
            return
        logger.error(
            "Content directory %s is non-empty but not a git repo. "
            "Cannot clone into it. Clear the directory or remove %s.",
            content_dir,
            url_env_var,
        )
        raise SystemExit(1)

    from .git_backend import GitBackend

    logger.info(
        "Cloning branch %s into %s",
        clone_branch,
        content_dir,
    )
    try:
        GitBackend.clone(
            url=clone_url,
            target_dir=content_dir,
            branch=clone_branch,
            token=clone_token,
            recursive=Config.GIT_SYNC_RECURSIVE,
        )
    except RuntimeError as exc:
        logger.error("Clone failed: %s", exc)
        raise SystemExit(1) from exc

    # If the desired sync remote name differs from the default "origin" set by
    # GitBackend.clone(), rename it so that subsequent pulls use the right name.
    if clone_remote != "origin":
        try:
            backend = GitBackend(content_dir)
            backend.rename_remote("origin", clone_remote)
        except RuntimeError as exc:
            logger.error("Failed to rename remote: %s", exc)
            raise SystemExit(1) from exc
        logger.info("Renamed remote 'origin' to '%s'", clone_remote)

    Config.GIT_TRACKING = True
    logger.info("Clone complete. Git tracking auto-enabled.")


def _create_search_engine():
    """Create a SearchEngine if search is enabled, or return None."""
    if not Config.SEARCH_ENABLED:
        return None

    try:
        from .search import SearchEngine

        engine = SearchEngine(
            content_dir=Config.CONTENT_DIR,
            index_dir=Config.SEARCH_INDEX_DIR,
            embedder_model=Config.SEARCH_EMBEDDER_MODEL,
            contextual_retrieval=Config.CONTEXTUAL_RETRIEVAL,
            contextual_model=Config.CONTEXTUAL_MODEL,
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY"),
            model_cache_dir=Config.MODEL_CACHE_DIR,
            onnx_threads=Config.SEARCH_ONNX_THREADS,
            onnx_batch_size=Config.SEARCH_ONNX_BATCH_SIZE,
            query_prefix=Config.SEARCH_QUERY_PREFIX,
            document_prefix=Config.SEARCH_DOCUMENT_PREFIX,
            chunk_size=Config.SEARCH_CHUNK_SIZE,
            chunk_overlap=Config.SEARCH_CHUNK_OVERLAP,
            heading_context=Config.SEARCH_HEADING_CONTEXT,
            mmr_enabled=Config.SEARCH_MMR_ENABLED,
            mmr_lambda=Config.SEARCH_MMR_LAMBDA,
            max_per_file=Config.SEARCH_MAX_PER_FILE,
            candidate_pool_multiplier=Config.SEARCH_CANDIDATE_POOL_MULTIPLIER,
            recency_weight=Config.SEARCH_RECENCY_WEIGHT,
            recency_half_life_days=Config.SEARCH_RECENCY_HALF_LIFE_DAYS,
            hybrid_enabled=Config.SEARCH_HYBRID_ENABLED,
            rrf_k=Config.SEARCH_RRF_K,
            bm25_candidate_pool=Config.SEARCH_BM25_CANDIDATE_POOL,
            rerank_enabled=Config.SEARCH_RERANK_ENABLED,
            rerank_model=Config.SEARCH_RERANK_MODEL,
            rerank_candidates=Config.SEARCH_RERANK_CANDIDATES,
            rerank_margin=Config.SEARCH_RERANK_MARGIN,
            noise_floor_question=Config.SEARCH_NOISE_FLOOR,
            noise_floor_text=Config.SEARCH_NOISE_FLOOR_TEXT,
        )
        logger.info(
            f"Search engine initialised (model={Config.SEARCH_EMBEDDER_MODEL}, "
            f"contextual={Config.CONTEXTUAL_RETRIEVAL})"
        )
        return engine
    except Exception as e:
        logger.error(f"Failed to create search engine: {e}")
        return None


def _create_git_backend():
    """Validate git config and return a GitBackend, or None if tracking is off.

    Raises SystemExit on misconfiguration so the server fails fast.
    """
    if Config.GIT_SYNC_ENABLED and not Config.GIT_TRACKING:
        logger.error(
            "STASH_GIT_SYNC_ENABLED=true requires STASH_GIT_TRACKING=true. "
            "Set STASH_GIT_TRACKING=true or disable sync."
        )
        raise SystemExit(1)

    from .git_backend import GitBackend

    if not Config.GIT_TRACKING:
        GitBackend.remove_legacy_credentials(Config.CONTENT_DIR)
        return None

    backend = GitBackend(
        Config.CONTENT_DIR,
        sync_token=Config.GIT_SYNC_TOKEN or (
            Config.GIT_CLONE_TOKEN if Config.GIT_CLONE_URL else None
        ),
        credential_url=Config.GIT_SYNC_URL if Config.GIT_SYNC_TOKEN else Config.GIT_CLONE_URL,
        author_default=Config.GIT_AUTHOR_DEFAULT,
    )

    try:
        backend.validate()
    except RuntimeError as exc:
        logger.error("Git tracking enabled but validation failed: %s", exc)
        raise SystemExit(1) from exc

    logger.info("Git tracking active (content_dir=%s)", Config.CONTENT_DIR)

    if Config.GIT_SYNC_ENABLED:
        if not backend.validate_remote(Config.GIT_SYNC_REMOTE):
            logger.error(
                "Git sync remote '%s' is not configured in the repository.",
                Config.GIT_SYNC_REMOTE,
            )
            raise SystemExit(1)
        logger.info(
            "Git sync enabled (remote=%s branch=%s interval=%ds)",
            Config.GIT_SYNC_REMOTE,
            Config.GIT_SYNC_BRANCH,
            Config.GIT_SYNC_INTERVAL,
        )

    return backend


def _task_done_callback(task: asyncio.Task) -> None:
    """Log exceptions from background tasks."""
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.error(f"Background task {task.get_name()} failed: {exc}", exc_info=exc)


async def _git_sync_loop(git_backend, emit_event, transaction_manager) -> None:
    """Periodically pull and notify readers about published changes."""
    remote = Config.GIT_SYNC_REMOTE
    branch = Config.GIT_SYNC_BRANCH
    recursive = Config.GIT_SYNC_RECURSIVE
    while True:
        try:
            if transaction_manager is None:
                result = await asyncio.to_thread(git_backend.pull, remote, branch, recursive)
            else:
                result = await transaction_manager.pull_if_idle(remote, branch, recursive)
            if result is None:
                logger.debug("Git sync skipped: transaction in progress")
            elif result.success:
                logger.info("Git sync: %s", result.message or "up to date")
                for path in result.added_files:
                    emit_event(CONTENT_CREATED, path)
                for path in result.modified_files:
                    emit_event(CONTENT_UPDATED, path)
                for path in result.deleted_files:
                    emit_event(CONTENT_DELETED, path)
            else:
                logger.warning("Git sync pull failed: %s", result.message)
        except Exception as exc:
            logger.warning("Git sync error: %s", exc)
        await asyncio.sleep(Config.GIT_SYNC_INTERVAL)


@asynccontextmanager
async def git_session(git_backend, emit_event, transaction_manager):
    """Own the sync task and private workspaces for one running service."""
    sync_task = None
    if git_backend is not None and Config.GIT_SYNC_ENABLED:
        sync_task = asyncio.create_task(
            _git_sync_loop(git_backend, emit_event, transaction_manager), name="git-sync"
        )
    try:
        yield
    finally:
        if sync_task is not None:
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
        if transaction_manager is not None:
            await transaction_manager.close()


def create_app():
    """Create and configure the FastAPI application."""
    oauth = OAuthSettings.from_env()
    keys = APIKeySettings.from_env(Config.CONTENT_DIR)
    key_store = APIKeyStore(keys) if keys is not None else None
    app = _build_app(oauth, api_keys_enabled=key_store is not None)
    if oauth is not None:
        from .oauth_http import install_oauth

        install_oauth(
            app, oauth, read_only=Config.READ_ONLY, allowed_origins=Config.ALLOWED_ORIGINS,
            key_store=key_store,
        )
    elif key_store is not None:
        from .api_keys_http import MCPKeyAuth, MCPKeyOnlyMiddleware

        app.add_middleware(
            MCPKeyOnlyMiddleware, keys=MCPKeyAuth(key_store, read_only=Config.READ_ONLY)
        )
        add_bearer_cors(app, Config.ALLOWED_ORIGINS)
    return app


def _build_app(oauth: OAuthSettings | None, *, api_keys_enabled: bool = False):
    _maybe_clone_repo()
    Config.ensure_content_dir()
    filesystem = FileSystem(Config.CONTENT_DIR, include_patterns=Config.CONTENT_PATHS)

    # Initialise metrics collector (no-op when disabled).
    # In read-only/stateless mode, metrics default to disabled to avoid file
    # corruption from multiple pods writing concurrently.  Users can still opt
    # in by setting STASH_METRICS_ENABLED=true explicitly.
    init_metrics(
        db_path=str(Config.METRICS_PATH),
        enabled=Config.get_effective_metrics_enabled(),
        retention_days=Config.METRICS_RETENTION_DAYS,
    )

    # Optionally create search engine
    search_engine = _create_search_engine()
    if search_engine is not None:
        search_engine._filesystem = filesystem

    # Optionally create git backend (may raise SystemExit on misconfiguration)
    git_backend = _create_git_backend()
    if git_backend is not None and search_engine is not None:
        search_engine._git_backend = git_backend

    # When git tracking and writes are both active, wrap the filesystem in a
    # TransactionManager so that all mutating MCP tool calls are gated behind
    # an active transaction.
    transaction_manager = None
    fs_for_mcp = filesystem
    if not Config.READ_ONLY and git_backend is not None:
        from .transactions import TransactionManager

        transaction_manager = TransactionManager(filesystem, git_backend)
        fs_for_mcp = transaction_manager

    events = ContentEvents()

    def on_content_changed(event_type: str, path: str, **kwargs: str) -> None:
        logger.info(f"Content event: {event_type} {path} {kwargs}")

        # Record content lifecycle metric
        metric_event = _CONTENT_EVENT_METRIC_MAP.get(event_type)
        if metric_event:
            try:
                full_path = filesystem._resolve_path(path)
                size = full_path.stat().st_size if full_path.is_file() else 0
            except Exception:
                size = 0
            get_metrics().record_content_event(metric_event, path, size_bytes=size)

        events.emit(event_type, path, **kwargs)

    # Create MCP http app first so we can wire its lifespan into FastAPI.
    # In read-only mode, use stateless HTTP so each request is self-contained
    # and any pod can serve any client (safe for horizontal scaling).
    # One link graph for both the UI and the MCP tools, so the store is only
    # scanned once however it is queried.
    link_index = LinkIndex(filesystem)
    mcp = create_mcp_server(
        fs_for_mcp, search_engine=search_engine, git_backend=git_backend,
        link_index=link_index, emit_event=on_content_changed,
    )
    mcp_http_app = mcp.http_app(path="/", stateless_http=Config.READ_ONLY)

    # Build a combined lifespan that wraps the MCP lifespan and also
    # triggers the search index build on startup.  Using on_event("startup")
    # does NOT work when a lifespan handler is set on the FastAPI app.
    mcp_lifespan = mcp_http_app.lifespan

    @asynccontextmanager
    async def _combined_lifespan(fastapi_app):
        async with (
            events.index_changes(search_engine),
            mcp_lifespan(fastapi_app),
            git_session(git_backend, on_content_changed, transaction_manager),
        ):
            get_metrics().record_server_event("startup")
            # Startup: scan the store for links in the background, so the
            # first page view does not wait on rendering every document.
            link_task = asyncio.create_task(
                asyncio.to_thread(link_index.snapshot), name="link-index-warmup"
            )
            link_task.add_done_callback(_task_done_callback)
            # Startup: build search index in background (non-blocking)
            if search_engine is not None:

                async def _do_build():
                    files = filesystem.list_all_files()
                    total = await search_engine.build_index(files)
                    logger.info(f"Startup search index build complete: {total} chunks")

                task = asyncio.create_task(_do_build())
                task.add_done_callback(_task_done_callback)

            try:
                yield
            finally:
                get_metrics().record_server_event("shutdown")
                get_metrics().close()

    mcp_only = api_keys_enabled and oauth is None
    app = create_api(
        filesystem, lifespan=_combined_lifespan, search_engine=search_engine,
        emit_event=on_content_changed, public_origin=oauth.public_base_url if oauth else None,
        mcp_only=mcp_only,
    )
    app.state.mcp_only = mcp_only
    if not mcp_only:
        ui_router = create_ui_router(
            filesystem, search_engine=search_engine, read_only=Config.READ_ONLY,
            git_backend=git_backend, link_index=link_index, emit_event=on_content_changed,
            oauth_enabled=oauth is not None, api_keys_enabled=api_keys_enabled,
        )
        app.include_router(ui_router)

    # Serve vendored static assets (highlight.js, mermaid.js, etc.)
    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Mount FastMCP server onto FastAPI for streamable HTTP transport
    app.mount("/mcp", mcp_http_app)

    # Normalize /mcp → /mcp/ so the mounted sub-app handles requests to
    # both paths without a 307 redirect.  Redirects can break MCP clients
    # behind reverse proxies (e.g. Cloudflare) that drop the request body.
    class _MCPSlashMiddleware:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http" and scope["path"] == "/mcp":
                scope = dict(scope)
                scope["path"] = "/mcp/"
            await self.app(scope, receive, send)

    app.add_middleware(_MCPSlashMiddleware)

    if git_backend is not None:
        from .publication_guard import PublicationBusyError

        guard = git_backend.live_read_guard()

        @app.middleware("http")
        async def coordinate_live_content(request, call_next):
            # REST and UI writes go straight to the served checkout. Serialize
            # these with the Git checkout update, including across processes.
            path = request.url.path
            if (
                not path.startswith(("/api/", "/ui/"))
                or path in {"/api/health", "/ui/api-keys"}
                or path.startswith("/ui/api-keys/")
            ):
                return await call_next(request)
            if request.method in {"GET", "HEAD"}:
                # These handlers finish rendering or reading the file before
                # sending headers. Reject a response assembled across revisions.
                try:
                    token = guard.start_read()
                    response = await call_next(request)
                    guard.finish_read(token)
                except PublicationBusyError:
                    return PlainTextResponse(
                        "The checkout is being updated. Retry this read.",
                        status_code=503, headers={"Retry-After": "1"},
                    )
                return response
            live_write = path.startswith("/api/content/") or (
                path.startswith("/ui/") and path != "/ui/parse-gantt"
            )
            if transaction_manager is None or request.method == "OPTIONS" or not live_write:
                return await call_next(request)

            lock = await asyncio.to_thread(git_backend.publication_lock)
            while True:
                try:
                    lock.acquire(timeout=0)
                    break
                except Timeout:
                    # A cancelled request never leaves a worker acquiring a
                    # lock after the request has gone away.
                    await asyncio.sleep(0.05)
            try:
                try:
                    git_backend.check_publication_state()
                except RuntimeError as exc:
                    logger.error("Content write paused: %s", exc)
                    return PlainTextResponse(
                        "Git publication needs administrator attention", status_code=503
                    )
                return await call_next(request)
            finally:
                lock.release()

    return app


def main():
    """Run the Stash-MCP web server."""
    logger.info("Starting Stash-MCP server...")
    logger.info(f"Server name: {Config.SERVER_NAME}")
    if Config.READ_ONLY:
        logger.info("Read-only mode enabled — write tools will not be registered")
    if Config.GIT_TRACKING:
        logger.info("Git tracking enabled")
    if Config.GIT_SYNC_ENABLED:
        logger.info(
            f"Git sync enabled: remote={Config.GIT_SYNC_REMOTE} "
            f"branch={Config.GIT_SYNC_BRANCH} interval={Config.GIT_SYNC_INTERVAL}s"
        )

    app = create_app()

    logger.info(f"Server running at http://{Config.HOST}:{Config.PORT}")
    if app.docs_url:
        logger.info(f"API docs at http://{Config.HOST}:{Config.PORT}{app.docs_url}")
    if not app.state.mcp_only:
        logger.info(f"UI at http://{Config.HOST}:{Config.PORT}/ui")
    transport_label = "Stateless HTTP" if Config.READ_ONLY else "Streamable HTTP"
    logger.info(f"MCP ({transport_label}) at http://{Config.HOST}:{Config.PORT}/mcp")
    if Config.READ_ONLY:
        logger.info("Stateless transport enabled — safe for horizontal scaling")

    uvicorn.run(
        app,
        host=Config.HOST,
        port=Config.PORT,
        log_level=Config.LOG_LEVEL.lower(),
    )


if __name__ == "__main__":
    main()
