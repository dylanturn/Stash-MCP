"""Serialize validated HTTP content mutations with Git publication."""

import asyncio
import logging
from functools import wraps

from fastapi.responses import PlainTextResponse
from filelock import Timeout

logger = logging.getLogger(__name__)


def guard_content_writes(git_backend=None):
    """Decorate the endpoint itself so FastAPI parses and validates its input first."""
    def decorate(endpoint):
        if git_backend is None:
            return endpoint

        @wraps(endpoint)
        async def guarded(*args, **kwargs):
            # A separate lock instance for each request avoids cross-task reentrancy.
            lock = await asyncio.to_thread(git_backend.publication_lock)
            while True:
                try:
                    lock.acquire(timeout=0)
                    break
                except Timeout:
                    # Cancellation never leaves a worker waiting to acquire this lock.
                    await asyncio.sleep(0.05)
            try:
                try:
                    git_backend.check_publication_state()
                except RuntimeError as exc:
                    logger.error("Content write paused: %s", exc)
                    return PlainTextResponse(
                        "Git publication needs administrator attention", status_code=503
                    )
                return await endpoint(*args, **kwargs)
            finally:
                lock.release()

        return guarded

    return decorate
