"""Event bus for content change notifications."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

# Event types
CONTENT_CREATED = "content_created"
CONTENT_UPDATED = "content_updated"
CONTENT_DELETED = "content_deleted"
CONTENT_MOVED = "content_moved"

# Simple event bus
_listeners: list[Callable] = []


def add_listener(callback: Callable) -> None:
    """Register a listener for content change events."""
    _listeners.append(callback)


def remove_listener(callback: Callable) -> None:
    """Unregister a content event listener."""
    _listeners.remove(callback)


def emit(event_type: str, path: str, **kwargs: str) -> None:
    """Emit a content change event to all registered listeners."""
    for listener in _listeners:
        try:
            listener(event_type, path, **kwargs)
        except Exception as e:
            logger.error(f"Event listener error: {e}")


class ContentEvents:
    """Forward one server's content changes to its search index and event listeners."""

    def __init__(self):
        self._queue: asyncio.Queue | None = None

    def emit(self, event_type: str, path: str, **kwargs: str) -> None:
        if self._queue is not None:
            self._queue.put_nowait((event_type, path, kwargs.get("source_path")))
        emit(event_type, path, **kwargs)

    @asynccontextmanager
    async def index_changes(self, engine):
        """Apply changes in order and finish queued updates at shutdown."""
        if engine is None:
            yield
            return

        queue = asyncio.Queue()
        engine.index_shutdown = asyncio.Event()

        async def consume():
            while (change := await queue.get()) is not None:
                event_type, path, source = change
                try:
                    if event_type == CONTENT_DELETED:
                        await engine.remove_file(path)
                    elif event_type == CONTENT_MOVED and source:
                        await engine.move_file_index(source, path)
                    elif event_type in (CONTENT_CREATED, CONTENT_UPDATED, CONTENT_MOVED):
                        await engine.index_file(path)
                except Exception:
                    logger.exception("Search index update failed for %s (%s)", path, event_type)

        worker = asyncio.create_task(consume(), name="content-search-updates")
        self._queue = queue
        try:
            yield
        finally:
            # Drain ordinary changes. An indexer blocked by an unfinished Git
            # operation may stop retrying here; startup reconciles it next time.
            engine.index_shutdown.set()
            self._queue = None
            queue.put_nowait(None)
            await worker
