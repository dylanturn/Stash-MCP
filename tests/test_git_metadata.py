"""File access boundaries for relocated repositories and worktree metadata."""

import subprocess

import pytest

from stash_mcp.filesystem import FileSystem, InvalidPathError


def note(directory, name="note.md"):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("fixture")
    return path


@pytest.mark.parametrize("marker_type", ["gitfile", "symlink", "symlinked-gitfile"])
@pytest.mark.parametrize("patterns", [None, ["**/*.md"]])
def test_nested_relocated_metadata_and_ordinary_aliases(tmp_path, marker_type, patterns):
    root = tmp_path / "store"
    admin = root / "data" / "admin"
    original = note(admin)
    note(root / "docs", "public.md")
    worktree = root / "group" / "project"
    worktree.mkdir(parents=True)
    marker = worktree / ".git"
    if marker_type == "gitfile":
        marker.write_text("gitdir: ../../data/admin\n")
    elif marker_type == "symlink":
        marker.symlink_to(admin, target_is_directory=True)
    else:
        pointer = note(root / "pointers", "location")
        pointer.write_text("gitdir: ../../data/admin\n")
        marker.symlink_to(pointer)
    (root / "alias.md").symlink_to(admin / "note.md")
    (root / "folder").symlink_to(admin, target_is_directory=True)

    fs = FileSystem(root, include_patterns=patterns)
    assert fs.list_all_files() == ["docs/public.md"]
    assert "admin" not in dict(fs.list_files("data"))
    assert "alias.md" not in dict(fs.list_files())
    if marker_type == "symlinked-gitfile":
        with pytest.raises(InvalidPathError):
            fs.read_file("pointers/location")
    for path in ["data/admin/note.md", "alias.md", "folder/note.md"]:
        assert fs.try_read_text(path) is None
        assert fs.try_read_text(path, discoverable_only=True) is None
        assert not fs.is_discoverable(path)
        assert not fs.file_exists(path)
        for operation, args in [
            (fs.read_bytes, (path,)), (fs.write_file, (path, "change")),
            (fs.delete_file, (path,)), (fs.move_file, (path, "moved.md")),
        ]:
            with pytest.raises(InvalidPathError):
                operation(*args)
    with pytest.raises(InvalidPathError):
        fs.move_directory("data", "moved")
    with pytest.raises(InvalidPathError):
        fs.move_directory("group", "moved")
    assert original.read_text() == "fixture"
    assert fs.read_file("docs/public.md") == "fixture"


def test_commondir_and_layout_changes_are_seen_by_existing_instance(tmp_path):
    root = tmp_path / "store"
    admin = tmp_path / "external-worktree-admin"
    admin.mkdir()
    note(root / "old")
    note(root / "new")
    worktree = root / "nested" / "project"
    worktree.mkdir(parents=True)
    fs = FileSystem(root)
    assert fs.is_discoverable("old/note.md")

    pointer = admin / "commondir"
    pointer.write_text("../store/old\n")
    marker = worktree / ".git"
    marker.write_text(f"gitdir: {admin}\n")
    assert fs.try_read_text("old/note.md") is None
    assert fs.read_file("new/note.md") == "fixture"

    pointer.write_text("../store/new\n")
    assert fs.read_file("old/note.md") == "fixture"
    assert fs.try_read_text("new/note.md") is None
    assert fs.list_all_files() == ["old/note.md"]

    marker.unlink()
    assert fs.read_file("new/note.md") == "fixture"


def test_detached_admin_and_its_ancestor_remain_protected(tmp_path):
    root = tmp_path / "store"
    bare = root / "backups" / "repository"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    note(bare)
    fs = FileSystem(root)
    assert fs.try_read_text("backups/repository/note.md") is None
    assert fs.list_all_files() == []
    with pytest.raises(InvalidPathError):
        fs.move_directory("backups", "moved")


def test_draft_cannot_read_or_move_published_metadata_missing_its_marker(tmp_path):
    live = tmp_path / "live"
    draft = tmp_path / "draft"
    for root in [live, draft]:
        note(root / "data" / "admin")
        note(root, "public.md")
    (live / "project").mkdir()
    (live / "project" / ".git").write_text("gitdir: ../data/admin\n")
    fs = FileSystem(draft, protected_checkout=FileSystem(live))
    assert fs.list_all_files() == ["public.md"]
    assert fs.try_read_text("data/admin/note.md") is None
    with pytest.raises(InvalidPathError):
        fs.move_directory("data", "moved")
    fs.write_file("public.md", "draft")


def test_snapshot_detects_mid_operation_reclassification(tmp_path):
    fs = FileSystem(tmp_path)
    note(tmp_path / "review")
    with pytest.raises(InvalidPathError, match="Git metadata changed"):
        with fs.git_metadata_snapshot():
            assert fs.read_file("review/note.md") == "fixture"
            (tmp_path / ".git").write_text("gitdir: review\n")
    assert fs.try_read_text("review/note.md") is None


def test_a_store_root_inside_an_admin_directory_is_also_protected(tmp_path):
    bare = tmp_path / "repository"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    area = bare / "area"
    note(area)
    fs = FileSystem(area)
    with pytest.raises(InvalidPathError):
        fs.read_file("note.md")


def test_stable_checks_do_not_enumerate_the_store_again(tmp_path, monkeypatch):
    import os

    fs = FileSystem(tmp_path)
    for directory in ["one", "two", "three"]:
        note(tmp_path / directory)
    assert fs.read_file("one/note.md") == "fixture"

    enumerated = []
    original = os.scandir

    def counted(path):
        enumerated.append(path)
        return original(path)

    monkeypatch.setattr(os, "scandir", counted)
    assert fs.is_discoverable("one/note.md")
    assert fs.is_discoverable("two/note.md")
    assert enumerated == []

    (tmp_path / "three" / ".git").write_text("gitdir: ../one\n")
    assert fs.try_read_text("one/note.md") is None
    assert enumerated == [tmp_path / "three"]
