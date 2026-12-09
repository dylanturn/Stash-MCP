"""Optimistic live-content reads across Git transaction publications and pulls."""

import os
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_GENERATION = "stash-publication.generation"
_JOURNAL = "stash-publication.json"


class PublicationBusyError(RuntimeError):
    """The caller must discard its buffered read and try again."""


class PublicationInProgressError(PublicationBusyError):
    """A checkout operation or its recovery interrupted a read."""


def advance_generation(admin: Path) -> None:
    """Invalidate prior reads under the writer lock, before changing the live tree.

    The journal already marks the publication in progress. Readers in other
    processes observe one complete generation value across the atomic rename.
    """
    descriptor, name = tempfile.mkstemp(dir=admin, prefix=_GENERATION + "-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(uuid.uuid4().bytes)
            stream.flush()
            if os.name == "posix":
                # The nonsecret epoch must also be readable by replica workers.
                os.fchmod(stream.fileno(), 0o600 | (admin.stat().st_mode & 0o044))
            os.fsync(stream.fileno())
        os.replace(temporary, admin / _GENERATION)
        if os.name == "posix":
            directory = os.open(admin, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class LiveReadGuard:
    """Readers never take the writer lock. The caller buffers its result until validation."""

    def __init__(self, admin: Path):
        self._generation = admin / _GENERATION
        self._journal = admin / _JOURNAL

    def start_read(self) -> bytes | None:
        """Record an epoch after checking that the live checkout is available."""
        try:
            try:
                with self._generation.open("rb") as stream:
                    generation = stream.read(17)
                if len(generation) != 16:
                    raise PublicationBusyError("Invalid Git publication generation.")
            except FileNotFoundError:
                generation = None  # No fenced checkout update has started here.
            # Check *after* sampling the generation. An already advanced epoch
            # may still be in the middle of a multi-file checkout.
            try:
                self._journal.lstat()
            except FileNotFoundError:
                return generation
        except OSError as exc:
            raise PublicationBusyError("Cannot check Git publication state. Retry.") from exc
        raise PublicationInProgressError("Git publication is in progress or needs recovery. Retry.")

    def finish_read(self, generation: bytes | None) -> None:
        if self.start_read() != generation:
            raise PublicationInProgressError(
                "Git published changes during this read. Retry the read."
            )

    @contextmanager
    def read(self) -> Iterator[None]:
        """Keep a fully produced result only if the same live generation served it."""
        generation = self.start_read()
        try:
            yield
        finally:
            self.finish_read(generation)
