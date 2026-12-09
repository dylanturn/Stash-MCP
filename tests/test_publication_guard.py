"""Readers in separate server processes share the repository's publication state."""

import multiprocessing
import os
import stat
from pathlib import Path

import pytest

from stash_mcp.publication_guard import LiveReadGuard, PublicationBusyError, advance_generation


def _publish(admin: Path, tree: Path, entered, finish):
    journal = admin / "stash-publication.json"
    journal.write_text("test intent")
    advance_generation(admin)
    (tree / "first").write_text("new")
    entered.set()
    if not finish.wait(15):
        raise TimeoutError("test reader did not finish")
    (tree / "second").write_text("new")
    journal.unlink()


def test_readers_overlap_without_excluding_other_readers(tmp_path):
    a, b = LiveReadGuard(tmp_path), LiveReadGuard(tmp_path)
    with a.read(), b.read():
        assert a.start_read() is None
    advance_generation(tmp_path)
    with a.read(), b.read():
        assert a.start_read() == b.start_read()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_generation_inherits_only_shared_read_bits_from_git_directory(tmp_path):
    marker = tmp_path / "stash-publication.generation"
    for directory_mode, expected in ((0o700, 0o600), (0o770, 0o640), (0o775, 0o644)):
        tmp_path.chmod(directory_mode)
        advance_generation(tmp_path)
        assert stat.S_IMODE(marker.stat().st_mode) == expected


def test_other_process_publication_rejects_partial_and_fully_overlapping_reads(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in ("first", "second"):
        (tree / name).write_text("old")
    guard = LiveReadGuard(tmp_path)
    old = guard.start_read()
    assert (tree / "first").read_text() == "old"
    ctx = multiprocessing.get_context("spawn")
    entered, finish = ctx.Event(), ctx.Event()
    publisher = ctx.Process(target=_publish, args=(tmp_path, tree, entered, finish))
    publisher.start()
    try:
        assert entered.wait(15)
        assert (tree / "first").read_text() != (tree / "second").read_text()
        with pytest.raises(PublicationBusyError):
            guard.start_read()
        with pytest.raises(PublicationBusyError):
            guard.finish_read(old)
    finally:
        finish.set()
        publisher.join(15)
    assert publisher.exitcode == 0
    with pytest.raises(PublicationBusyError):
        guard.finish_read(old)
    with guard.read():
        assert (tree / "first").read_text() == (tree / "second").read_text() == "new"


def test_guard_keeps_unrelated_errors_and_rejects_unreadable_state(tmp_path):
    guard = LiveReadGuard(tmp_path)
    with pytest.raises(ValueError, match="unrelated"):
        with guard.read():
            raise ValueError("unrelated")
    (tmp_path / "stash-publication.generation").write_bytes(b"truncated")
    with pytest.raises(PublicationBusyError):
        guard.start_read()


def test_interrupted_publication_stays_blocked_until_recovered(tmp_path):
    guard = LiveReadGuard(tmp_path)
    old = guard.start_read()
    journal = tmp_path / "stash-publication.json"
    journal.touch()
    advance_generation(tmp_path)
    with pytest.raises(PublicationBusyError):
        guard.start_read()
    journal.unlink()
    with pytest.raises(PublicationBusyError):
        guard.finish_read(old)
    assert guard.start_read() is not None
