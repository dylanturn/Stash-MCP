"""Tests for MCP server implementation."""

import hashlib
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from stash_mcp.filesystem import FileNotFoundError, FileSystem
from stash_mcp.mcp_server import (
    EditOperation,
    FileEditOperation,
    MoveOperation,
    _build_heading_tree,
    _get_mime_type,
    create_mcp_server,
    parse_markdown_structure,
)


def _sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@pytest.fixture
def temp_fs():
    """Create a temporary filesystem for testing."""
    with TemporaryDirectory() as tmpdir:
        fs = FileSystem(Path(tmpdir))
        yield fs


@pytest.fixture
def mcp_server(temp_fs):
    """Create a FastMCP server with temporary filesystem."""
    temp_fs.write_file("README.md", "# Root README")
    temp_fs.write_file("docs/README.md", "# Docs README\nSome docs")
    temp_fs.write_file("data.json", '{"key": "value"}')
    return create_mcp_server(temp_fs)


@pytest.fixture
def mock_context():
    """Set up a mock Context in FastMCP's _current_context ContextVar."""
    from fastmcp.server.context import Context, _current_context

    ctx = MagicMock(spec=Context)
    ctx.session = AsyncMock()
    ctx.send_resource_list_changed = AsyncMock()
    token = _current_context.set(ctx)
    yield ctx
    _current_context.reset(token)


# --- Mime type tests ---


def test_get_mime_type_markdown():
    """Test mime type detection for markdown files."""
    assert _get_mime_type("file.md") == "text/markdown"
    assert _get_mime_type("file.markdown") == "text/markdown"


def test_get_mime_type_json():
    """Test mime type detection for JSON files."""
    assert _get_mime_type("file.json") == "application/json"


def test_get_mime_type_yaml():
    """Test mime type detection for YAML files."""
    assert _get_mime_type("file.yaml") == "application/x-yaml"
    assert _get_mime_type("file.yml") == "application/x-yaml"


def test_get_mime_type_default():
    """Test default mime type for unknown extensions."""
    assert _get_mime_type("file.xyz") == "text/plain"
    assert _get_mime_type("file") == "text/plain"


# --- Resource tests ---


async def test_list_resources(mcp_server):
    """Test listing resources returns only README.md files."""
    resources = await mcp_server.get_resources()
    uris = list(resources.keys())
    # Only README.md files should be registered as resources
    assert "stash://README.md" in uris
    assert "stash://docs/README.md" in uris
    # Other files should NOT be in the resource list
    assert "stash://data.json" not in uris


async def test_resource_mime_types(mcp_server):
    """Test that resources have correct mime types."""
    resources = await mcp_server.get_resources()
    md_resource = resources.get("stash://README.md")
    assert md_resource is not None
    assert md_resource.mime_type == "text/markdown"

    # Non-README files should not be registered
    json_resource = resources.get("stash://data.json")
    assert json_resource is None


async def test_resource_templates(mcp_server):
    """Test that resource template is registered."""
    templates = await mcp_server.get_resource_templates()
    assert "stash://{path*}" in templates


async def test_read_resource_via_template(mcp_server):
    """Test reading a resource through the resource template."""
    # README.md is registered, so it can be accessed
    resource = await mcp_server.get_resource("stash://README.md")
    content = resource.fn()
    assert content == "# Root README"


async def test_git_worktree_file_excluded_from_mcp_tools_and_resources(temp_fs):
    from fastmcp import Client
    from mcp.shared.exceptions import McpError

    temp_fs.write_file("guide.md", "Public guide")
    marker = temp_fs.content_dir / ".git"
    marker.write_text("gitdir: example-worktree", encoding="utf-8")

    async with Client(create_mcp_server(temp_fs)) as client:
        normal = await client.read_resource("stash://guide.md")
        assert normal[0].text == "Public guide"
        with pytest.raises(McpError):
            await client.read_resource("stash://.git")

        result = await client.call_tool("read_content_batch", {"paths": [".git", "guide.md"]})
        blocked, allowed = result.data["results"]
        assert blocked["error"] and blocked["content"] is None
        assert allowed["error"] is None and allowed["content"] == "Public guide"


async def test_live_resource_list_omits_relocated_git_metadata(temp_fs):
    from fastmcp import Client
    from mcp.shared.exceptions import McpError

    temp_fs.write_file("README.md", "# Public guide")
    temp_fs.write_file("catalog/README.md", "# Old catalog title")
    # Leave Git tracking off: this server registered both resources at startup.
    async with Client(create_mcp_server(temp_fs)) as client:
        assert {item.description for item in await client.list_resources()} == {
            "Public guide", "Old catalog title",
        }
        subprocess.run(
            ["git", "init", "-q", "--separate-git-dir", temp_fs.content_dir / "catalog",
             temp_fs.content_dir], check=True,
        )
        visible = await client.list_resources()
        assert [(item.name, item.description) for item in visible] == [
            ("README.md", "Public guide"),
        ]
        with pytest.raises(McpError):
            await client.read_resource("stash://catalog/README.md")


# --- Tool tests ---


async def test_list_tools(mcp_server):
    """Test listing tools returns all expected tools."""
    tools = await mcp_server.get_tools()
    tool_names = list(tools.keys())
    assert "create_content" in tool_names
    assert "read_content" in tool_names
    assert "overwrite_content" in tool_names
    assert "edit_content" in tool_names
    assert "edit_content_batch" in tool_names
    assert "delete_content" in tool_names
    assert "list_content" in tool_names
    assert "read_content_batch" in tool_names
    assert "move_content" in tool_names
    assert "move_content_directory" in tool_names
    assert "move_content_batch" in tool_names
    assert "inspect_content_structure" in tool_names
    assert "inspect_content_structure_batch" in tool_names
    assert "find_content" in tool_names
    assert "inspect_content_links" in tool_names


async def test_create_content_tool(temp_fs, mock_context):
    """Test create_content tool creates a file."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("create_content")
    result = await tool.run({"path": "new.md", "content": "# New File"})
    assert "Created: new.md" in str(result.content)
    assert temp_fs.file_exists("new.md")
    assert temp_fs.read_file("new.md") == "# New File"


async def test_create_content_tool_nested_path(temp_fs, mock_context):
    """Test create_content tool creates missing parent directories."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("create_content")
    result = await tool.run({"path": "a/b/c/new.md", "content": "# Nested"})
    assert "Created: a/b/c/new.md" in str(result.content)
    assert temp_fs.file_exists("a/b/c/new.md")
    assert temp_fs.read_file("a/b/c/new.md") == "# Nested"


async def test_create_content_tool_existing_file(mcp_server, temp_fs, mock_context):
    """Test create_content tool errors on existing file."""
    tool = await mcp_server.get_tool("create_content")
    with pytest.raises(ValueError, match="already exists"):
        await tool.run({"path": "README.md", "content": "overwrite"})


async def test_read_content_tool(mcp_server):
    """Test read_content tool reads a file and returns sha."""
    tool = await mcp_server.get_tool("read_content")
    result = await tool.run({"path": "README.md"})
    text = str(result.content)
    assert "# Root README" in text
    assert "sha" in text


async def test_read_content_tool_not_found(mcp_server):
    """Test read_content tool errors on missing file."""
    tool = await mcp_server.get_tool("read_content")
    with pytest.raises(FileNotFoundError):
        await tool.run({"path": "nonexistent.md"})


async def test_read_content_tool_returns_truncated_false_by_default(mcp_server):
    """Test read_content returns truncated=False when max_lines is not provided."""
    tool = await mcp_server.get_tool("read_content")
    result = await tool.run({"path": "README.md"})
    text = str(result.content)
    assert "truncated" in text
    assert '"truncated":false' in text


async def test_read_content_tool_max_lines_truncates(temp_fs):
    """Test read_content truncates content to max_lines lines."""
    temp_fs.write_file("multi.md", "line1\nline2\nline3\nline4\nline5")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")
    result = await tool.run({"path": "multi.md", "max_lines": 2})
    text = str(result.content)
    assert "line1" in text
    assert "line2" in text
    assert "line3" not in text
    assert '"truncated":true' in text  # truncated=True


async def test_read_content_tool_max_lines_sha_is_full_file(temp_fs):
    """Test read_content SHA is computed on full file even when truncated."""
    content = "line1\nline2\nline3"
    temp_fs.write_file("multi.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")
    result = await tool.run({"path": "multi.md", "max_lines": 1})
    text = str(result.content)
    # SHA must match the full file, not just the first line
    assert _sha(content) in text


async def test_read_content_tool_max_lines_no_truncation_when_within_limit(temp_fs):
    """Test read_content returns full content when max_lines >= total lines."""
    content = "line1\nline2\nline3"
    temp_fs.write_file("multi.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")
    result = await tool.run({"path": "multi.md", "max_lines": 10})
    text = str(result.content)
    assert "line1" in text
    assert "line2" in text
    assert "line3" in text
    assert '"truncated":false' in text  # truncated=False


async def test_read_content_tool_max_lines_exact_line_count(temp_fs):
    """Test read_content with max_lines equal to total line count."""
    content = "line1\nline2\nline3"
    temp_fs.write_file("multi.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")
    result = await tool.run({"path": "multi.md", "max_lines": 3})
    text = str(result.content)
    assert "line3" in text
    assert '"truncated":false' in text  # truncated=False


async def test_read_content_tool_max_lines_one(temp_fs):
    """Test read_content with max_lines=1 returns only the first line."""
    temp_fs.write_file("multi.md", "first\nsecond\nthird")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")
    result = await tool.run({"path": "multi.md", "max_lines": 1})
    text = str(result.content)
    assert "first" in text
    assert "second" not in text
    assert '"truncated":true' in text  # truncated=True


async def test_read_content_tool_max_lines_zero_raises(mcp_server):
    """Test read_content rejects max_lines=0 (schema ge=1 or runtime check)."""
    tool = await mcp_server.get_tool("read_content")
    with pytest.raises(
        ValueError, match="max_lines must be a positive integer|greater than or equal to 1"
    ):
        await tool.run({"path": "README.md", "max_lines": 0})


# --- read_content_batch tests ---


async def test_read_content_batch_happy_path(mcp_server):
    """Test read_content_batch returns content and sha for multiple files."""
    tool = await mcp_server.get_tool("read_content_batch")
    result = await tool.run({"paths": ["README.md", "data.json"]})
    text = str(result.content)
    assert "# Root README" in text
    assert _sha("# Root README") in text
    assert "data.json" in text
    assert _sha('{"key": "value"}') in text


