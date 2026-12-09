"""Session-owned write transactions over private Git worktrees."""

import asyncio
import inspect
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from .filesystem import FileSystem

logger = logging.getLogger(__name__)


class TransactionError(Exception):
    """Raised when a transaction operation is invalid."""


def session_key(ctx) -> str:
    """Opaque per-session key, independent of reusable Python IDs and HTTP credentials."""
    session = ctx.session
    key = getattr(session, "_stash_transaction_session_key", None)
    if not isinstance(key, str):
        key = str(uuid.uuid4())
        session._stash_transaction_session_key = key
    return key


def _get_current_session_id() -> str | None:
    from fastmcp.server.context import _current_context

    ctx = _current_context.get()
    if ctx is None:
        return None
    try:
        return session_key(ctx)
    except (AttributeError, RuntimeError):
        return None


@dataclass
class _Publication:
    transaction_id: str
    sha: str
    remote: str | None
    branch: str | None
    push_pending: bool
    implicit_retry: bool = True

    def matches_retry(self, transaction_id: str | None) -> bool:
        if transaction_id is None:
            return self.implicit_retry
        return transaction_id == self.transaction_id


class TransactionManager:
    """One writer at a time. Only its MCP session can see or change its draft."""

    def __init__(self, fs, git) -> None:
        self.fs = fs
        self.git = git
        self._lock = asyncio.Lock()
        self._active_session: str | None = None
        self._active_id: str | None = None
        self._draft = None
        self._draft_fs: FileSystem | None = None
        self._phase = "idle"
        self._operation: asyncio.Task | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._timeout_seconds = 0
        self._deadline = 0.0
        self._pause_sync: Callable[[], None] | None = None
        self._resume_sync: Callable[[], None] | None = None
        self._on_publish: Callable | None = None
        self._closing = False
        self._cleanup_pending = []
        self._publications: OrderedDict[str, _Publication] = OrderedDict()

    def set_sync_callbacks(self, pause: Callable[[], None], resume: Callable[[], None]) -> None:
        self._pause_sync = pause
        self._resume_sync = resume

    def set_publish_callback(self, callback: Callable) -> None:
        """Notify observers once after the local commit, even when its push fails."""
        self._on_publish = callback

    def _launch(self, coroutine):
        # A cancelled request must never release the writer lock while Git's
        # worker thread still has the checkout open. The task owns the cleanup.
        task = asyncio.create_task(coroutine)
        self._operation = task
        task.add_done_callback(self._operation_finished)
        return asyncio.shield(task)

    def _operation_finished(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()  # also observe results when the requester disconnected
        if self._operation is task:
            self._operation = None

    def _cancel_timeout(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _reset_timeout(self) -> None:
        self._cancel_timeout()
        self._deadline = time.monotonic() + self._timeout_seconds
        self._timer = asyncio.get_running_loop().call_later(
            self._timeout_seconds, self._expire, self._active_id
        )

    def _expire(self, txn_id: str) -> None:
        if self._active_id == txn_id and self._phase == "editing":
            remaining = self._deadline - time.monotonic()
            if remaining > 0:
                self._timer = asyncio.get_running_loop().call_later(remaining, self._expire, txn_id)
                return
            logger.info("Discarding idle private transaction %s", txn_id)
            self._begin_finalization("aborting")
            # The timer has no caller to await a shield future.
            task = asyncio.create_task(self._abort())
            self._operation = task
            task.add_done_callback(self._operation_finished)

    def _begin_finalization(self, phase: str) -> None:
        if self._phase != "editing":
            raise TransactionError(f"Transaction is currently {self._phase}.")
        self._phase = phase
        self._cancel_timeout()

    def _release(self) -> None:
        self._cancel_timeout()
        self._draft = None
        self._draft_fs = None
        self._active_id = self._active_session = None
        self._phase = "idle"
        try:
            if self._resume_sync is not None:
                self._resume_sync()
        finally:
            self._lock.release()

    async def start_transaction(self, session_id: str, timeout: int, lock_wait: int) -> str:
        if self._closing:
            raise TransactionError("The server is shutting down.")
        if self._active_session == session_id:
            raise TransactionError("A transaction is already active for this session.")
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=lock_wait)
        except TimeoutError:
            raise TransactionError("Transaction lock unavailable, try again later.") from None
        if self._closing:
            self._lock.release()
            raise TransactionError("The server is shutting down.")
        self._active_session = session_id
        self._active_id = str(uuid.uuid4())
        self._phase = "starting"
        self._timeout_seconds = timeout
        return await self._launch(self._open(session_id))

    async def _open(self, owner: str) -> str:
        try:
            if self._pause_sync:
                self._pause_sync()
            self._draft = await asyncio.to_thread(self.git.create_draft)
            # The clone contains committed files. Its live checkout can also
            # have local Git directory pointers that reserve some of those paths.
            self._draft_fs = FileSystem(
                self._draft.path, include_patterns=self.fs.include_patterns,
                protected_checkout=self.fs,
            )
            previous = self._publications.get(owner)
            if previous:
                previous.implicit_retry = False
            self._phase = "editing"
            self._reset_timeout()
            return self._active_id
        except Exception:
            try:
                if self._draft is not None:
                    await self._dispose_draft()
            finally:
                self._release()
            raise

    async def end_transaction(
        self, session_id: str, message: str, author: str | None = None,
        sync_remote: str | None = None, sync_branch: str | None = None,
        transaction_id: str | None = None,
    ) -> str:
        if session_id != self._active_session or (
            transaction_id is not None and transaction_id != self._active_id
        ):
            receipt = self._publications.get(session_id)
            if receipt is None or not receipt.matches_retry(transaction_id):
                raise TransactionError("No active transaction for this session.")
            if not receipt.push_pending:
                return receipt.sha
            if self._lock.locked() or self._closing:
                raise TransactionError(f"Commit {receipt.sha} is local. Retry its push when idle.")
            await self._lock.acquire()
            return await self._launch(self._retry_push(receipt))

        if self._phase == "publishing":
            return await asyncio.shield(self._operation)
        self._begin_finalization("publishing")
        return await self._launch(
            self._publish(session_id, message, author, sync_remote, sync_branch)
        )

    async def _publish(self, owner, message, author, remote, branch) -> str:
        try:
            sha, changes = await asyncio.to_thread(
                self.git.publish_draft, self._draft, message, author
            )
        except Exception as exc:
            self._phase = "editing"
            self._reset_timeout()
            raise TransactionError(
                f"Commit failed; the private draft is still open: {exc}"
            ) from exc

        receipt = _Publication(self._active_id, sha, remote, branch, bool(remote and branch))
        self._publications[owner] = receipt
        self._publications.move_to_end(owner)
        # Bound in-memory retry receipts for disconnected sessions.
        if len(self._publications) > 256:
            self._publications.popitem(last=False)
        try:
            await self._dispose_draft()
            if self._on_publish is not None and changes:
                try:
                    result = self._on_publish(changes)
                    if inspect.isawaitable(result):
                        await result
                except (Exception, asyncio.CancelledError):
                    logger.exception("Notification failed for published commit %s", sha)
            return await self._push(receipt)
        finally:
            self._release()

    async def _dispose_draft(self):
        try:
            await asyncio.to_thread(self.git.discard_draft, self._draft)
        except Exception:
            self._cleanup_pending.append(self._draft)
            logger.exception("Unable to remove private worktree %s", self._draft.path)

    async def _push(self, receipt: _Publication) -> str:
        if receipt.push_pending:
            try:
                await asyncio.to_thread(
                    self.git.push_commit, receipt.remote, receipt.branch, receipt.sha
                )
            except Exception as exc:
                raise TransactionError(
                    f"Published commit {receipt.sha} locally. Push failed: {exc}. "
                    "Retry commit in this session to push the same revision."
                ) from exc
            receipt.push_pending = False
        return receipt.sha

    async def _retry_push(self, receipt: _Publication) -> str:
        try:
            return await self._push(receipt)
        finally:
            self._lock.release()

    async def abort_transaction(self, session_id: str, transaction_id: str | None = None) -> None:
        if self._active_session != session_id or (
            transaction_id is not None and transaction_id != self._active_id
        ):
            raise TransactionError("No active transaction for this session.")
        if self._phase == "aborting":
            await asyncio.shield(self._operation)
            return
        self._begin_finalization("aborting")
        await self._launch(self._abort())

    async def _abort(self) -> None:
        try:
            await asyncio.to_thread(self.git.discard_draft, self._draft)
        except Exception:
            logger.exception("Unable to discard private transaction %s", self._active_id)
            self._phase = "editing"
            if not self._closing:
                self._reset_timeout()
            raise
        self._release()

    async def pull_if_idle(self, remote: str, branch: str, recursive: bool):
        if self._closing or self._lock.locked():
            return None
        await self._lock.acquire()

        async def pull():
            try:
                return await asyncio.to_thread(self.git.pull, remote, branch, recursive)
            finally:
                self._lock.release()

        return await self._launch(pull())

    async def close(self) -> None:
        """Drain current Git work and remove only worktrees this manager created."""
        self._closing = True
        self._cancel_timeout()
        if self._operation is not None:
            try:
                await asyncio.shield(self._operation)
            except Exception:
                pass  # Publication conflicts leave a draft for the cleanup below.
        if self._phase == "editing":
            await self.abort_transaction(self._active_session)
        for draft in self._cleanup_pending.copy():
            await asyncio.to_thread(self.git.discard_draft, draft)
            self._cleanup_pending.remove(draft)

    def in_private_transaction(self) -> bool:
        return self._phase == "editing" and self._active_session == _get_current_session_id()

    def current_filesystem(self) -> FileSystem:
        if self.in_private_transaction():
            # Reads can run in a worker thread. The event-loop timer checks
            # this deadline itself, so no TimerHandle is touched from a worker.
            self._deadline = time.monotonic() + self._timeout_seconds
            return self._draft_fs
        return self.fs

    def _writer(self) -> FileSystem:
        if not self.in_private_transaction():
            raise TransactionError("No active transaction. Call start_content_transaction first.")
        self._reset_timeout()
        return self._draft_fs

    def get_transaction_status(self, session_id: str | None = None) -> dict:
        if self._active_id is None:
            return {"has_active_transaction": False}
        result = {
            "has_active_transaction": True,
            "transaction_id": self._active_id,
            "session_id": self._active_session,
            "phase": self._phase,
        }
        if session_id is not None:
            result["owned_by_current_session"] = self._active_session == session_id
        return result

    @property
    def content_dir(self):
        return self.current_filesystem().content_dir

    @property
    def include_patterns(self):
        return self.fs.include_patterns

    def _resolve_path(self, relative_path: str):
        return self.current_filesystem()._resolve_path(relative_path)

    def git_metadata_snapshot(self):
        return self.current_filesystem().git_metadata_snapshot()

    def read_file(self, path: str) -> str:
        return self.current_filesystem().read_file(path)

    def try_read_text(self, path: str, *, discoverable_only: bool = False) -> str | None:
        return self.current_filesystem().try_read_text(path, discoverable_only=discoverable_only)

    def is_discoverable(self, path: str) -> bool:
        return self.current_filesystem().is_discoverable(path)

    def read_bytes(self, path: str) -> bytes:
        return self.current_filesystem().read_bytes(path)

    def list_files(self, relative_path: str = "") -> list:
        return self.current_filesystem().list_files(relative_path)

    def list_all_files(self, relative_path: str = "") -> list:
        return self.current_filesystem().list_all_files(relative_path)

    def file_exists(self, path: str) -> bool:
        return self.current_filesystem().file_exists(path)

    def write_file(self, path: str, content: str) -> None:
        self._writer().write_file(path, content)

    def write_bytes(self, path: str, data: bytes) -> None:
        self._writer().write_bytes(path, data)

    def delete_file(self, path: str) -> None:
        self._writer().delete_file(path)

    def move_file(self, source_path: str, dest_path: str) -> None:
        self._writer().move_file(source_path, dest_path)

    def move_directory(self, source_path: str, dest_path: str) -> list[tuple[str, str]]:
        return self._writer().move_directory(source_path, dest_path)

    def create_directory(self, path: str) -> None:
        self._writer().create_directory(path)
