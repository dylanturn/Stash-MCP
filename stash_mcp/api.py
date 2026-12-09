"""REST API implementation with FastAPI."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from .config import Config
from .events import CONTENT_CREATED, CONTENT_DELETED, CONTENT_MOVED, CONTENT_UPDATED, emit
from .filesystem import (
    FileNotFoundError,
    FileSystem,
    FileSystemError,
    InvalidPathError,
)
from .http_writes import guard_content_writes
from .mcp_server import MIME_TYPES
from .metrics import get_metrics

logger = logging.getLogger(__name__)


def _get_mime_type(path: str) -> str:
    """Get mime type for a file path based on extension."""
    suffix = PurePosixPath(path).suffix.lower()
    return MIME_TYPES.get(suffix, "text/plain")


class ContentItem(BaseModel):
    """Content item model."""

    path: str
    is_directory: bool
    content: str | None = None
    mime_type: str | None = None
    updated_at: str | None = None


class ContentCreate(BaseModel):
    """Content creation model."""

    content: str


class ContentMove(BaseModel):
    """Content move/rename model."""

    destination: str


class ContentList(BaseModel):
    """Content list response."""

    items: list[ContentItem]


class TreeNode(BaseModel):
    """Directory tree node."""

    name: str
    path: str
    type: str  # "file" or "directory"
    children: list["TreeNode"] | None = None


def add_bearer_cors(app: FastAPI, origins: tuple[str, ...]) -> None:
    """Expose authentication challenges and handle preflights before bearer validation."""
    if origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=list(origins),
            allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["*"],
            expose_headers=["WWW-Authenticate", "Mcp-Session-Id", "MCP-Protocol-Version"],
        )


def create_api(
    filesystem: FileSystem, lifespan=None, search_engine=None, *, emit_event=emit,
    public_origin: str | None = None, mcp_only: bool = False, guard_write=guard_content_writes(),
) -> FastAPI:
    """Create FastAPI application.

    Args:
        filesystem: Filesystem instance
        lifespan: Optional lifespan context manager for the app
        search_engine: Optional SearchEngine instance for semantic search
        guard_write: Decorator for serializing validated live content mutations

    Returns:
        FastAPI application
    """
    app = FastAPI(
        title="Stash-MCP API",
        description="REST API for Stash content management",
        version=Config.SERVER_VERSION,
        lifespan=lifespan,
        # The default interactive documentation loads third-party JavaScript.
        # Keep the schema available to authenticated clients on the protected origin.
        docs_url=None if public_origin or mcp_only else "/docs",
        redoc_url=None if public_origin or mcp_only else "/redoc",
        openapi_url=None if mcp_only else "/openapi.json",
    )

    trusted_origins = Config.ALLOWED_ORIGINS
    if trusted_origins and not public_origin and not mcp_only:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(trusted_origins),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
        )

    @app.middleware("http")
    async def protect_browser_access(request: Request, call_next):
        # CORS alone only controls reading a response. Browser form posts can
        # reach a mutating handler without an OPTIONS preflight.
        origins = request.headers.getlist("origin")
        if origins:
            same_origin = public_origin or f"{request.url.scheme}://{request.url.netloc}"
            # The opaque diagram frame loads two public, packaged scripts.
            diagram_asset = (
                origins == ["null"] and request.method in {"GET", "HEAD"}
                and request.url.path in {
                    "/static/mermaid-preview.js", "/static/vendor/mermaid.min.js",
                }
            )
            if not diagram_asset and (
                len(origins) != 1 or origins[0] not in (same_origin, *trusted_origins)
            ):
                return PlainTextResponse("Browser origin is not permitted", status_code=403)
        elif request.method not in {"GET", "HEAD", "OPTIONS"} and (
            request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
        ):
            return PlainTextResponse("Cross-origin browser write is not permitted", status_code=403)

        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if response.headers.get("content-type", "").startswith("text/html"):
            # Isolated renderer endpoints set their own narrower frame policy.
            response.headers.setdefault(
                "Content-Security-Policy", "frame-ancestors 'none'; frame-src 'self'"
            )
        return response

    @app.middleware("http")
    async def _metrics_middleware(request: Request, call_next):
        t0 = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - t0) * 1000
        get_metrics().record_request(
            method=request.method,
            endpoint=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response

    def _get_updated_at(relative_path: str) -> str | None:
        """Get file modification time as ISO string."""
        try:
            full_path = filesystem._resolve_path(relative_path)
            if full_path.exists() and full_path.is_file():
                mtime = full_path.stat().st_mtime
                return datetime.fromtimestamp(mtime, tz=UTC).isoformat()
        except Exception:
            pass
        return None

    def _build_tree(relative_path: str = "") -> TreeNode:
        """Build a recursive directory tree."""
        name = PurePosixPath(relative_path).name if relative_path else "root"
        node = TreeNode(name=name, path=relative_path, type="directory", children=[])
        try:
            for item_name, is_dir in filesystem.list_files(relative_path):
                child_path = f"{relative_path}/{item_name}" if relative_path else item_name
                if is_dir:
                    node.children.append(_build_tree(child_path))
                else:
                    node.children.append(
                        TreeNode(name=item_name, path=child_path, type="file")
                    )
        except Exception:
            pass
        return node

    @app.get("/")
    async def root():
        """Root endpoint."""
        return {
            "name": "Stash-MCP API",
            "version": Config.SERVER_VERSION,
            "endpoints": {
                "list": "/api/content",
                "read": "/api/content/{path}",
                "create": "POST /api/content/{path}",
                "update": "PUT /api/content/{path}",
                "delete": "DELETE /api/content/{path}",
                "move": "PATCH /api/content/{path}",
                "tree": "/api/tree",
                "health": "/api/health",
            },
        }

    @app.get("/api/health")
    async def health_check():
        """Health check endpoint."""
        return {"status": "healthy", "version": Config.SERVER_VERSION}

    @app.get("/api/tree", response_model=TreeNode)
    async def get_tree():
        """Get full directory tree for sidebar navigation."""
        with filesystem.git_metadata_snapshot():
            return _build_tree()

    @app.get("/api/content", response_model=ContentList)
    async def list_content(
        path: str = "",
        recursive: bool = False,
        file_type: str | None = None,
    ):
        """List content at path.

        Args:
            path: Directory path to list (empty for root)
            recursive: If true, list all files recursively
            file_type: Filter by file extension (e.g. ".md", ".txt")
        """
        try:
            with filesystem.git_metadata_snapshot():
                items = []
                if recursive:
                    # List all files recursively
                    for file_path in filesystem.list_all_files(path):
                        if file_type and not file_path.endswith(file_type):
                            continue
                        items.append(
                            ContentItem(
                                path=file_path,
                                is_directory=False,
                                mime_type=_get_mime_type(file_path),
                                updated_at=_get_updated_at(file_path),
                            )
                        )
                else:
                    # List directory contents (shallow)
                    for name, is_dir in filesystem.list_files(path):
                        item_path = f"{path}/{name}" if path else name
                        if file_type and not is_dir and not name.endswith(file_type):
                            continue
                        items.append(
                            ContentItem(
                                path=item_path,
                                is_directory=is_dir,
                                mime_type=_get_mime_type(item_path) if not is_dir else None,
                                updated_at=_get_updated_at(item_path) if not is_dir else None,
                            )
                        )

                return ContentList(items=items)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Path not found")
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error listing content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    @app.get("/api/content/{path:path}", response_model=ContentItem)
    async def read_content(path: str):
        """Read content file."""
        try:
            content = filesystem.read_file(path)
            return ContentItem(
                path=path,
                is_directory=False,
                content=content,
                mime_type=_get_mime_type(path),
                updated_at=_get_updated_at(path),
            )
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="File not found")
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error reading content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    async def require_writable_content() -> None:
        if Config.READ_ONLY:
            raise HTTPException(status_code=403, detail="This Stash-MCP instance is read-only.")

    content_writes = APIRouter(
        prefix="/api/content", dependencies=[Depends(require_writable_content)]
    )

    @content_writes.post("/{path:path}", status_code=201)
    @guard_write
    async def create_content(path: str, data: ContentCreate):
        """Create a new content file. Returns 409 if file already exists."""
        try:
            if filesystem.file_exists(path):
                raise HTTPException(
                    status_code=409,
                    detail=f"File '{path}' already exists. Use PUT to update.",
                )
            filesystem.write_file(path, data.content)
            emit_event(CONTENT_CREATED, path)
            return {"message": f"File '{path}' created successfully", "path": path}
        except HTTPException:
            raise
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error creating content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    @content_writes.put("/{path:path}")
    @guard_write
    async def update_content(path: str, data: ContentCreate):
        """Update an existing content file (also allows creation)."""
        try:
            is_new = not filesystem.file_exists(path)
            filesystem.write_file(path, data.content)
            emit_event(CONTENT_CREATED if is_new else CONTENT_UPDATED, path)
            return {"message": f"File '{path}' saved successfully", "path": path}
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error writing content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    @content_writes.delete("/{path:path}")
    @guard_write
    async def delete_content(path: str):
        """Delete content file."""
        try:
            filesystem.delete_file(path)
            emit_event(CONTENT_DELETED, path)
            return {"message": f"File '{path}' deleted successfully", "path": path}
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="File not found")
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error deleting content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    @content_writes.patch("/{path:path}")
    @guard_write
    async def move_content(path: str, data: ContentMove):
        """Move or rename a content file."""
        try:
            filesystem.move_file(path, data.destination)
            emit_event(CONTENT_MOVED, data.destination, source_path=path)
            return {
                "message": f"File moved from '{path}' to '{data.destination}'",
                "source": path,
                "destination": data.destination,
            }
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Source file not found")
        except FileSystemError as e:
            if "already exists" in str(e):
                raise HTTPException(status_code=409, detail=str(e))
            raise HTTPException(status_code=400, detail=str(e))
        except InvalidPathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error moving content: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

    app.include_router(content_writes)

    # --- Search endpoints (only when search engine is available) ---

    if search_engine is not None:

        @app.get("/api/search")
        async def search_content(
            q: str,
            max_results: int = 5,
            file_types: str | None = None,
            min_similarity: float | None = None,
            relevant_only: bool = False,
            input_type: Literal["question", "text"] = "question",
        ):
            """Semantic search across stashed content.

            Each result carries ``score`` (what the list is ordered by, only
            comparable within one response) and ``similarity`` (the query-to-chunk
            cosine, comparable across requests). ``similarity_floor`` is what
            input unrelated to this store reaches; ``above_floor`` marks the
            results that beat it.

            Args:
                q: Search query.
                max_results: Maximum number of results (default 5).
                file_types: Comma-separated file extensions (e.g. ".md,.py").
                min_similarity: Drop results whose similarity is below this.
                relevant_only: Drop results below the similarity floor, so a
                    query the store has nothing on returns an empty list.
                input_type: What ``q`` is, which selects the floor: "question"
                    for a natural-language query, "text" for raw working text
                    (command output, logs, diffs, source).
            """
            types_list = None
            if file_types:
                types_list = [t.strip() for t in file_types.split(",") if t.strip()]

            floor = await search_engine.noise_floor(input_type)
            thresholds = [min_similarity, floor if relevant_only else None]
            thresholds = [t for t in thresholds if t is not None]

            results = await search_engine.search(
                q,
                max_results=max_results,
                file_types=types_list,
                min_similarity=max(thresholds) if thresholds else None,
            )
            return {
                "query": q,
                "input_type": input_type,
                "similarity_floor": floor,
                "results": [
                    {
                        "file_path": r.file_path,
                        "chunk_index": r.chunk_index,
                        "content": r.content,
                        "context": r.context,
                        "score": r.score,
                        "similarity": r.similarity,
                        "above_floor": (
                            r.similarity >= floor
                            if floor is not None and r.similarity is not None
                            else None
                        ),
                    }
                    for r in results
                ],
                "total": len(results),
            }

        @app.get("/api/search/status")
        async def search_status():
            """Get search engine status."""
            return {
                "enabled": True,
                "ready": search_engine.ready,
                "indexing": search_engine.indexing,
                "contextual_retrieval": search_engine.contextual_retrieval,
                "embedder_model": search_engine.embedder_model,
                "indexed_files": search_engine.indexed_files,
                "indexed_chunks": search_engine.indexed_chunks,
            }

        @app.post("/api/search/reindex")
        async def reindex():
            """Trigger a full reindex (non-blocking)."""
            asyncio.create_task(search_engine.reindex())
            return {
                "message": "Reindex started",
                "status": "in_progress",
            }

    return app