async def test_read_content_batch_partial_failure(mcp_server):
    """Test read_content_batch returns error for missing files without aborting."""
    tool = await mcp_server.get_tool("read_content_batch")
    result = await tool.run({"paths": ["README.md", "nonexistent.md"]})
    text = str(result.content)
    # Existing file should be returned successfully
    assert "# Root README" in text
    assert _sha("# Root README") in text
    # Missing file should have an error entry
    assert "nonexistent.md" in text
    assert "error" in text


async def test_read_content_batch_empty_list(mcp_server):
    """Test read_content_batch rejects empty path list."""
    tool = await mcp_server.get_tool("read_content_batch")
    with pytest.raises(ValueError, match="At least one path is required|at least 1 item"):
        await tool.run({"paths": []})


async def test_read_content_batch_over_limit(mcp_server):
    """Test read_content_batch rejects more than 10 paths."""
    tool = await mcp_server.get_tool("read_content_batch")
    with pytest.raises(
        ValueError, match="Maximum 10 files per batch read|at most 10 items"
    ):
        await tool.run({"paths": [f"file{i}.md" for i in range(11)]})


async def test_read_content_batch_duplicate_paths(mcp_server):
    """Test read_content_batch rejects duplicate paths."""
    tool = await mcp_server.get_tool("read_content_batch")
    with pytest.raises(ValueError, match="Duplicate paths are not allowed"):
        await tool.run({"paths": ["README.md", "README.md"]})


async def test_read_content_batch_order_preserved(mcp_server, temp_fs):
    """Test read_content_batch returns results in the same order as input paths."""
    tool = await mcp_server.get_tool("read_content_batch")
    result = await tool.run({"paths": ["data.json", "README.md", "docs/README.md"]})
    # Extract result order from the content string
    text = str(result.content)
    pos_data = text.find("data.json")
    pos_root = text.find('"README.md"')
    pos_docs = text.find("docs/README.md")
    assert pos_data < pos_root < pos_docs


async def test_read_content_batch_all_missing(mcp_server):
    """Test read_content_batch with all missing files returns errors for each."""
    tool = await mcp_server.get_tool("read_content_batch")
    result = await tool.run({"paths": ["missing1.md", "missing2.md"]})
    text = str(result.content)
    assert "missing1.md" in text
    assert "missing2.md" in text
    # No content should be present, only errors
    assert "error" in text


async def test_read_content_batch_truncated_false_by_default(mcp_server):
    """Test read_content_batch includes truncated=False by default."""
    tool = await mcp_server.get_tool("read_content_batch")
    result = await tool.run({"paths": ["README.md"]})
    text = str(result.content)
    assert "truncated" in text
    assert '"truncated":false' in text


async def test_read_content_batch_max_lines_truncates(temp_fs):
    """Test read_content_batch truncates each file to max_lines."""
    temp_fs.write_file("a.md", "line1\nline2\nline3\nline4")
    temp_fs.write_file("b.md", "alpha\nbeta\ngamma")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content_batch")
    result = await tool.run({"paths": ["a.md", "b.md"], "max_lines": 2})
    text = str(result.content)
    assert "line1" in text
    assert "line2" in text
    assert "line3" not in text
    assert "alpha" in text
    assert "beta" in text
    assert "gamma" not in text
    assert '"truncated":true' in text  # at least one truncated=True


async def test_read_content_batch_max_lines_sha_is_full_file(temp_fs):
    """Test read_content_batch SHA is computed on full file even when truncated."""
    content = "line1\nline2\nline3"
    temp_fs.write_file("multi.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content_batch")
    result = await tool.run({"paths": ["multi.md"], "max_lines": 1})
    text = str(result.content)
    assert _sha(content) in text


async def test_read_content_batch_max_lines_zero_raises(mcp_server):
    """Test read_content_batch rejects max_lines=0 (schema ge=1 or runtime check)."""
    tool = await mcp_server.get_tool("read_content_batch")
    with pytest.raises(
        ValueError, match="max_lines must be a positive integer|greater than or equal to 1"
    ):
        await tool.run({"paths": ["README.md"], "max_lines": 0})


async def test_read_content_batch_max_lines_no_truncation_when_within_limit(temp_fs):
    """Test read_content_batch returns full content when max_lines >= total lines."""
    content = "line1\nline2\nline3"
    temp_fs.write_file("multi.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content_batch")
    result = await tool.run({"paths": ["multi.md"], "max_lines": 100})
    text = str(result.content)
    assert "line3" in text
    assert '"truncated":false' in text  # truncated=False


async def test_overwrite_content_tool(mcp_server, temp_fs, mock_context):
    """Test overwrite_content tool updates an existing file."""
    tool = await mcp_server.get_tool("overwrite_content")
    result = await tool.run({"path": "README.md", "content": "# Updated", "sha": _sha("# Root README")})
    assert "Updated: README.md" in str(result.content)
    assert temp_fs.read_file("README.md") == "# Updated"


async def test_delete_content_tool(mcp_server, temp_fs, mock_context):
    """Test delete_content tool deletes a file."""
    tool = await mcp_server.get_tool("delete_content")
    result = await tool.run({"path": "README.md", "sha": _sha("# Root README")})
    assert "Deleted: README.md" in str(result.content)
    assert not temp_fs.file_exists("README.md")


async def test_list_content_tool_recursive(mcp_server):
    """Test list_content tool with recursive option."""
    tool = await mcp_server.get_tool("list_content")
    result = await tool.run({"recursive": True})
    text = str(result.content)
    assert "README.md" in text
    assert "docs/README.md" in text
    assert "data.json" in text


async def test_list_content_tool_non_recursive(mcp_server):
    """Test list_content tool without recursive option."""
    tool = await mcp_server.get_tool("list_content")
    result = await tool.run({"path": "", "recursive": False})
    text = str(result.content)
    assert "README.md" in text
    assert "docs" in text


async def test_move_content_tool(mcp_server, temp_fs, mock_context):
    """Test move_content tool moves a file."""
    tool = await mcp_server.get_tool("move_content")
    result = await tool.run({"source_path": "README.md", "dest_path": "moved.md"})
    assert "Moved: README.md -> moved.md" in str(result.content)
    assert not temp_fs.file_exists("README.md")
    assert temp_fs.file_exists("moved.md")
    assert temp_fs.read_file("moved.md") == "# Root README"


async def test_move_content_tool_nested_dest(mcp_server, temp_fs, mock_context):
    """Test move_content tool creates missing directories for destination."""
    tool = await mcp_server.get_tool("move_content")
    result = await tool.run({"source_path": "data.json", "dest_path": "x/y/z/data.json"})
    assert "Moved: data.json -> x/y/z/data.json" in str(result.content)
    assert not temp_fs.file_exists("data.json")
    assert temp_fs.file_exists("x/y/z/data.json")


# --- Notification tests ---


async def test_create_registers_resource(temp_fs, mock_context):
    """Test that create_content registers README.md files as resources."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("create_content")
    # Create a README.md file
    await tool.run({"path": "README.md", "content": "# New"})
    resources = await mcp.get_resources()
    assert "stash://README.md" in resources

    # Create a non-README file
    await tool.run({"path": "other.md", "content": "# Other"})
    resources = await mcp.get_resources()
    # Non-README files should not be registered
    assert "stash://other.md" not in resources


async def test_create_sends_list_changed(temp_fs, mock_context):
    """Test that create_content sends resource_list_changed only for README.md files."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("create_content")
    
    # Creating README.md should send notification
    await tool.run({"path": "README.md", "content": "# New"})
    mock_context.send_resource_list_changed.assert_awaited_once()
    
    # Reset mock
    mock_context.send_resource_list_changed.reset_mock()
    
    # Creating non-README file should NOT send notification
    await tool.run({"path": "other.md", "content": "# Other"})
    mock_context.send_resource_list_changed.assert_not_awaited()


async def test_overwrite_existing_sends_resource_updated(mcp_server, mock_context):
    """Test that overwriting README.md sends resource_updated notification."""
    tool = await mcp_server.get_tool("overwrite_content")

    # Replace README.md should send resource_updated
    await tool.run({"path": "README.md", "content": "# Changed", "sha": _sha("# Root README")})
    mock_context.session.send_resource_updated.assert_awaited_once()
    call_kwargs = mock_context.session.send_resource_updated.call_args
    assert str(call_kwargs.kwargs["uri"]) == "stash://README.md"

    # Reset mock
    mock_context.session.send_resource_updated.reset_mock()

    # Replace non-README file should NOT send resource_updated
    await tool.run({"path": "data.json", "content": '{"updated": true}', "sha": _sha('{"key": "value"}')})
    mock_context.session.send_resource_updated.assert_not_awaited()


