"""Main server entry point for stdio MCP transport."""

import asyncio
import logging
import os
import sys

from .config import Config
from .events import ContentEvents
from .filesystem import FileSystem
from .mcp_server import create_mcp_server
from .metrics import get_metrics, init_metrics

# Configure logging
logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL.upper()),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _maybe_clone_repo() -> None:
    """Clone remote repo into content dir if STASH_GIT_CLONE_URL is configured."""
    if not Config.GIT_CLONE_URL:
        return

    content_dir = Config.CONTENT_DIR

    if content_dir.exists() and any(content_dir.iterdir()):
        git_dir = content_dir / ".git"
        if git_dir.exists():
            logger.info("Content directory already contains a git repo, skipping clone")
            return
        logger.error(
            "Content directory %s is non-empty but not a git repo. "
            "Cannot clone into it. Clear the directory or remove STASH_GIT_CLONE_URL.",
            content_dir,
        )
        raise SystemExit(1)

    from .git_backend import GitBackend

    logger.info(
        "Cloning branch %s into %s",
        Config.GIT_CLONE_BRANCH,
        content_dir,
    )
    try:
        GitBackend.clone(
            url=Config.GIT_CLONE_URL,
            target_dir=content_dir,
            branch=Config.GIT_CLONE_BRANCH,
            token=Config.GIT_CLONE_TOKEN,
            recursive=Config.GIT_SYNC_RECURSIVE,
        )
    except RuntimeError as exc:
        logger.error("Clone failed: %s", exc)
        raise SystemExit(1) from exc

    Config.GIT_TRACKING = True
    logger.info("Clone complete. Git tracking auto-enabled.")


def _create_search_engine(filesystem: FileSystem):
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
        engine._filesystem = filesystem
        logger.info(f"Search engine initialised (model={Config.SEARCH_EMBEDDER_MODEL})")
        return engine
    except Exception as e:
        logger.error(f"Failed to create search engine: {e}")
        return None


def _create_git_backend():
    """Validate git config and return a GitBackend, or None if tracking is off."""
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
    return backend


async def main():
    """Run the Stash MCP server over stdio."""
    logger.info("Starting Stash-MCP server...")
    if Config.READ_ONLY:
        logger.info("Read-only mode enabled — write tools will not be registered")

    # Clone remote repo if configured (before ensuring content dir exists)
    _maybe_clone_repo()

    # Ensure content directory exists
    Config.ensure_content_dir()

    # Initialise metrics collector (no-op when disabled).
    # In read-only/stateless mode, metrics default to disabled to avoid file
    # corruption from multiple pods writing concurrently.  Users can still opt
    # in by setting STASH_METRICS_ENABLED=true explicitly.
    init_metrics(
        db_path=str(Config.METRICS_PATH),
        enabled=Config.get_effective_metrics_enabled(),
        retention_days=Config.METRICS_RETENTION_DAYS,
    )

    # Initialize filesystem
    filesystem = FileSystem(Config.CONTENT_DIR, include_patterns=Config.CONTENT_PATHS)

    # Optionally create search engine and git backend
    search_engine = _create_search_engine(filesystem)
    git_backend = _create_git_backend()

    # Create FastMCP server and run with stdio transport
    events = ContentEvents()
    mcp = create_mcp_server(
        filesystem, search_engine=search_engine, git_backend=git_backend, emit_event=events.emit
    )

    if search_engine is not None:
        files = filesystem.list_all_files()
        await search_engine.build_index(files)
        logger.info("Search index built")

    get_metrics().record_server_event("startup")
    logger.info(f"Server running with content dir: {Config.CONTENT_DIR}")
    try:
        async with events.index_changes(search_engine):
            await mcp.run_stdio_async()
    finally:
        get_metrics().record_server_event("shutdown")
        get_metrics().close()


def run():
    """Synchronous entry point for the standalone stdio MCP server."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Server error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    run()
