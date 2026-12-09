"""Main server entry point for stdio MCP transport."""

import asyncio
import logging
import os
import sys

from .config import Config
from .events import ContentEvents
from .filesystem import FileSystem
from .main import _create_git_backend, _maybe_clone_repo, git_session
from .mcp_server import create_mcp_server
from .metrics import get_metrics, init_metrics
from .transactions import TransactionManager

# Configure logging
logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL.upper()),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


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
    if git_backend is not None and search_engine is not None:
        search_engine.index_read_guard = git_backend.live_read_guard()

    transaction_manager = None
    if git_backend is not None and not Config.READ_ONLY:
        transaction_manager = TransactionManager(filesystem, git_backend)

    # Create FastMCP server and run with stdio transport
    events = ContentEvents()
    mcp = create_mcp_server(
        transaction_manager or filesystem, search_engine=search_engine,
        git_backend=git_backend, emit_event=events.emit,
    )

    if search_engine is not None:
        await search_engine.build_index()
        logger.info("Search index built")

    get_metrics().record_server_event("startup")
    logger.info(f"Server running with content dir: {Config.CONTENT_DIR}")
    try:
        async with (
            events.index_changes(search_engine),
            git_session(git_backend, events.emit, transaction_manager),
        ):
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