async def test_overwrite_content_rejects_nonexistent_file(temp_fs, mock_context):
    """Test that overwrite_content errors when file does not exist."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("overwrite_content")

    with pytest.raises(FileNotFoundError):
        await tool.run({"path": "nonexistent.md", "content": "# New", "sha": "abc"})


async def test_overwrite_content_rejects_wrong_sha(mcp_server, temp_fs, mock_context):
    """Test that overwrite_content errors when SHA does not match."""
    tool = await mcp_server.get_tool("overwrite_content")

    with pytest.raises(ValueError, match="SHA mismatch"):
        await tool.run({"path": "README.md", "content": "# Changed", "sha": "wrong"})


async def test_delete_unregisters_resource(mcp_server, temp_fs, mock_context):
    """Test that delete_content removes README.md from registry."""
    resources_before = await mcp_server.get_resources()
    assert "stash://README.md" in resources_before

    tool = await mcp_server.get_tool("delete_content")
    await tool.run({"path": "README.md", "sha": _sha("# Root README")})

    resources_after = await mcp_server.get_resources()
    assert "stash://README.md" not in resources_after


async def test_delete_sends_list_changed(mcp_server, temp_fs, mock_context):
    """Test that delete_content sends notification only for README.md."""
    tool = await mcp_server.get_tool("delete_content")

    # Deleting README.md should send notification
    await tool.run({"path": "README.md", "sha": _sha("# Root README")})
    mock_context.send_resource_list_changed.assert_awaited_once()

    # Reset mock
    mock_context.send_resource_list_changed.reset_mock()

    # Deleting non-README file should NOT send notification
    await tool.run({"path": "data.json", "sha": _sha('{"key": "value"}')})
    mock_context.send_resource_list_changed.assert_not_awaited()


async def test_move_updates_resources(mcp_server, temp_fs, mock_context):
    """Test that move_content updates resource registry for README.md."""
    tool = await mcp_server.get_tool("move_content")
    
    # Moving README.md to another README.md location
    await tool.run({"source_path": "README.md", "dest_path": "other/README.md"})
    resources = await mcp_server.get_resources()
    assert "stash://README.md" not in resources
    assert "stash://other/README.md" in resources


async def test_move_sends_list_changed(mcp_server, temp_fs, mock_context):
    """Test that move_content sends notification when README.md is involved."""
    tool = await mcp_server.get_tool("move_content")
    
    # Moving README.md to another location should send notification
    await tool.run({"source_path": "README.md", "dest_path": "other/README.md"})
    mock_context.send_resource_list_changed.assert_awaited_once()
    
    # Reset mock
    mock_context.send_resource_list_changed.reset_mock()
    
    # Moving non-README file should NOT send notification
    await tool.run({"source_path": "data.json", "dest_path": "moved.json"})
    mock_context.send_resource_list_changed.assert_not_awaited()


async def test_move_content_directory_tool(mcp_server, temp_fs, mock_context):
    """Test move_content_directory tool moves an entire directory tree."""
    temp_fs.write_file("srcdir/a.txt", "A")
    temp_fs.write_file("srcdir/sub/b.txt", "B")
    tool = await mcp_server.get_tool("move_content_directory")
    result = await tool.run({"source_path": "srcdir", "dest_path": "dstdir"})
    content = result.content
    assert not (temp_fs.content_dir / "srcdir").exists()
    assert temp_fs.file_exists("dstdir/a.txt")
    assert temp_fs.file_exists("dstdir/sub/b.txt")
    assert any("files_moved" in str(c) for c in content)


async def test_move_content_directory_tool_with_readme(mcp_server, temp_fs, mock_context):
    """Test that move_content_directory updates resource registry for README.md files."""
    temp_fs.write_file("docs/README.md", "# Docs")
    temp_fs.write_file("docs/guide.md", "# Guide")
    # Register the README.md resource first by creating a fresh server
    from stash_mcp.mcp_server import create_mcp_server
    mcp = create_mcp_server(temp_fs)
    uris_before = set((await mcp.get_resources()).keys())
    assert "stash://docs/README.md" in uris_before

    tool = await mcp.get_tool("move_content_directory")
    await tool.run({"source_path": "docs", "dest_path": "archive/docs"})

    uris_after = set((await mcp.get_resources()).keys())
    assert "stash://docs/README.md" not in uris_after
    assert "stash://archive/docs/README.md" in uris_after
    mock_context.send_resource_list_changed.assert_awaited()


async def test_move_content_directory_tool_no_notification_for_non_readme(temp_fs, mock_context):
    """Test that move_content_directory does not send notification when no README.md is involved."""
    temp_fs.write_file("srcdir/file.txt", "content")
    from stash_mcp.mcp_server import create_mcp_server
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("move_content_directory")
    await tool.run({"source_path": "srcdir", "dest_path": "dstdir"})
    mock_context.send_resource_list_changed.assert_not_awaited()


async def test_move_content_directory_tool_into_itself(mcp_server, temp_fs, mock_context):
    """Test that move_content_directory rejects moving a directory into a subdirectory of itself."""
    temp_fs.write_file("src/file.txt", "content")
    tool = await mcp_server.get_tool("move_content_directory")
    with pytest.raises(Exception, match="subdirectory of itself"):
        await tool.run({"source_path": "src", "dest_path": "src/child/src"})


async def test_move_content_directory_tool_dest_exists(mcp_server, temp_fs, mock_context):
    """Test that move_content_directory rejects an already-existing destination."""
    temp_fs.write_file("src/file.txt", "content")
    temp_fs.write_file("dst/other.txt", "other")
    tool = await mcp_server.get_tool("move_content_directory")
    with pytest.raises(Exception, match="already exists"):
        await tool.run({"source_path": "src", "dest_path": "dst"})


# --- move_content_batch tests ---


async def test_move_content_batch_happy_path(mcp_server, temp_fs, mock_context):
    """Test move_content_batch moves multiple files successfully."""
    temp_fs.write_file("a.txt", "A")
    temp_fs.write_file("b.txt", "B")
    tool = await mcp_server.get_tool("move_content_batch")
    result = await tool.run({
        "moves": [
            MoveOperation(source_path="a.txt", dest_path="moved_a.txt"),
            MoveOperation(source_path="b.txt", dest_path="moved_b.txt"),
        ],
    })
    text = str(result.content)
    assert "moved_a.txt" in text
    assert "moved_b.txt" in text
    assert not temp_fs.file_exists("a.txt")
    assert not temp_fs.file_exists("b.txt")
    assert temp_fs.file_exists("moved_a.txt")
    assert temp_fs.file_exists("moved_b.txt")
    assert temp_fs.read_file("moved_a.txt") == "A"
    assert temp_fs.read_file("moved_b.txt") == "B"


async def test_move_content_batch_empty_list(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects an empty list."""
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(
        ValueError, match="At least one move operation is required|at least 1 item"
    ):
        await tool.run({"moves": []})


async def test_move_content_batch_over_limit(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects more than 10 moves."""
    tool = await mcp_server.get_tool("move_content_batch")
    moves = [MoveOperation(source_path=f"src{i}.txt", dest_path=f"dst{i}.txt") for i in range(11)]
    with pytest.raises(ValueError, match="Maximum 10 moves per batch|at most 10 items"):
        await tool.run({"moves": moves})


async def test_move_content_batch_duplicate_sources(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects duplicate source paths."""
    temp_fs.write_file("a.txt", "A")
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="Duplicate source paths"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="a.txt", dest_path="b.txt"),
                MoveOperation(source_path="a.txt", dest_path="c.txt"),
            ],
        })


async def test_move_content_batch_duplicate_destinations(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects duplicate destination paths."""
    temp_fs.write_file("a.txt", "A")
    temp_fs.write_file("b.txt", "B")
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="Duplicate destination paths"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="a.txt", dest_path="dest.txt"),
                MoveOperation(source_path="b.txt", dest_path="dest.txt"),
            ],
        })


async def test_move_content_batch_source_dest_overlap(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects paths that appear as both source and destination."""
    temp_fs.write_file("a.txt", "A")
    temp_fs.write_file("b.txt", "B")
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="both source and destination"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="a.txt", dest_path="b.txt"),
                MoveOperation(source_path="b.txt", dest_path="c.txt"),
            ],
        })


async def test_move_content_batch_missing_source(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects a missing source file."""
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="Source file not found"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="nonexistent.txt", dest_path="dest.txt"),
            ],
        })


async def test_move_content_batch_dest_exists(mcp_server, temp_fs, mock_context):
    """Test move_content_batch rejects when destination already exists."""
    temp_fs.write_file("src.txt", "source")
    temp_fs.write_file("dst.txt", "destination")
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="Destination already exists"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="src.txt", dest_path="dst.txt"),
            ],
        })


async def test_move_content_batch_validation_all_or_nothing(mcp_server, temp_fs, mock_context):
    """Test move_content_batch aborts all moves when any validation fails."""
    temp_fs.write_file("a.txt", "A")
    tool = await mcp_server.get_tool("move_content_batch")
    with pytest.raises(ValueError):
        await tool.run({
            "moves": [
                MoveOperation(source_path="a.txt", dest_path="moved_a.txt"),
                MoveOperation(source_path="nonexistent.txt", dest_path="moved_b.txt"),
            ],
        })
    # a.txt should NOT have been moved
    assert temp_fs.file_exists("a.txt")
    assert not temp_fs.file_exists("moved_a.txt")


async def test_move_content_batch_resource_registration(temp_fs, mock_context):
    """Test move_content_batch updates resource registry for README.md files."""
    temp_fs.write_file("README.md", "# Root")
    temp_fs.write_file("docs/README.md", "# Docs")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("move_content_batch")
    await tool.run({
        "moves": [
            MoveOperation(source_path="README.md", dest_path="archive/README.md"),
            MoveOperation(source_path="docs/README.md", dest_path="archive/docs/README.md"),
        ],
    })
    uris = set((await mcp.get_resources()).keys())
    assert "stash://README.md" not in uris
    assert "stash://docs/README.md" not in uris
    assert "stash://archive/README.md" in uris
    assert "stash://archive/docs/README.md" in uris


async def test_move_content_batch_sends_resource_list_changed(temp_fs, mock_context):
    """Test move_content_batch sends resource_list_changed when README.md is involved."""
    temp_fs.write_file("README.md", "# Root")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("move_content_batch")
    await tool.run({
        "moves": [
            MoveOperation(source_path="README.md", dest_path="archive/README.md"),
        ],
    })
    mock_context.send_resource_list_changed.assert_awaited()


async def test_move_content_batch_no_notification_for_non_readme(temp_fs, mock_context):
    """Test move_content_batch does not send notification when no README.md is involved."""
    temp_fs.write_file("a.txt", "A")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("move_content_batch")
    await tool.run({
        "moves": [
            MoveOperation(source_path="a.txt", dest_path="moved_a.txt"),
        ],
    })
    mock_context.send_resource_list_changed.assert_not_awaited()


async def test_move_content_batch_emits_events(temp_fs, mock_context, event_listener):
    """Test move_content_batch emits CONTENT_MOVED events for each file."""
    temp_fs.write_file("a.txt", "A")
    temp_fs.write_file("b.txt", "B")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("move_content_batch")
    await tool.run({
        "moves": [
            MoveOperation(source_path="a.txt", dest_path="moved_a.txt"),
            MoveOperation(source_path="b.txt", dest_path="moved_b.txt"),
        ],
    })
    assert event_listener.call_count == 2
    event_listener.assert_any_call("content_moved", "moved_a.txt", source_path="a.txt")
    event_listener.assert_any_call("content_moved", "moved_b.txt", source_path="b.txt")


async def test_tools_emit_events(mcp_server, temp_fs, mock_context, event_listener):
    """Test that MCP tools emit events via the event bus."""
    # Test create
    tool = await mcp_server.get_tool("create_content")
    await tool.run({"path": "evt.md", "content": "event test"})
    event_listener.assert_called_with("content_created", "evt.md")

    event_listener.reset_mock()

    # Test overwrite (existing file)
    tool = await mcp_server.get_tool("overwrite_content")
    await tool.run({"path": "evt.md", "content": "updated", "sha": _sha("event test")})
    event_listener.assert_called_with("content_updated", "evt.md")

    event_listener.reset_mock()

    # Test move
    tool = await mcp_server.get_tool("move_content")
    await tool.run({"source_path": "evt.md", "dest_path": "evt2.md"})
    event_listener.assert_called_with("content_moved", "evt2.md", source_path="evt.md")

    event_listener.reset_mock()

    # Test delete
    tool = await mcp_server.get_tool("delete_content")
    await tool.run({"path": "evt2.md", "sha": _sha("updated")})
    event_listener.assert_called_with("content_deleted", "evt2.md")


# --- edit_content tests ---


async def test_edit_content_single_replacement(mcp_server, temp_fs, mock_context):
    """Test edit_content with a single replacement."""
    tool = await mcp_server.get_tool("edit_content")
    original = "# Root README"
    result = await tool.run({
        "file_path": "README.md",
        "sha": _sha(original),
        "edits": [EditOperation(old_string="Root", new_string="Updated")],
    })
    text = str(result.content)
    assert '"result": "ok"' in text or "ok" in text
    assert temp_fs.read_file("README.md") == "# Updated README"
    new_sha = _sha("# Updated README")
    assert new_sha in text


async def test_edit_content_multiple_sequential_edits(mcp_server, temp_fs, mock_context):
    """Test edit_content with multiple edits applied sequentially."""
    tool = await mcp_server.get_tool("edit_content")
    original = "# Root README"
    result = await tool.run({
        "file_path": "README.md",
        "sha": _sha(original),
        "edits": [
            EditOperation(old_string="Root", new_string="My"),
            EditOperation(old_string="README", new_string="Document"),
        ],
    })
    assert temp_fs.read_file("README.md") == "# My Document"


async def test_edit_content_replace_all(mcp_server, temp_fs, mock_context):
    """Test edit_content with replace_all=True for multiple occurrences."""
    temp_fs.write_file("repeat.md", "foo bar foo baz foo")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("edit_content")
    await tool.run({
        "file_path": "repeat.md",
        "sha": _sha("foo bar foo baz foo"),
        "edits": [EditOperation(old_string="foo", new_string="qux", replace_all=True)],
    })
    assert temp_fs.read_file("repeat.md") == "qux bar qux baz qux"


async def test_edit_content_wrong_sha(mcp_server, temp_fs, mock_context):
    """Test edit_content rejects wrong SHA."""
    tool = await mcp_server.get_tool("edit_content")
    with pytest.raises(ValueError, match="SHA mismatch"):
        await tool.run({
            "file_path": "README.md",
            "sha": "wrong",
            "edits": [EditOperation(old_string="Root", new_string="X")],
        })


async def test_edit_content_old_string_not_found(mcp_server, temp_fs, mock_context):
    """Test edit_content raises when old_string is not in file."""
    tool = await mcp_server.get_tool("edit_content")
    with pytest.raises(ValueError, match="old_string not found"):
        await tool.run({
            "file_path": "README.md",
            "sha": _sha("# Root README"),
            "edits": [EditOperation(old_string="NONEXISTENT", new_string="X")],
        })


async def test_edit_content_ambiguous_match(mcp_server, temp_fs, mock_context):
    """Test edit_content raises on ambiguous match when replace_all=False."""
    temp_fs.write_file("dup.md", "aaa bbb aaa")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("edit_content")
    with pytest.raises(ValueError, match="appears 2 times"):
        await tool.run({
            "file_path": "dup.md",
            "sha": _sha("aaa bbb aaa"),
            "edits": [EditOperation(old_string="aaa", new_string="ccc", replace_all=False)],
        })


async def test_edit_content_nonexistent_file(mcp_server, temp_fs, mock_context):
    """Test edit_content raises FileNotFoundError for missing file."""
    tool = await mcp_server.get_tool("edit_content")
    with pytest.raises(FileNotFoundError):
        await tool.run({
            "file_path": "nonexistent.md",
            "sha": "abc",
            "edits": [EditOperation(old_string="x", new_string="y")],
        })


async def test_edit_content_sends_resource_updated_for_readme(mcp_server, temp_fs, mock_context):
    """Test edit_content sends resource_updated for README.md but not other files."""
    tool = await mcp_server.get_tool("edit_content")

    # Edit README.md should send resource_updated
    await tool.run({
        "file_path": "README.md",
        "sha": _sha("# Root README"),
        "edits": [EditOperation(old_string="Root", new_string="Edited")],
    })
    mock_context.session.send_resource_updated.assert_awaited_once()

    mock_context.session.send_resource_updated.reset_mock()

    # Edit non-README file should NOT send resource_updated
    await tool.run({
        "file_path": "data.json",
        "sha": _sha('{"key": "value"}'),
        "edits": [EditOperation(old_string="value", new_string="updated")],
    })
    mock_context.session.send_resource_updated.assert_not_awaited()


async def test_edit_content_emits_event(mcp_server, temp_fs, mock_context, event_listener):
    """Test edit_content emits CONTENT_UPDATED event."""
    tool = await mcp_server.get_tool("edit_content")
    await tool.run({
        "file_path": "README.md",
        "sha": _sha("# Root README"),
        "edits": [EditOperation(old_string="Root", new_string="Evt")],
    })
    event_listener.assert_called_with("content_updated", "README.md")


# --- edit_content_batch tests ---


async def test_edit_content_batch_two_files(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch edits two files successfully."""
    tool = await mcp_server.get_tool("edit_content_batch")
    result = await tool.run({
        "edit_operations": [
            FileEditOperation(
                file_path="README.md",
                sha=_sha("# Root README"),
                edits=[EditOperation(old_string="Root", new_string="Multi")],
            ),
            FileEditOperation(
                file_path="data.json",
                sha=_sha('{"key": "value"}'),
                edits=[EditOperation(old_string="value", new_string="new_value")],
            ),
        ],
    })
    assert temp_fs.read_file("README.md") == "# Multi README"
    assert temp_fs.read_file("data.json") == '{"key": "new_value"}'
    text = str(result.content)
    assert "ok" in text


async def test_edit_content_batch_atomicity_bad_sha(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch aborts all if one file has bad SHA."""
    tool = await mcp_server.get_tool("edit_content_batch")
    with pytest.raises(ValueError, match="SHA mismatch"):
        await tool.run({
            "edit_operations": [
                FileEditOperation(
                    file_path="README.md",
                    sha=_sha("# Root README"),
                    edits=[EditOperation(old_string="Root", new_string="Changed")],
                ),
                FileEditOperation(
                    file_path="data.json",
                    sha="wrong_sha",
                    edits=[EditOperation(old_string="value", new_string="x")],
                ),
            ],
        })
    # Neither file should have been modified
    assert temp_fs.read_file("README.md") == "# Root README"
    assert temp_fs.read_file("data.json") == '{"key": "value"}'


async def test_edit_content_batch_atomicity_bad_edit(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch aborts all if one file's edit fails."""
    tool = await mcp_server.get_tool("edit_content_batch")
    with pytest.raises(ValueError, match="old_string not found"):
        await tool.run({
            "edit_operations": [
                FileEditOperation(
                    file_path="README.md",
                    sha=_sha("# Root README"),
                    edits=[EditOperation(old_string="Root", new_string="Changed")],
                ),
                FileEditOperation(
                    file_path="data.json",
                    sha=_sha('{"key": "value"}'),
                    edits=[EditOperation(old_string="NONEXISTENT", new_string="x")],
                ),
            ],
        })
    # Neither file should have been modified
    assert temp_fs.read_file("README.md") == "# Root README"
    assert temp_fs.read_file("data.json") == '{"key": "value"}'


async def test_edit_content_batch_duplicate_paths(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch rejects duplicate file paths."""
    tool = await mcp_server.get_tool("edit_content_batch")
    with pytest.raises(ValueError, match="Duplicate"):
        await tool.run({
            "edit_operations": [
                FileEditOperation(
                    file_path="README.md",
                    sha=_sha("# Root README"),
                    edits=[EditOperation(old_string="Root", new_string="A")],
                ),
                FileEditOperation(
                    file_path="README.md",
                    sha=_sha("# Root README"),
                    edits=[EditOperation(old_string="Root", new_string="B")],
                ),
            ],
        })


async def test_edit_content_batch_returns_per_file_results(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch returns correct per-file result structure."""
    tool = await mcp_server.get_tool("edit_content_batch")
    result = await tool.run({
        "edit_operations": [
            FileEditOperation(
                file_path="README.md",
                sha=_sha("# Root README"),
                edits=[EditOperation(old_string="Root", new_string="Result")],
            ),
            FileEditOperation(
                file_path="data.json",
                sha=_sha('{"key": "value"}'),
                edits=[EditOperation(old_string="value", new_string="done")],
            ),
        ],
    })
    text = str(result.content)
    assert "README.md" in text
    assert "data.json" in text
    assert _sha("# Result README") in text
    assert _sha('{"key": "done"}') in text



# --- Agent-guidance tests: error messages, schema descriptions, instructions ---


def _txn_server(tmpdir: Path):
    from tests.test_transactions import _make_tm

    tm, _ = _make_tm(tmpdir)
    return create_mcp_server(tm, git_backend=tm.git)


async def test_create_content_existing_file_error_names_real_tools(
    mcp_server, temp_fs, mock_context
):
    """The already-exists error must point at tools that actually exist."""
    tool = await mcp_server.get_tool("create_content")
    with pytest.raises(ValueError) as exc_info:
        await tool.run({"path": "README.md", "content": "overwrite"})
    message = str(exc_info.value)
    assert "overwrite_content" in message
    assert "edit_content" in message
    assert "update_content" not in message


async def test_edit_content_batch_empty_list(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch rejects an empty list."""
    tool = await mcp_server.get_tool("edit_content_batch")
    with pytest.raises(
        ValueError, match="At least one edit operation is required|at least 1 item"
    ):
        await tool.run({"edit_operations": []})


async def test_edit_content_batch_over_limit(mcp_server, temp_fs, mock_context):
    """Test edit_content_batch rejects more than 10 files."""
    tool = await mcp_server.get_tool("edit_content_batch")
    ops = [
        FileEditOperation(
            file_path=f"f{i}.md",
            sha=_sha("x"),
            edits=[EditOperation(old_string="a", new_string="b")],
        )
        for i in range(11)
    ]
    with pytest.raises(ValueError, match="Maximum 10 files per batch edit|at most 10 items"):
        await tool.run({"edit_operations": ops})


async def test_read_content_returns_total_lines(temp_fs):
    """read_content reports the full file's line count even when truncated."""
    import json

    temp_fs.write_file("multi.md", "l1\nl2\nl3\nl4\nl5\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content")

    result = await tool.run({"path": "multi.md", "max_lines": 2})
    data = json.loads(str(result.content[0].text))
    assert data["truncated"] is True
    assert data["total_lines"] == 5

    result = await tool.run({"path": "multi.md"})
    data = json.loads(str(result.content[0].text))
    assert data["truncated"] is False
    assert data["total_lines"] == 5


async def test_read_content_batch_returns_total_lines(temp_fs):
    """read_content_batch reports per-file total_lines; None on error entries."""
    import json

    temp_fs.write_file("a.md", "1\n2\n3\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("read_content_batch")
    result = await tool.run({"paths": ["a.md", "missing.md"], "max_lines": 1})
    data = json.loads(str(result.content[0].text))
    by_path = {r["path"]: r for r in data["results"]}
    assert by_path["a.md"]["total_lines"] == 3
    assert by_path["a.md"]["truncated"] is True
    assert by_path["missing.md"]["total_lines"] is None
    assert by_path["missing.md"]["error"] is not None


async def test_server_instructions_default_mode(mcp_server):
    """Writable non-transactional server: sha workflow yes, transactions no."""
    instructions = mcp_server.instructions
    assert instructions
    assert "read_content" in instructions
    assert "edit_content" in instructions
    assert "start_content_transaction" not in instructions
    assert "read-only" not in instructions


async def test_server_instructions_read_only(temp_fs, monkeypatch):
    """Read-only server: instructions say so and skip the write workflow."""
    # Patch the Config reference mcp_server actually uses — an earlier test
    # reloads stash_mcp.config, so patching by fresh import can miss it.
    monkeypatch.setattr("stash_mcp.mcp_server.Config.READ_ONLY", True)
    mcp = create_mcp_server(temp_fs)
    instructions = mcp.instructions
    assert "read-only" in instructions
    assert "start_content_transaction" not in instructions
    assert "create_content" not in await mcp.get_tools()


async def test_server_instructions_transaction_mode(tmp_path):
    """Transaction-gated server: instructions describe the transaction workflow."""
    mcp = _txn_server(tmp_path)
    instructions = mcp.instructions
    assert "start_content_transaction" in instructions
    assert "commit_content_transaction" in instructions


async def test_write_tool_descriptions_note_transactions_when_gated(tmp_path):
    """Write tools warn about transaction gating only on gated servers."""
    mcp = _txn_server(tmp_path)
    tools = await mcp.get_tools()
    for name in (
        "create_content",
        "overwrite_content",
        "edit_content",
        "edit_content_batch",
        "delete_content",
        "move_content",
        "move_content_directory",
        "move_content_batch",
    ):
        assert "start_content_transaction" in tools[name].description, name


async def test_write_tool_descriptions_no_transaction_note_when_plain(mcp_server):
    """Plain servers must not mention transactions in write tool descriptions."""
    tools = await mcp_server.get_tools()
    assert "start_content_transaction" not in tools["create_content"].description


async def test_tool_schemas_have_parameter_descriptions(mcp_server):
    """Top-level tool parameters carry descriptions in the JSON schema."""
    tools = await mcp_server.get_tools()
    checks = {
        "read_content": "path",
        "read_content_batch": "paths",
        "create_content": "path",
        "overwrite_content": "sha",
        "edit_content": "file_path",
        "delete_content": "sha",
        "list_content": "recursive",
        "move_content": "dest_path",
        "inspect_content_structure": "path",
    }
    for tool_name, param in checks.items():
        schema = tools[tool_name].parameters
        assert schema["properties"][param].get("description"), f"{tool_name}.{param}"


async def test_batch_schemas_carry_max_items(mcp_server):
    """Batch list parameters expose the 10-item cap in their schemas."""
    tools = await mcp_server.get_tools()
    assert tools["read_content_batch"].parameters["properties"]["paths"]["maxItems"] == 10
    assert tools["edit_content_batch"].parameters["properties"]["edit_operations"]["maxItems"] == 10
    assert tools["move_content_batch"].parameters["properties"]["moves"]["maxItems"] == 10


def test_line_helpers_match_splitlines():
    """_count_lines/_truncate_lines mirror splitlines(keepends=True) for \\n text."""
    from stash_mcp.mcp_server import _count_lines, _truncate_lines

    cases = ["", "a", "a\n", "a\nb", "a\nb\n", "a\n\nb", "\n", "\n\n", "x\ny\nz\n"]
    for text in cases:
        lines = text.splitlines(keepends=True)
        assert _count_lines(text) == len(lines), repr(text)
        for max_lines in (1, 2, 3, 10):
            expected_content = "".join(lines[:max_lines])
            expected_truncated = len(lines) > max_lines
            got_content, got_truncated = _truncate_lines(text, max_lines)
            if expected_truncated:
                assert (got_content, got_truncated) == (expected_content, True), (
                    repr(text), max_lines)
            else:
                assert (got_content, got_truncated) == (text, False), (repr(text), max_lines)


# --- Read-only mode tests ---

WRITE_TOOL_NAMES = {
    "create_content",
    "overwrite_content",
    "edit_content",
    "edit_content_batch",
    "delete_content",
    "move_content",
    "move_content_directory",
    "move_content_batch",
}
# search_content is omitted here because it is only registered when a
# search_engine is passed to create_mcp_server(); it is not a write tool.
READ_TOOL_NAMES = {"read_content", "read_content_batch", "list_content"}


async def test_read_only_mode_omits_write_tools(temp_fs):
    """Test that write tools are not registered when READ_ONLY=True."""
    with patch("stash_mcp.mcp_server.Config.READ_ONLY", True):
        mcp = create_mcp_server(temp_fs)
        tool_names = set((await mcp.get_tools()).keys())
        for name in WRITE_TOOL_NAMES:
            assert name not in tool_names, f"Write tool '{name}' should not be in read-only mode"
        for name in READ_TOOL_NAMES:
            assert name in tool_names, f"Read tool '{name}' should be registered in read-only mode"


async def test_default_mode_includes_all_tools(temp_fs):
    """Test that all tools are registered when READ_ONLY=False (default)."""
    with patch("stash_mcp.mcp_server.Config.READ_ONLY", False):
        mcp = create_mcp_server(temp_fs)
        tool_names = set((await mcp.get_tools()).keys())
        for name in WRITE_TOOL_NAMES | READ_TOOL_NAMES:
            assert name in tool_names, f"Tool '{name}' should be registered in default mode"


# --- Server name config tests ---


def test_server_name_from_env():
    """Test that STASH_SERVER_NAME env var is reflected in Config.SERVER_NAME."""
    import importlib

    import stash_mcp.config as config_module

    with patch.dict("os.environ", {"STASH_SERVER_NAME": "my-custom-server"}):
        importlib.reload(config_module)
        assert config_module.Config.SERVER_NAME == "my-custom-server"
    importlib.reload(config_module)


def test_server_name_default():
    """Test that SERVER_NAME defaults to 'stash-mcp' when env var is not set."""
    import importlib
    import os

    import stash_mcp.config as config_module

    env = {k: v for k, v in os.environ.items() if k != "STASH_SERVER_NAME"}
    with patch.dict("os.environ", env, clear=True):
        importlib.reload(config_module)
        assert config_module.Config.SERVER_NAME == "stash-mcp"
    importlib.reload(config_module)


async def test_server_name_used_in_mcp_server(temp_fs):
    """Test that the MCP server uses Config.SERVER_NAME."""
    with patch("stash_mcp.mcp_server.Config.SERVER_NAME", "test-server"):
        mcp = create_mcp_server(temp_fs)
        assert mcp.name == "test-server"


# --- inspect_content_structure tests ---


def test_parse_markdown_structure_typical_doc():
    """Test parsing a typical markdown document with nested headings."""
    content = "# Title\n\n## Section 1\n\n### Subsection\n\n## Section 2\n"
    sections = parse_markdown_structure(content)
    assert len(sections) == 1
    assert sections[0]["heading"] == "Title"
    assert sections[0]["level"] == 1
    assert len(sections[0]["children"]) == 2
    assert sections[0]["children"][0]["heading"] == "Section 1"
    assert sections[0]["children"][0]["children"][0]["heading"] == "Subsection"
    assert sections[0]["children"][1]["heading"] == "Section 2"


def test_parse_markdown_structure_no_headings():
    """Test parsing a file with no headings returns empty list."""
    content = "Just some plain text.\nNo headings here.\n"
    sections = parse_markdown_structure(content)
    assert sections == []


def test_parse_markdown_structure_skips_code_blocks():
    """Test that headings inside fenced code blocks are skipped."""
    content = "# Real Heading\n\n```\n# Fake Heading\n```\n\n## Another Real\n"
    sections = parse_markdown_structure(content)
    assert len(sections) == 1
    assert sections[0]["heading"] == "Real Heading"
    assert len(sections[0]["children"]) == 1
    assert sections[0]["children"][0]["heading"] == "Another Real"


def test_parse_markdown_structure_level_skipping():
    """Test that level skipping (h1 -> h3) is handled gracefully."""
    content = "# Top\n\n### Deep\n\n## Middle\n"
    sections = parse_markdown_structure(content)
    assert len(sections) == 1
    assert sections[0]["heading"] == "Top"
    # h3 nests under h1 because there's no h2
    assert len(sections[0]["children"]) == 2
    assert sections[0]["children"][0]["heading"] == "Deep"
    assert sections[0]["children"][0]["level"] == 3
    assert sections[0]["children"][1]["heading"] == "Middle"


def test_parse_markdown_structure_line_numbers():
    """Test that line numbers are 1-based and accurate."""
    content = "# First\nsome text\n## Second\n"
    sections = parse_markdown_structure(content)
    assert sections[0]["line_number"] == 1
    assert sections[0]["children"][0]["line_number"] == 3


def test_build_heading_tree_multiple_top_level():
    """Test building a tree with multiple top-level headings."""
    flat = [
        {"heading": "A", "level": 1, "line_number": 1, "children": []},
        {"heading": "B", "level": 1, "line_number": 5, "children": []},
    ]
    tree = _build_heading_tree(flat)
    assert len(tree) == 2
    assert tree[0]["heading"] == "A"
    assert tree[1]["heading"] == "B"


async def test_inspect_content_structure_tool_typical(temp_fs):
    """Test inspect_content_structure returns correct nested structure."""
    content = "# Title\n\n## Section 1\n\n### Subsection\n\n## Section 2\n"
    temp_fs.write_file("doc.md", content)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    result = await tool.run({"path": "doc.md"})
    text = str(result.content)
    assert "Title" in text
    assert "Section 1" in text
    assert "Subsection" in text
    assert "Section 2" in text


async def test_inspect_content_structure_tool_title_field(temp_fs):
    """Test inspect_content_structure returns title from first h1."""
    temp_fs.write_file("titled.md", "# My Title\n\n## Sub\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    result = await tool.run({"path": "titled.md"})
    text = str(result.content)
    assert '"title":"My Title"' in text or "My Title" in text


async def test_inspect_content_structure_tool_no_h1_title_null(temp_fs):
    """Test inspect_content_structure returns null title when no h1 exists."""
    temp_fs.write_file("no_h1.md", "## Section\n\n### Subsection\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    result = await tool.run({"path": "no_h1.md"})
    text = str(result.content)
    assert '"title":null' in text


async def test_inspect_content_structure_tool_rejects_non_markdown(temp_fs):
    """Test inspect_content_structure raises ValueError for non-markdown files."""
    temp_fs.write_file("data.json", '{"key": "value"}')
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    with pytest.raises(ValueError, match="only supports markdown files"):
        await tool.run({"path": "data.json"})


async def test_inspect_content_structure_tool_file_not_found(temp_fs):
    """Test inspect_content_structure raises FileNotFoundError for missing files."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    with pytest.raises(FileNotFoundError):
        await tool.run({"path": "missing.md"})


async def test_inspect_content_structure_tool_path_in_result(temp_fs):
    """Test inspect_content_structure includes the path in the result."""
    temp_fs.write_file("docs/guide.md", "# Guide\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure")
    result = await tool.run({"path": "docs/guide.md"})
    text = str(result.content)
    assert "docs/guide.md" in text


# --- inspect_content_structure_batch tests ---


@pytest.mark.anyio
async def test_inspect_content_structure_batch_happy_path(temp_fs):
    """Test inspect_content_structure_batch returns structure for multiple files."""
    temp_fs.write_file("a.md", "# Alpha\n\n## Section A\n")
    temp_fs.write_file("b.md", "# Beta\n\n## Section B\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    result = await tool.run({"paths": ["a.md", "b.md"]})
    text = str(result.content)
    assert "Alpha" in text
    assert "Beta" in text
    assert "Section A" in text
    assert "Section B" in text


@pytest.mark.anyio
async def test_inspect_content_structure_batch_empty_list(temp_fs):
    """Test inspect_content_structure_batch rejects empty path list."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    with pytest.raises(ValueError, match="At least one path is required|at least 1 item"):
        await tool.run({"paths": []})


@pytest.mark.anyio
async def test_inspect_content_structure_batch_over_limit(temp_fs):
    """Test inspect_content_structure_batch rejects more than 10 paths."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    paths = [f"file{i}.md" for i in range(11)]
    with pytest.raises(ValueError, match="Maximum 10 files per batch|at most 10 items"):
        await tool.run({"paths": paths})


@pytest.mark.anyio
async def test_inspect_content_structure_batch_duplicate_paths(temp_fs):
    """Test inspect_content_structure_batch rejects duplicate paths."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    with pytest.raises(ValueError, match="Duplicate paths are not allowed"):
        await tool.run({"paths": ["a.md", "a.md"]})


@pytest.mark.anyio
async def test_inspect_content_structure_batch_partial_failure(temp_fs):
    """Test inspect_content_structure_batch returns error for missing files without aborting."""
    temp_fs.write_file("exists.md", "# Exists\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    result = await tool.run({"paths": ["exists.md", "missing.md"]})
    text = str(result.content)
    assert "Exists" in text
    assert "missing.md" in text
    assert "error" in text.lower()


@pytest.mark.anyio
async def test_inspect_content_structure_batch_non_markdown(temp_fs):
    """Test inspect_content_structure_batch returns error for non-markdown files without aborting."""
    temp_fs.write_file("doc.md", "# Doc\n")
    temp_fs.write_file("data.json", '{"key": "value"}')
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    result = await tool.run({"paths": ["doc.md", "data.json"]})
    text = str(result.content)
    assert "Doc" in text
    assert "only supports markdown files" in text


@pytest.mark.anyio
async def test_inspect_content_structure_batch_order_preserved(temp_fs):
    """Test inspect_content_structure_batch preserves result order matching input paths."""
    temp_fs.write_file("first.md", "# First\n")
    temp_fs.write_file("second.md", "# Second\n")
    temp_fs.write_file("third.md", "# Third\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    import json
    result = await tool.run({"paths": ["third.md", "first.md", "second.md"]})
    data = json.loads(str(result.content[0].text))
    paths = [r["path"] for r in data["results"]]
    assert paths == ["third.md", "first.md", "second.md"]


@pytest.mark.anyio
async def test_inspect_content_structure_batch_title_field(temp_fs):
    """Test inspect_content_structure_batch extracts title from first h1."""
    temp_fs.write_file("titled.md", "# My Title\n\n## Sub\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    result = await tool.run({"paths": ["titled.md"]})
    text = str(result.content)
    assert "My Title" in text


@pytest.mark.anyio
async def test_inspect_content_structure_batch_no_h1_title_null(temp_fs):
    """Test inspect_content_structure_batch returns null title when no h1 exists."""
    temp_fs.write_file("no_h1.md", "## Section\n\n### Subsection\n")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    import json
    result = await tool.run({"paths": ["no_h1.md"]})
    data = json.loads(str(result.content[0].text))
    assert data["results"][0]["title"] is None


@pytest.mark.anyio
async def test_inspect_content_structure_batch_all_missing(temp_fs):
    """Test inspect_content_structure_batch returns errors for all missing files."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("inspect_content_structure_batch")
    import json
    result = await tool.run({"paths": ["missing1.md", "missing2.md"]})
    data = json.loads(str(result.content[0].text))
    for r in data["results"]:
        assert r["title"] is None
        assert r["sections"] is None
        assert r["error"] is not None


# --- find_content tests ---


def _find_data(result):
    import json
    return json.loads(str(result.content[0].text))


@pytest.mark.anyio
async def test_find_content_literal_match(temp_fs):
    """Literal substring match returns every occurrence."""
    temp_fs.write_file("a.md", "alpha\nfoo bar\nbaz")
    temp_fs.write_file("b.md", "foo again\nnope")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": "foo"}))
    paths = sorted((m["file_path"], m["line_number"]) for m in data["matches"])
    assert paths == [("a.md", 2), ("b.md", 1)]
    assert data["truncated"] is False
    assert data["files_scanned"] == 2


@pytest.mark.anyio
async def test_find_content_literal_treats_metacharacters_as_literal(temp_fs):
    """Regex metacharacters in literal mode are escaped, not interpreted."""
    temp_fs.write_file("a.md", "value: 1.0\nvalue: 1X0")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": "1.0"}))
    line_nums = [m["line_number"] for m in data["matches"]]
    assert line_nums == [1]


@pytest.mark.anyio
async def test_find_content_regex_match(temp_fs):
    """Regex mode interprets metacharacters."""
    temp_fs.write_file("a.md", "value: 1.0\nvalue: 1X0\nvalue: 1_0")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": r"1.0", "is_regex": True}))
    assert len(data["matches"]) == 3


@pytest.mark.anyio
async def test_find_content_invalid_regex(temp_fs):
    """Invalid regex raises ValueError."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    with pytest.raises(ValueError, match="Invalid regex"):
        await tool.run({"pattern": "[unclosed", "is_regex": True})


@pytest.mark.anyio
async def test_find_content_case_insensitive_default(temp_fs):
    """Default is case-insensitive."""
    temp_fs.write_file("a.md", "Foo\nFOO\nfoo")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": "foo"}))
    assert len(data["matches"]) == 3


@pytest.mark.anyio
async def test_find_content_case_sensitive(temp_fs):
    """case_sensitive=True respects case."""
    temp_fs.write_file("a.md", "Foo\nFOO\nfoo")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(
        await tool.run({"pattern": "foo", "case_sensitive": True})
    )
    line_nums = [m["line_number"] for m in data["matches"]]
    assert line_nums == [3]


@pytest.mark.anyio
async def test_find_content_file_types_filter(temp_fs):
    """file_types restricts matches to listed extensions."""
    temp_fs.write_file("a.md", "needle")
    temp_fs.write_file("b.py", "needle")
    temp_fs.write_file("c.json", '"needle"')
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(
        await tool.run({"pattern": "needle", "file_types": ".md,.py"})
    )
    paths = sorted({m["file_path"] for m in data["matches"]})
    assert paths == ["a.md", "b.py"]


@pytest.mark.anyio
async def test_find_content_path_prefix(temp_fs):
    """path_prefix restricts the walk to a subtree."""
    temp_fs.write_file("docs/a.md", "needle")
    temp_fs.write_file("src/b.md", "needle")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(
        await tool.run({"pattern": "needle", "path_prefix": "docs"})
    )
    paths = [m["file_path"] for m in data["matches"]]
    assert paths == ["docs/a.md"]


@pytest.mark.anyio
async def test_find_content_context_lines(temp_fs):
    """context_lines includes surrounding lines."""
    temp_fs.write_file("a.md", "line1\nline2\nMATCH\nline4\nline5")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(
        await tool.run({"pattern": "MATCH", "context_lines": 2})
    )
    m = data["matches"][0]
    assert m["context_before"] == ["line1", "line2"]
    assert m["context_after"] == ["line4", "line5"]


@pytest.mark.anyio
async def test_find_content_max_results_truncates(temp_fs):
    """max_results caps total matches and sets truncated flag."""
    temp_fs.write_file("a.md", "hit\n" * 10)
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(
        await tool.run({"pattern": "hit", "max_results": 3})
    )
    assert len(data["matches"]) == 3
    assert data["truncated"] is True


@pytest.mark.anyio
async def test_find_content_max_results_ceiling(temp_fs):
    """max_results above ceiling raises ValueError."""
    from stash_mcp.config import Config
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    with pytest.raises(ValueError, match="exceeds ceiling"):
        await tool.run(
            {"pattern": "x", "max_results": Config.FIND_MAX_RESULTS_CEILING + 1}
        )


@pytest.mark.anyio
async def test_find_content_empty_pattern(temp_fs):
    """Empty pattern raises ValueError."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    with pytest.raises(ValueError, match="non-empty"):
        await tool.run({"pattern": ""})


@pytest.mark.anyio
async def test_find_content_context_lines_capped(temp_fs):
    """context_lines above 10 raises ValueError."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    with pytest.raises(ValueError, match="capped at 10"):
        await tool.run({"pattern": "x", "context_lines": 11})


@pytest.mark.anyio
async def test_find_content_empty_results(temp_fs):
    """No matches returns empty list, not an error."""
    temp_fs.write_file("a.md", "nothing here")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": "absent"}))
    assert data["matches"] == []
    assert data["truncated"] is False
    assert data["files_scanned"] == 1


@pytest.mark.anyio
async def test_find_content_skips_binary_files(temp_fs):
    """Binary files (by MIME) are skipped without errors."""
    temp_fs.write_file("a.md", "needle")
    # PNG: not in _SEARCHABLE_MIMES
    (temp_fs.content_dir / "image.png").write_bytes(b"\x89PNG\r\n\x1a\nneedle")
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    data = _find_data(await tool.run({"pattern": "needle"}))
    paths = [m["file_path"] for m in data["matches"]]
    assert paths == ["a.md"]
    assert data["files_scanned"] == 1


@pytest.mark.anyio
async def test_find_content_invalid_path_prefix(temp_fs):
    """path_prefix that escapes the content root raises ValueError."""
    mcp = create_mcp_server(temp_fs)
    tool = await mcp.get_tool("find_content")
    with pytest.raises(ValueError):
        await tool.run({"pattern": "x", "path_prefix": "../escape"})


# --- link tools: inspect_content_links and move/delete link reporting ---


@pytest.fixture
def linked_fs(temp_fs):
    """A small store whose documents reference each other."""
    temp_fs.write_file("index.md", "# Home\n\n[guide](docs/guide.md) ![logo](img/logo.png)")
    temp_fs.write_file("docs/guide.md", "# Guide\n\n[home](../index.md) [notes](notes.md)")
    temp_fs.write_file("docs/notes.md", "No heading. [guide](guide.md) [gone](missing.md)")
    temp_fs.write_file("img/logo.png", "png")
    return temp_fs


async def test_inspect_content_links_incoming_and_outgoing(linked_fs):
    tool = await create_mcp_server(linked_fs).get_tool("inspect_content_links")
    data = _find_data(await tool.run({"path": "docs/guide.md"}))
    assert data == {
        "path": "docs/guide.md",
        "exists": True,
        "incoming": [
            {"path": "docs/notes.md", "title": None, "kind": "link"},
            {"path": "index.md", "title": "Home", "kind": "link"},
        ],
        "outgoing": [
            {"path": "docs/notes.md", "kind": "link", "exists": True},
            {"path": "index.md", "kind": "link", "exists": True},
        ],
        "incoming_count": 2,
        "outgoing_count": 2,
        "truncated": False,
        "unscanned_files": [],
        "unscanned_count": 0,
    }


async def test_inspect_content_links_flags_broken_and_embedded(linked_fs):
    tool = await create_mcp_server(linked_fs).get_tool("inspect_content_links")
    notes = _find_data(await tool.run({"path": "/docs/./notes.md"}))
    assert notes["path"] == "docs/notes.md"
    assert {"path": "docs/missing.md", "kind": "link", "exists": False} in notes["outgoing"]
    logo = _find_data(await tool.run({"path": "img/logo.png"}))
    assert logo["incoming"] == [{"path": "index.md", "title": "Home", "kind": "embed"}]
    assert logo["outgoing"] == []


async def test_inspect_content_links_missing_file_lists_dangling_references(linked_fs):
    tool = await create_mcp_server(linked_fs).get_tool("inspect_content_links")
    data = _find_data(await tool.run({"path": "docs/missing.md"}))
    assert data["exists"] is False
    assert [link["path"] for link in data["incoming"]] == ["docs/notes.md"]


async def test_inspect_content_links_rejects_directories_and_escapes(linked_fs):
    from stash_mcp.filesystem import InvalidPathError

    tool = await create_mcp_server(linked_fs).get_tool("inspect_content_links")
    with pytest.raises(ValueError, match="is a directory"):
        await tool.run({"path": "docs"})
    with pytest.raises(InvalidPathError):
        await tool.run({"path": "../outside.md"})


async def test_inspect_content_links_truncates_long_lists(temp_fs):
    temp_fs.write_file("hub.md", "# Hub")
    for i in range(205):
        temp_fs.write_file(f"spokes/s{i:03d}.md", "[hub](../hub.md)")
    tool = await create_mcp_server(temp_fs).get_tool("inspect_content_links")
    data = _find_data(await tool.run({"path": "hub.md"}))
    assert len(data["incoming"]) == 200
    assert data["incoming_count"] == 205
    assert data["truncated"] is True


async def test_move_content_reports_broken_links(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("move_content")
    result = await tool.run({"source_path": "docs/guide.md", "dest_path": "archive/guide.md"})
    text = result.content[0].text
    assert text.startswith("Moved: docs/guide.md -> archive/guide.md")
    assert "3 links broken by this move" in text
    # Other files still pointing at the old path.
    assert "- docs/notes.md: links to 'docs/guide.md', now at 'archive/guide.md'" in text
    assert "- index.md: links to 'docs/guide.md', now at 'archive/guide.md'" in text
    # The moved file's own relative link to a sibling it left behind...
    assert "- archive/guide.md: its link to 'docs/notes.md' no longer resolves" in text
    # ...but not '../index.md', which resolves the same from the new folder.
    assert "its link to 'index.md'" not in text


async def test_move_content_without_broken_links_is_unchanged(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("move_content")
    linked_fs.write_file("loose.md", "# Loose")
    result = await tool.run({"source_path": "loose.md", "dest_path": "kept/loose.md"})
    assert result.content[0].text == "Moved: loose.md -> kept/loose.md"


async def test_move_content_directory_reports_only_links_it_broke(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("move_content_directory")
    data = _find_data(await tool.run({"source_path": "docs", "dest_path": "guides"}))
    assert data["files_moved"] == 2
    assert data["link_check"] == "complete"
    assert "unscanned_files" not in data
    # guide.md <-> notes.md are relative links between files that moved
    # together, and guide.md -> ../index.md still resolves: none are reported.
    assert data["broken_links"] == [
        {"file": "index.md", "old_target": "docs/guide.md", "new_target": "guides/guide.md"},
    ]
    assert "broken_links_total" not in data


async def test_move_content_directory_reports_links_to_the_moved_folder(
    linked_fs, mock_context
):
    linked_fs.write_file("toc.md", "[all docs](docs/) and [browse](/ui/browse/docs/)")
    tool = await create_mcp_server(linked_fs).get_tool("move_content_directory")
    data = _find_data(await tool.run({"source_path": "docs/", "dest_path": "guides"}))
    assert {"file": "toc.md", "old_target": "docs", "new_target": "guides"} in (
        data["broken_links"]
    )


async def test_move_content_batch_reports_broken_links(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("move_content_batch")
    data = _find_data(await tool.run({
        "moves": [
            MoveOperation(source_path="img/logo.png", dest_path="assets/logo.png"),
            MoveOperation(source_path="docs/notes.md", dest_path="docs/journal.md"),
        ],
    }))
    assert [r["result"] for r in data["results"]] == ["ok", "ok"]
    assert data["broken_links"] == [
        {"file": "docs/guide.md", "old_target": "docs/notes.md",
         "new_target": "docs/journal.md"},
        {"file": "index.md", "old_target": "img/logo.png", "new_target": "assets/logo.png"},
    ]


async def test_move_content_directory_caps_broken_links(temp_fs, mock_context):
    for i in range(55):
        temp_fs.write_file(f"old/f{i:02d}.md", f"# {i}")
        temp_fs.write_file(f"refs/r{i:02d}.md", f"[f](../old/f{i:02d}.md)")
    tool = await create_mcp_server(temp_fs).get_tool("move_content_directory")
    data = _find_data(await tool.run({"source_path": "old", "dest_path": "new"}))
    assert len(data["broken_links"]) == 50
    assert data["broken_links_total"] == 55


async def test_delete_content_reports_dangling_references(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("delete_content")
    content = linked_fs.read_file("docs/guide.md")
    result = await tool.run({"path": "docs/guide.md", "sha": _sha(content)})
    text = result.content[0].text
    assert text.startswith("Deleted: docs/guide.md")
    assert (
        "2 files still reference the deleted file and now have dangling links: "
        "docs/notes.md, index.md"
    ) in text


async def test_delete_content_without_references_is_unchanged(linked_fs, mock_context):
    tool = await create_mcp_server(linked_fs).get_tool("delete_content")
    content = linked_fs.read_file("index.md")
    linked_fs.write_file("docs/guide.md", "# Guide")
    result = await tool.run({"path": "index.md", "sha": _sha(content)})
    assert result.content[0].text == "Deleted: index.md"


async def test_move_content_batch_checks_after_the_link_scan(linked_fs, mock_context):
    """A destination created while the link scan runs must abort the whole batch."""
    from stash_mcp.links import LinkIndex

    class _RacingIndex(LinkIndex):
        def snapshot(self):
            # Another request lands while this one is waiting on the scan.
            linked_fs.write_file("taken.md", "someone else's file")
            return super().snapshot()

    mcp = create_mcp_server(linked_fs, link_index=_RacingIndex(linked_fs))
    tool = await mcp.get_tool("move_content_batch")
    with pytest.raises(ValueError, match="Destination already exists: taken.md"):
        await tool.run({
            "moves": [
                MoveOperation(source_path="index.md", dest_path="home.md"),
                MoveOperation(source_path="docs/notes.md", dest_path="taken.md"),
            ],
        })
    assert linked_fs.file_exists("index.md")
    assert not linked_fs.file_exists("home.md")
    assert linked_fs.read_file("taken.md") == "someone else's file"


async def test_move_succeeds_when_link_scan_fails(linked_fs, mock_context):
    from stash_mcp.links import LinkIndex

    class _FailingIndex(LinkIndex):
        def snapshot(self):
            raise OSError("scan failed")

    mcp = create_mcp_server(linked_fs, link_index=_FailingIndex(linked_fs))
    tool = await mcp.get_tool("move_content_batch")
    data = _find_data(await tool.run({
        "moves": [MoveOperation(source_path="index.md", dest_path="home.md")],
    }))
    # The move happened, and the result says the link check did not.
    assert data == {
        "results": [{"source": "index.md", "destination": "home.md", "result": "ok"}],
        "link_check": "unavailable",
    }
    assert linked_fs.file_exists("home.md")

    directory = await mcp.get_tool("move_content_directory")
    data = _find_data(await directory.run({"source_path": "docs", "dest_path": "guides"}))
    assert data["link_check"] == "unavailable"
    assert "broken_links" not in data

    single = await mcp.get_tool("move_content")
    result = await single.run({"source_path": "home.md", "dest_path": "start.md"})
    text = result.content[0].text
    assert text.startswith("Moved: home.md -> start.md")
    assert "Links were not checked" in text


async def test_delete_says_when_links_were_not_checked(linked_fs, mock_context):
    from stash_mcp.links import LinkIndex

    class _FailingIndex(LinkIndex):
        def backlinks(self, path):
            raise OSError("scan failed")

    mcp = create_mcp_server(linked_fs, link_index=_FailingIndex(linked_fs))
    tool = await mcp.get_tool("delete_content")
    content = linked_fs.read_file("docs/guide.md")
    result = await tool.run({"path": "docs/guide.md", "sha": _sha(content)})
    text = result.content[0].text
    assert text.startswith("Deleted: docs/guide.md")
    assert "Links were not checked" in text
    assert not linked_fs.file_exists("docs/guide.md")


async def test_tools_report_documents_the_link_scan_skipped(linked_fs, mock_context):
    """An unreadable document may hold links; results must not pass as complete."""
    (linked_fs.content_dir / "docs" / "binary.md").write_bytes(b"\xff\xfe[x](guide.md)")
    linked_fs.write_file("loose.md", "# Loose")
    mcp = create_mcp_server(linked_fs)

    inspect = _find_data(
        await (await mcp.get_tool("inspect_content_links")).run({"path": "docs/guide.md"})
    )
    assert inspect["unscanned_files"] == ["docs/binary.md"]
    assert inspect["unscanned_count"] == 1

    result = await (await mcp.get_tool("move_content")).run(
        {"source_path": "loose.md", "dest_path": "kept/loose.md"}
    )
    text = result.content[0].text
    assert text.startswith("Moved: loose.md -> kept/loose.md")
    assert "Link check incomplete: 1 document could not be scanned" in text
    assert "docs/binary.md" in text

    batch = _find_data(await (await mcp.get_tool("move_content_batch")).run({
        "moves": [MoveOperation(source_path="kept/loose.md", dest_path="loose.md")],
    }))
    assert batch["link_check"] == "partial"
    assert batch["broken_links"] == []
    assert batch["unscanned_files"] == ["docs/binary.md"]

    # The unscanned document moves with its folder and is named by its new path.
    directory = _find_data(await (await mcp.get_tool("move_content_directory")).run(
        {"source_path": "docs", "dest_path": "guides"}
    ))
    assert directory["link_check"] == "partial"
    assert directory["unscanned_files"] == ["guides/binary.md"]

    content = linked_fs.read_file("loose.md")
    result = await (await mcp.get_tool("delete_content")).run(
        {"path": "loose.md", "sha": _sha(content)}
    )
    text = result.content[0].text
    assert text.startswith("Deleted: loose.md")
    assert "Link check incomplete" in text
    assert "guides/binary.md" in text


async def test_link_tools_work_with_transactions(tmp_path, mock_context):
    from stash_mcp.git_backend import GitBackend

    mcp = _txn_server(tmp_path)
    fs = FileSystem(tmp_path)
    fs.write_file("a.md", "# A")
    fs.write_file("b.md", "[a](a.md)")
    GitBackend(tmp_path).commit("Seed linked files")
    await (await mcp.get_tool("start_content_transaction")).run({})
    result = await (await mcp.get_tool("move_content")).run(
        {"source_path": "a.md", "dest_path": "moved/a.md"}
    )
    assert "- b.md: links to 'a.md', now at 'moved/a.md'" in result.content[0].text
    data = _find_data(
        await (await mcp.get_tool("inspect_content_links")).run({"path": "moved/a.md"})
    )
    assert data["incoming"] == []
    await (await mcp.get_tool("abort_content_transaction")).run({})
    assert fs.file_exists("a.md")


async def test_server_instructions_mention_link_tools(mcp_server):
    assert "inspect_content_links" in mcp_server.instructions


async def test_git_tools_read_canonical_content_paths(tmp_path):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from stash_mcp.git_backend import GitBackend
    from tests.test_transactions import _init_repo

    _init_repo(tmp_path)
    fs = FileSystem(tmp_path)
    fs.write_file("guides/[v1].md", "initial\n")
    backend = GitBackend(tmp_path)
    backend.commit("Add versioned guide")
    fs.write_file("guides/[v1].md", "updated\n")
    (tmp_path / "guide.md").symlink_to("guides/[v1].md")
    async with Client(create_mcp_server(fs, git_backend=backend)) as client:
        history = await client.call_tool("log_content", {"path": "./guide.md"})
        assert "Add versioned guide" in history.content[0].text
        diff = await client.call_tool("diff_content", {"path": "/guide.md", "ref": "HEAD"})
        assert "+updated" in diff.content[0].text
        with pytest.raises(ToolError, match="Select a file"):
            await client.call_tool("diff_content", {"path": "guides", "ref": "HEAD"})
        blame = await client.call_tool("blame_content", {"path": "guide.md"})
        assert "updated" in blame.content[0].text


async def test_public_mcp_batch_retries_if_git_publishes_between_files(tmp_path, monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from stash_mcp.git_backend import GitBackend
    from stash_mcp.publication_guard import advance_generation
    from tests.test_transactions import _init_repo

    _init_repo(tmp_path)
    fs = FileSystem(tmp_path)
    fs.write_file("guide.md", "second file")
    server = create_mcp_server(fs, git_backend=GitBackend(tmp_path))
    read = fs.read_file

    def read_during_publication(path):
        if path == "guide.md":
            advance_generation(tmp_path / ".git")
        return read(path)

    args = {"paths": ["README.md", "guide.md"]}
    async with Client(server) as client:
        with monkeypatch.context() as during:
            during.setattr(fs, "read_file", read_during_publication)
            with pytest.raises(ToolError, match="Retry the read"):
                await client.call_tool("read_content_batch", args)
        retried = await client.call_tool("read_content_batch", args)
        assert [item["content"] for item in retried.data["results"]] == ["# Test\n", "second file"]


async def test_two_http_sessions_see_only_their_own_draft(tmp_path, monkeypatch, event_listener):
    import asyncio
    import socket

    import uvicorn
    from fastmcp import Client
    from mcp.shared.exceptions import McpError

    from stash_mcp.config import Config
    from stash_mcp.main import create_app
    from tests.test_transactions import _init_repo

    _init_repo(tmp_path)
    monkeypatch.setattr(Config, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(Config, "GIT_TRACKING", True)
    monkeypatch.setattr(Config, "METRICS_ENABLED", False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        server = uvicorn.Server(uvicorn.Config(create_app(), log_level="error", ws="none"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if serving.done():
                        await serving
                    await asyncio.sleep(0.01)

            async with Client(url) as owner, Client(url) as reader:
                await owner.call_tool("start_content_transaction")
                status = (await owner.call_tool("list_content_transactions")).data
                tid = status["transaction_id"]
                await owner.call_tool("create_content", {
                    "path": "draft/README.md", "content": "# Private Guide\n[Home](../README.md)",
                })
                await owner.call_tool("overwrite_content", {
                    "path": "README.md", "sha": _sha("# Test\n"), "content": "# Private Root",
                })

                private = {r.name: r.description for r in await owner.list_resources()}
                public = {r.name: r.description for r in await reader.list_resources()}
                assert private == {"README.md": "Private Root", "draft/README.md": "Private Guide"}
                assert public == {"README.md": "Test"}
                assert (await owner.read_resource("stash://draft/README.md"))[0].text.startswith(
                    "# Private Guide"
                )
                assert (await reader.read_resource("stash://README.md"))[0].text == "# Test\n"
                with pytest.raises(McpError):
                    await reader.read_resource("stash://draft/README.md")
                for client, count in ((owner, 1), (reader, 0)):
                    links = await client.call_tool("inspect_content_links", {"path": "README.md"})
                    assert links.data["incoming_count"] == count
                for client, private_draft in ((owner, True), (reader, False)):
                    batch = await client.call_tool(
                        "read_content_batch", {"paths": ["README.md", "draft/README.md"]}
                    )
                    assert bool(batch.data["results"][1]["error"]) != private_draft
                    diff = await client.call_tool(
                        "diff_content", {"path": "/README.md", "ref": "HEAD"}
                    )
                    assert ("+# Private Root" in diff.content[0].text) == private_draft
                assert (tmp_path / "README.md").read_text() == "# Test\n"
                event_listener.assert_not_called()

                await owner.call_tool("commit_content_transaction", {
                    "transaction_id": tid, "message": "Publish guide",
                })
                assert {r.name for r in await reader.list_resources()} == private.keys()
                assert (await reader.read_resource("stash://README.md"))[0].text == "# Private Root"
                assert event_listener.call_count == 2
                event_listener.assert_any_call("content_updated", "README.md")
                event_listener.assert_any_call("content_created", "draft/README.md")
        finally:
            server.should_exit = True
            await serving


async def test_stdio_transaction_abort_keeps_public_tree_intact(tmp_path):
    import sys

    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    from tests.test_transactions import _init_repo

    _init_repo(tmp_path)
    transport = StdioTransport(
        command=sys.executable, args=["-m", "stash_mcp.server"],
        cwd=str(Path(__file__).resolve().parents[1]), keep_alive=False,
        env={"STASH_CONTENT_ROOT": str(tmp_path), "STASH_GIT_TRACKING": "true",
             "STASH_METRICS_ENABLED": "false"},
    )
    async with Client(transport) as client:
        await client.call_tool("start_content_transaction")
        await client.call_tool("create_content", {"path": "note.md", "content": "draft"})
        result = await client.call_tool("read_content", {"path": "note.md"})
        assert result.data["content"] == "draft"
        assert not (tmp_path / "note.md").exists()
        await client.call_tool("abort_content_transaction")
        assert not (tmp_path / "note.md").exists()
        listed = await client.call_tool("list_content", {"recursive": True})
        assert "note.md" not in listed.content[0].text
