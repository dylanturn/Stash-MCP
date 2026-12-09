"""MCP Server implementation for Stash using FastMCP."""

import asyncio
import base64
import binascii
import functools
import hashlib
import inspect
import logging
import posixpath
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.resources import FunctionResource
from fastmcp.server.context import Context
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import Middleware
from mcp.types import ToolAnnotations
from pydantic import AnyUrl, BaseModel, Field

from .config import Config
from .events import CONTENT_CREATED, CONTENT_DELETED, CONTENT_MOVED, CONTENT_UPDATED, emit
from .filesystem import FileNotFoundError, FileSystem, FileSystemError, InvalidPathError
from .links import BrokenLink, LinkIndex, LinkSnapshot, broken_by_moves
from .metrics import get_metrics
from .transactions import TransactionError, TransactionManager, session_key

logger = logging.getLogger(__name__)


class EditOperation(BaseModel):
    """A single string-replacement edit."""

    old_string: str = Field(description="The exact text to find in the file")
    new_string: str = Field(description="The text to replace it with")
    replace_all: bool = Field(
        default=False,
        description="Replace every occurrence (True) or require exactly one match (False)",
    )


class FileEditOperation(BaseModel):
    """Edits targeting a single file, used by edit_content_batch."""

    file_path: str = Field(description="File path relative to content root")
    sha: str = Field(
        description="SHA-256 hex digest of the file's current full content, from read_content"
    )
    edits: list[EditOperation] = Field(description="Ordered list of edits to apply")


class MoveOperation(BaseModel):
    """A single file move operation."""

    source_path: str = Field(description="Current file path relative to content root")
    dest_path: str = Field(
        description="New file path relative to content root; must not already exist"
    )


# Shared parameter annotations so every tool's JSON schema carries
# per-parameter descriptions (clients surface these to agents).
ContentPath = Annotated[
    str,
    Field(description="File path relative to content root (POSIX-style, no leading slash)"),
]
FileSha = Annotated[
    str,
    Field(
        description="SHA-256 hex digest of the file's current full content, "
        "as returned by read_content"
    ),
]
MaxLines = Annotated[
    int | None,
    Field(
        ge=1,
        description="Maximum number of lines to return from the beginning of the "
        "file. Omit to return the full content — there is no offset parameter",
    ),
]

# Appended to write-tool descriptions when writes are transaction-gated.
_TXN_NOTE = (
    "\n\nNote: this server gates writes behind transactions. Call "
    "start_content_transaction before using this tool, then "
    "commit_content_transaction to persist the changes."
)


def _build_instructions(
    *,
    read_only: bool,
    search_enabled: bool,
    git_enabled: bool,
    transactions_active: bool,
) -> str:
    """Assemble the server-level instructions string sent to MCP clients."""
    parts = [
        "Stash is a file-backed document store. All paths are POSIX-style and "
        "relative to the content root, with no leading slash (e.g. 'docs/guide.md'). "
        "Start with list_content(recursive=true) to discover files."
    ]
    parts.append(
        "Documents reference each other with links, images and stash-embed blocks. "
        "inspect_content_links lists what references a file and what it references, "
        "with every link resolved to a content-root path."
    )
    if read_only:
        parts.append(
            "This server is read-only: content can be listed and read but not modified."
        )
    else:
        parts.append(
            "Writing a file creates missing parent directories automatically; there "
            "is no separate mkdir step. To modify a file, call read_content first to "
            "get its sha, then edit_content (targeted string replacement, preferred "
            "for small changes) or overwrite_content (full replace). create_content "
            "is only for files that do not exist yet; delete_content also requires "
            "the sha. upload_content stores base64-encoded documents and images "
            "(not executables or archives). Moving or deleting a file can break "
            "links; the move and delete tools report the links they broke so you can fix them in the same change. "
            "That report covers links, images and embeds, not plain-text mentions of a "
            "path, and states when the check could not run or was incomplete."
        )
    if transactions_active:
        parts.append(
            "Writes are gated behind transactions: call start_content_transaction "
            "before any create/edit/overwrite/move/delete, make the changes, then "
            "commit_content_transaction with a commit message to persist them (or "
            "abort_content_transaction to discard). Idle transactions are "
            "auto-aborted after a timeout. Pass the returned transaction_id when retrying "
            "commit or abort. File, literal-search and link tools show the "
            "owner their private edits. Semantic search and Git history show published content."
        )
    if search_enabled:
        parts.append(
            "search_content finds content by meaning and returns ranked snippets; "
            "follow up with read_content to retrieve full files."
        )
    if git_enabled:
        parts.append(
            "log_content, diff_content, and blame_content expose the git history "
            "of any file."
        )
    return "\n\n".join(parts)


# Mime type mapping for common extensions
MIME_TYPES: dict[str, str] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".json": "application/json",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".ts": "application/typescript",
    ".py": "text/x-python",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".rst": "text/x-rst",
    ".log": "text/plain",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".bmp": "image/bmp",
    ".mmd": "text/x-mermaid",
    ".mermaid": "text/x-mermaid",
    ".gantt": "text/x-gantt",
}

# Only files matching this name are exposed as MCP resources.
# All other files remain accessible via tools and the resource template.
RESOURCE_FILENAME = "README.md"


def _is_resource_file(path: str) -> bool:
    """Check if a file should be exposed as an MCP resource."""
    # Normalize to POSIX-style path and remove trailing slashes to handle
    # inputs with OS-native separators or accidental trailing separators.
    normalized = path.replace("\\", "/").rstrip("/")
    return PurePosixPath(normalized).name == RESOURCE_FILENAME


def _get_mime_type(path: str) -> str:
    """Get mime type for a file path based on extension."""
    suffix = PurePosixPath(path).suffix.lower()
    return MIME_TYPES.get(suffix, "text/plain")


# Mime types that find_content treats as text-searchable. Anything outside
# this set (images, binaries) is skipped without attempting to read.
_SEARCHABLE_MIMES: frozenset[str] = frozenset({
    "text/markdown",
    "text/plain",
    "application/json",
    "application/x-yaml",
    "application/xml",
    "text/html",
    "text/css",
    "application/javascript",
    "application/typescript",
    "text/x-python",
    "text/csv",
    "text/tab-separated-values",
    "application/toml",
    "text/x-rst",
    "text/x-mermaid",
    "text/x-gantt",
    # SVG is XML text — may legitimately contain searchable strings.
    "image/svg+xml",
})


def _is_searchable(path: str) -> bool:
    # Require a known extension. Falling back through _get_mime_type would
    # treat unknown suffixes (.pdf, .bin, no extension at all) as
    # "text/plain" and let them through the allowlist.
    suffix = PurePosixPath(path).suffix.lower()
    mime = MIME_TYPES.get(suffix)
    return mime is not None and mime in _SEARCHABLE_MIMES


def _get_description(fs: FileSystem, path: str) -> str:
    """Get description for a file from frontmatter or first line."""
    try:
        content = fs.read_file(path)
        lines = content.strip().splitlines()
        if not lines:
            return f"Content file: {path}"
        first_line = lines[0].strip()
        # Strip markdown heading markers
        if first_line.startswith("#"):
            first_line = first_line.lstrip("# ").strip()
        return first_line[:100] if first_line else f"Content file: {path}"
    except Exception:
        return f"Content file: {path}"


def _count_lines(text: str) -> int:
    """Number of newline-delimited lines in *text* (0 for empty).

    Content read through the filesystem layer is universal-newline
    translated, so counting "\\n" matches line semantics without
    materializing a splitlines() list.
    """
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _truncate_lines(text: str, max_lines: int) -> tuple[str, bool]:
    """Return the first *max_lines* lines of *text* and whether it was cut.

    Equivalent to joining the first *max_lines* entries of
    ``text.splitlines(keepends=True)`` but without allocating the list.
    """
    pos = -1
    for _ in range(max_lines):
        pos = text.find("\n", pos + 1)
        if pos == -1:
            return text, False
    if pos + 1 >= len(text):
        return text, False
    return text[: pos + 1], True


def _apply_edits(content: str, edits: list[EditOperation], path: str) -> str:
    """Apply a sequence of string-replacement edits to *content*.

    Raises ``ValueError`` if any edit is invalid (empty old_string, not found,
    or ambiguous when replace_all is False).
    """
    for edit in edits:
        if not edit.old_string:
            raise ValueError(f"old_string must not be empty (file: {path})")
        if edit.old_string not in content:
            raise ValueError(
                f"old_string not found in '{path}'. The file content may have changed."
            )
        if not edit.replace_all and content.count(edit.old_string) > 1:
            raise ValueError(
                f"old_string appears {content.count(edit.old_string)} times in '{path}'. "
                "Set replace_all=True or provide a more specific old_string."
            )
        if edit.replace_all:
            content = content.replace(edit.old_string, edit.new_string)
        else:
            content = content.replace(edit.old_string, edit.new_string, 1)
    return content


def _binary_mime_type(path: str) -> str:
    """MIME type for an uploaded file; unknown extensions are opaque binary."""
    return MIME_TYPES.get(PurePosixPath(path).suffix.lower(), "application/octet-stream")


# --- upload_content allowlist ---
#
# upload_content is for documents and images, not arbitrary binaries:
# executables, archives and compiled code are refused. A file is accepted
# only if its extension is allowlisted AND its bytes match that extension,
# so renaming a binary to .png or .md does not get it through.

# Text documents: the same text formats find_content searches.
_UPLOAD_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    ext for ext, mime in MIME_TYPES.items() if mime in _SEARCHABLE_MIMES
)


def _is_webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


# Raster images, each with a check on its leading magic bytes.
_UPLOAD_IMAGE_SIGNATURES: dict[str, object] = {
    ".png": lambda d: d.startswith(b"\x89PNG\r\n\x1a\n"),
    ".jpg": lambda d: d.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda d: d.startswith(b"\xff\xd8\xff"),
    ".gif": lambda d: d.startswith((b"GIF87a", b"GIF89a")),
    ".webp": _is_webp,
    ".bmp": lambda d: d.startswith(b"BM"),
    ".ico": lambda d: d.startswith(b"\x00\x00\x01\x00"),
}


def _check_upload_allowed(path: str, data: bytes) -> None:
    """Reject uploads that are not an allowlisted document or image type.

    Raises:
        ValueError: If the extension is not allowed or the bytes do not
            match it (non-UTF-8 "text", or an image without its signature).
    """
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _UPLOAD_TEXT_EXTENSIONS:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                f"'{path}' must be UTF-8 text, but the uploaded bytes are not."
            ) from None
        if b"\x00" in data:
            raise ValueError(f"'{path}' must be text, but the uploaded bytes contain NUL.")
        return
    check = _UPLOAD_IMAGE_SIGNATURES.get(suffix)
    if check is not None:
        if not check(data):
            raise ValueError(
                f"'{path}' does not contain a valid {suffix[1:].upper()} image."
            )
        return
    shown = suffix or "(no extension)"
    raise ValueError(
        f"upload_content does not accept '{shown}' files. Allowed: text documents "
        f"({', '.join(sorted(_UPLOAD_TEXT_EXTENSIONS))}) and images "
        f"({', '.join(sorted(_UPLOAD_IMAGE_SIGNATURES))}). Executables, archives "
        "and compiled code cannot be stored."
    )


_DATA_URL_RE = re.compile(r"^data:[^,]*;base64,", re.IGNORECASE)


def _decode_upload(data_base64: str, max_bytes: int) -> bytes:
    """Decode an upload payload, enforcing strict base64 and a size cap.

    Accepts standard or URL-safe base64, tolerates embedded whitespace and a
    leading ``data:<mime>;base64,`` prefix, and rejects anything else rather
    than silently dropping invalid characters.
    """
    payload = _DATA_URL_RE.sub("", data_base64.strip(), count=1)
    payload = "".join(payload.split())
    # Cheap pre-check so an oversized payload is rejected before decoding.
    if len(payload) // 4 * 3 > max_bytes + 2:
        raise ValueError(
            f"Upload exceeds the {max_bytes}-byte limit (STASH_MAX_UPLOAD_BYTES)."
        )
    if "-" in payload or "_" in payload:
        payload = payload.replace("-", "+").replace("_", "/")
    payload += "=" * (-len(payload) % 4)
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"data_base64 is not valid base64: {e}") from None
    if len(data) > max_bytes:
        raise ValueError(
            f"Upload is {len(data)} bytes, over the {max_bytes}-byte limit "
            "(STASH_MAX_UPLOAD_BYTES)."
        )
    return data


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_FENCE_RE = re.compile(r"^```")


def _build_heading_tree(flat: list[dict]) -> list[dict]:
    """Convert a flat list of headings into a nested tree."""
    root: list[dict] = []
    stack: list[dict] = []

    for heading in flat:
        while stack and stack[-1]["level"] >= heading["level"]:
            stack.pop()

        if stack:
            stack[-1]["children"].append(heading)
        else:
            root.append(heading)

        stack.append(heading)

    return root


def parse_markdown_structure(content: str) -> list[dict]:
    """Parse markdown content and return a nested heading structure."""
    in_code_block = False
    flat_headings: list[dict] = []

    for line_num, line in enumerate(content.splitlines(), start=1):
        if _FENCE_RE.match(line.strip()):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        match = _HEADING_RE.match(line.strip())
        if match:
            level = len(match.group(1))
            text = match.group(2).strip()
            flat_headings.append({
                "heading": text,
                "level": level,
                "line_number": line_num,
                "children": [],
            })

    return _build_heading_tree(flat_headings)


# Cap on link entries returned by one tool call, so a heavily linked file or
# a large directory move cannot flood the agent's context.
_MAX_BROKEN_LINKS = 50
_MAX_INSPECTED_LINKS = 200


def _content_key(path: str) -> str:
    """Normalize a tool-supplied path to the form the link index uses."""
    return posixpath.normpath(path.lstrip("/"))


def _format_broken_links(broken: list[BrokenLink]) -> str:
    """Render move-broken links as lines appended to a text tool result."""
    lines = [
        f"\n\n{len(broken)} link{'s' if len(broken) != 1 else ''} broken by this move "
        "\u2014 edit each file so its link reaches the new target:"
    ]
    for link in broken[:_MAX_BROKEN_LINKS]:
        if link.old_target == link.new_target:
            lines.append(
                f"- {link.file}: its link to '{link.new_target}' no longer resolves "
                "(a relative link, and this file moved)"
            )
        else:
            lines.append(
                f"- {link.file}: links to '{link.old_target}', now at '{link.new_target}'"
            )
    if len(broken) > _MAX_BROKEN_LINKS:
        lines.append(f"- \u2026 and {len(broken) - _MAX_BROKEN_LINKS} more")
    return "\n".join(lines)


# Appended to a text result when the link check could not run. Silence would
# read as "nothing broke", so the gap is stated and a manual check named.
_LINKS_NOT_CHECKED = (
    "\n\nLinks were not checked: the link scan failed, so this result says nothing "
    "about broken links. inspect_content_links relies on the same scan and may fail "
    "too. Search for each affected file's name with find_content \u2014 the name, not "
    "the full path, because relative links do not contain the path."
)


def _format_unscanned(unscanned: list[str]) -> str:
    """Render documents the link scan had to skip, for a text tool result."""
    if not unscanned:
        return ""
    one = len(unscanned) == 1
    names = ", ".join(unscanned[:_MAX_BROKEN_LINKS])
    if len(unscanned) > _MAX_BROKEN_LINKS:
        names += f", \u2026 and {len(unscanned) - _MAX_BROKEN_LINKS} more"
    return (
        f"\n\nLink check incomplete: {len(unscanned)} document{'' if one else 's'} could "
        f"not be scanned, so links inside {'it' if one else 'them'} were not checked: "
        f"{names}. Links elsewhere were checked. Search {'that document' if one else 'those'} "
        "for each affected file's name with find_content, or read "
        f"{'it' if one else 'them'} with read_content."
    )


def _link_check_fields(checked: tuple[list[BrokenLink], list[str]] | None) -> dict:
    """Render a move's link check as fields merged into a dict tool result.

    `link_check` says how far the result can be trusted: "complete", "partial"
    (the documents in `unscanned_files` could not be scanned, so links inside
    them are unknown) or "unavailable" (the check did not run at all). An
    empty `broken_links` only means "nothing broke" when it is "complete".
    """
    if checked is None:
        return {"link_check": "unavailable"}
    broken, unscanned = checked
    fields: dict = {
        "link_check": "partial" if unscanned else "complete",
        "broken_links": [
            {"file": b.file, "old_target": b.old_target, "new_target": b.new_target}
            for b in broken[:_MAX_BROKEN_LINKS]
        ],
    }
    if len(broken) > _MAX_BROKEN_LINKS:
        fields["broken_links_total"] = len(broken)
    if unscanned:
        fields["unscanned_files"] = unscanned[:_MAX_BROKEN_LINKS]
        if len(unscanned) > _MAX_BROKEN_LINKS:
            fields["unscanned_files_total"] = len(unscanned)
    return fields


def create_mcp_server(
    filesystem: FileSystem,
    search_engine=None,
    git_backend=None,
    link_index=None,
    *,
    emit_event=emit,
) -> FastMCP:
    """Create and configure the FastMCP server.

    Args:
        filesystem: Filesystem instance for content management
        search_engine: Optional SearchEngine instance for semantic search
        git_backend: Optional GitBackend instance for git tools
        link_index: Optional LinkIndex shared with the UI; one is created
            when omitted

    Returns:
        Configured FastMCP server
    """

    @asynccontextmanager
    async def lifespan(server: FastMCP) -> AsyncIterator[dict]:
        """Lifespan handler to inject filesystem into context."""
        yield {"fs": filesystem}

    tm = filesystem if isinstance(filesystem, TransactionManager) else None
    transactions_active = not Config.READ_ONLY and git_backend is not None and tm is not None
    published_fs = tm.fs if tm is not None else filesystem
    public_reads = git_backend.live_read_guard() if git_backend is not None else None

    @contextmanager
    def read_guard(*, committed_only: bool = False, scan_files: bool = False):
        view = tm.current_filesystem() if tm is not None and not committed_only else published_fs
        check = (
            public_reads.read()
            if view is published_fs and public_reads is not None
            else nullcontext()
        )
        layout = view.git_metadata_snapshot() if scan_files else nullcontext()
        with check, layout:
            try:
                yield
            finally:
                if tm is not None and not committed_only and view is not tm.current_filesystem():
                    raise TransactionError(
                        "The transaction changed during this request. Retry the read."
                    )

    if link_index is None:
        link_index = LinkIndex(published_fs)

    def visible_links() -> LinkIndex:
        if tm is not None and tm.in_private_transaction():
            return LinkIndex(tm.current_filesystem())
        return link_index

    # Link reporting is advisory: a move or delete that succeeded must still
    # report success if the link scan fails, so failures are logged, not raised.
    async def _link_snapshot() -> LinkSnapshot | None:
        try:
            return await asyncio.to_thread(visible_links().snapshot)
        except Exception:
            logger.warning("Link scan before move failed", exc_info=True)
            return None

    def _links_broken_by(
        before: LinkSnapshot | None,
        moves: dict[str, str],
        directory_moves: dict[str, str] | None = None,
    ) -> tuple[list[BrokenLink], list[str]] | None:
        """Return the links a move broke and the documents it could not vouch for."""
        if before is None:
            return None
        try:
            moved = {_content_key(old): _content_key(new) for old, new in moves.items()}
            broken = broken_by_moves(
                before,
                moved,
                {
                    _content_key(old): _content_key(new)
                    for old, new in (directory_moves or {}).items()
                },
            )
            return broken, sorted(moved.get(path, path) for path in before.unscanned)
        except Exception:
            logger.warning("Link check after move failed", exc_info=True)
            return None

    mcp = FastMCP(
        name=Config.SERVER_NAME,
        version=Config.SERVER_VERSION,
        lifespan=lifespan,
        instructions=_build_instructions(
            read_only=Config.READ_ONLY,
            search_enabled=search_engine is not None,
            git_enabled=git_backend is not None,
            transactions_active=transactions_active,
        ),
    )

    # Wrap mcp.tool() so every registered tool is automatically timed and
    # its outcome recorded in the metrics collector.  Using functools.wraps
    # preserves the original signature so FastMCP generates the correct schema.
    _original_mcp_tool = mcp.tool

    def _instrumented_tool(*deco_args, **deco_kwargs):
        orig_decorator = _original_mcp_tool(*deco_args, **deco_kwargs)

        def patching_decorator(fn):
            tool_name = fn.__name__
            reads_content = (
                getattr(deco_kwargs.get("annotations"), "readOnlyHint", False)
                and tool_name != "list_content_transactions"
            )
            committed_only = tool_name in {"log_content", "search_content"}

            @functools.wraps(fn)
            async def _tracked(*args, **kwargs):
                t0 = time.perf_counter()
                try:
                    scope = (
                        read_guard(
                            committed_only=committed_only, scan_files=tool_name == "find_content",
                        )
                        if reads_content else nullcontext()
                    )
                    with scope:
                        result = await fn(*args, **kwargs)
                    get_metrics().record_tool_call(
                        tool_name, (time.perf_counter() - t0) * 1000, True
                    )
                    return result
                except Exception as exc:
                    get_metrics().record_tool_call(
                        tool_name,
                        (time.perf_counter() - t0) * 1000,
                        False,
                        type(exc).__name__,
                    )
                    raise

            return orig_decorator(_tracked)

        return patching_decorator

    mcp.tool = _instrumented_tool

    def _write_tool(**tool_kwargs):
        """mcp.tool wrapper for mutating tools.

        When writes are transaction-gated, appends a note to the tool
        description so agents learn the requirement up front instead of
        from a failed first call.
        """

        def decorate(fn):
            if transactions_active:
                fn.__doc__ = inspect.cleandoc(fn.__doc__ or "") + _TXN_NOTE
            return mcp.tool(**tool_kwargs)(fn)

        return decorate

    # --- Resources ---

    def resource_uri(path: str) -> AnyUrl:
        return AnyUrl(f"stash://{quote(path, safe='/')}")

    def make_resource(path: str, visible_fs: FileSystem) -> FunctionResource:
        return FunctionResource(
            uri=resource_uri(path),
            name=path,
            description=_get_description(visible_fs, path),
            mime_type=_get_mime_type(path),
            fn=lambda: filesystem.read_file(path),
        )

    def list_readmes(visible_fs: FileSystem) -> list[FunctionResource]:
        with visible_fs.git_metadata_snapshot():
            return [
                make_resource(path, visible_fs)
                for path in visible_fs.list_all_files()
                if _is_resource_file(path)
            ]

    for resource in list_readmes(published_fs):
        mcp.add_resource(resource)

    def visible_registered(resources):
        # Even without Git tracking, the operator can change the checkout layout
        # or retarget an alias. Revalidate registered names and their cached titles.
        with published_fs.git_metadata_snapshot():
            visible = []
            for resource in resources:
                if resource.uri.scheme != "stash" or not _is_resource_file(resource.name):
                    visible.append(resource)
                elif published_fs.is_discoverable(resource.name):
                    visible.append(make_resource(resource.name, published_fs))
            return visible

    class ContentResources(Middleware):
        async def on_list_resources(self, context, call_next):
            if public_reads is None:
                resources = await call_next(context)
                return await asyncio.to_thread(visible_registered, resources)
            # Another process can publish to the shared checkout between requests.
            with read_guard():
                view = tm.current_filesystem() if tm is not None else published_fs
                return await asyncio.to_thread(list_readmes, view)

        async def on_read_resource(self, context, call_next):
            with read_guard():
                return await call_next(context)

    mcp.add_middleware(ContentResources())

    def visible_readme(path: str) -> bool:
        return _is_resource_file(path) and published_fs.is_discoverable(path)

    def _register_resource(path: str) -> bool:
        if not visible_readme(path):
            return False
        mcp.add_resource(make_resource(path, published_fs))
        return True

    def _unregister_resource(path: str) -> bool:
        """Remove a file from the MCP resource registry.

        Returns:
            True if a resource was removed, False otherwise.
        """
        if not _is_resource_file(path):
            return False
        uri_key = str(resource_uri(path))
        try:
            # fastmcp 3.x: use public local_provider API
            mcp.local_provider.remove_resource(uri_key)
            return True
        except AttributeError:
            # fastmcp 2.x: ResourceManager exposes _resources dict directly
            return mcp._resource_manager._resources.pop(uri_key, None) is not None
        except KeyError:
            return False

    def publish_change(event_type: str, path: str, source: str | None = None) -> bool:
        """Update shared resources and dispatch a published content event."""
        list_changed = False
        if event_type == CONTENT_CREATED:
            list_changed = _register_resource(path)
        elif event_type == CONTENT_DELETED:
            list_changed = _unregister_resource(path)
        elif event_type == CONTENT_MOVED:
            removed = _unregister_resource(source)
            list_changed = _register_resource(path) or removed
        elif _is_resource_file(path):
            _unregister_resource(path)
            _register_resource(path)

        if source is None:
            emit_event(event_type, path)
        else:
            emit_event(event_type, path, source_path=source)
        return list_changed

    async def notify_write(
        ctx: Context, event_type: str, path: str, source: str | None = None,
        *, batch: bool = False,
    ) -> bool:
        if tm is not None:
            return False  # Draft changes are announced together after publication.
        list_changed = publish_change(event_type, path, source)
        if event_type == CONTENT_UPDATED and visible_readme(path):
            await ctx.session.send_resource_updated(uri=resource_uri(path))
        if list_changed and not batch:
            await ctx.send_resource_list_changed()
        return list_changed

    if tm is not None:
        async def on_published(changes):
            statuses = {"A": CONTENT_CREATED, "D": CONTENT_DELETED, "M": CONTENT_UPDATED}
            list_changed = False
            updated = []
            for change in changes:
                event_type = statuses[change.status]
                list_changed = publish_change(event_type, change.path) or list_changed
                if event_type == CONTENT_UPDATED and visible_readme(change.path):
                    updated.append(change.path)
            if list_changed or updated:
                ctx = get_context()
                if list_changed:
                    await ctx.send_resource_list_changed()
                for path in updated:
                    await ctx.session.send_resource_updated(uri=resource_uri(path))

        tm.set_publish_callback(on_published)

    # Resource template for dynamic access (resources/templates/list)
    @mcp.resource("stash://{path*}", mime_type="text/plain", description="Read any file by path")
    def read_resource(path: str) -> str:
        """Read a file by its path."""
        try:
            return filesystem.read_file(path)
        except FileNotFoundError:
            raise ValueError(f"Resource not found: stash://{path}")
        except InvalidPathError as e:
            raise ValueError(f"Invalid resource path: {e}")

    # --- Tools ---

    # --- Write tools (only registered when not in read-only mode) ---

    if not Config.READ_ONLY:

        @_write_tool(
            annotations=ToolAnnotations(
                title="Create file",
                readOnlyHint=False,
                destructiveHint=False,
                openWorldHint=False,
            )
        )
        async def create_content(
            path: ContentPath,
            content: Annotated[str, Field(description="File content (UTF-8 text)")],
            ctx: Context,
        ) -> str:
            """
            Create a new file. Errors if the file already exists.

            Missing parent directories are created automatically — writing a
            file is also the only way to create a directory.

            Args:
                path: File path relative to content root
                content: File content
            """
            if filesystem.file_exists(path):
                raise ValueError(
                    f"File already exists: {path}. Use overwrite_content to replace "
                    "it or edit_content for targeted edits."
                )
            filesystem.write_file(path, content)
            await notify_write(ctx, CONTENT_CREATED, path)
            logger.info(f"Created: {path}")
            return f"Created: {path}"

        @_write_tool(
            annotations=ToolAnnotations(
                title="Upload file",
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=False,
            )
        )
        async def upload_content(
            path: ContentPath,
            data_base64: Annotated[
                str,
                Field(
                    description="File bytes, base64-encoded (standard or URL-safe; a "
                    "'data:<mime>;base64,' prefix is accepted and stripped)"
                ),
            ],
            ctx: Context,
            sha: Annotated[
                str | None,
                Field(
                    description="Required only to replace an existing file: SHA-256 "
                    "hex digest of its current raw bytes, as returned by a previous "
                    "upload_content. Omit when creating a new file."
                ),
            ] = None,
        ) -> dict:
            """
            Upload a document or image from base64-encoded bytes. The bytes
            are stored exactly as given.

            Accepted: text documents (Markdown, HTML, JSON, YAML, CSV, SVG and
            the other text formats the store indexes; must be UTF-8) and
            images (PNG, JPEG, GIF, WebP, BMP, ICO; content must match the
            extension). Executables, archives, PDFs and compiled code are
            refused.

            Use create_content instead for plain text you are writing yourself;
            use this tool for images or to store an existing document
            byte-for-byte. Missing parent directories are created
            automatically.

            Without sha the file must not already exist. To replace an
            existing file, pass the sha returned when it was last uploaded
            (the SHA-256 of its raw bytes).

            Args:
                path: File path relative to content root
                data_base64: Base64-encoded file content
                sha: SHA-256 of the existing file's raw bytes, to replace it
            Returns:
                A dict with path, created (bool), size_bytes, mime_type, and sha
                (SHA-256 of the stored bytes)
            """
            data = _decode_upload(data_base64, Config.MAX_UPLOAD_BYTES)
            _check_upload_allowed(path, data)
            exists = filesystem.file_exists(path)
            if exists:
                if sha is None:
                    raise ValueError(
                        f"File already exists: {path}. Pass the sha of its current "
                        "bytes to replace it."
                    )
                # Read synchronously: an await between this sha check and the
                # write below would let another write slip in between.
                current = filesystem.read_bytes(path)
                current_sha = hashlib.sha256(current).hexdigest()
                if sha != current_sha:
                    raise ValueError(
                        f"SHA mismatch for '{path}': expected {current_sha}, got {sha}. "
                        "The file may have changed since it was last uploaded."
                    )
            elif sha is not None:
                raise FileNotFoundError(
                    f"File '{path}' does not exist; omit sha to create it."
                )

            # Called on the event loop (not to_thread): under transactions the
            # write gate re-arms the idle timeout with asyncio.create_task.
            filesystem.write_bytes(path, data)
            if exists:
                await notify_write(ctx, CONTENT_UPDATED, path)
                logger.info(f"Uploaded (replaced): {path} ({len(data)} bytes)")
            else:
                await notify_write(ctx, CONTENT_CREATED, path)
                logger.info(f"Uploaded: {path} ({len(data)} bytes)")
            return {
                "path": path,
                "created": not exists,
                "size_bytes": len(data),
                "mime_type": _binary_mime_type(path),
                "sha": hashlib.sha256(data).hexdigest(),
            }

        @_write_tool(
            annotations=ToolAnnotations(
                title="Overwrite file content",
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            )
        )
        async def overwrite_content(
            path: ContentPath,
            content: Annotated[
                str, Field(description="New full file content (replaces everything)")
            ],
            sha: FileSha,
            ctx: Context,
        ) -> str:
            """
            Replace the full content of an existing file.

            The file must already exist (use create_content for new files).
            For small changes prefer edit_content, which replaces exact
            strings instead of the whole file.

            Args:
                path: File path relative to content root
                content: New file content
                sha: SHA-256 hex digest of the current file content (from read_content)
            """
            if filesystem.file_exists(path):
                current = filesystem.read_file(path)
                current_sha = hashlib.sha256(current.encode("utf-8")).hexdigest()
                if sha != current_sha:
                    raise ValueError(
                        f"SHA mismatch for '{path}': expected {current_sha}, got {sha}. "
                        "The file may have changed since it was last read."
                    )
            else:
                raise FileNotFoundError(
                    f"File '{path}' does not exist. Use create_content for new files."
                )
            filesystem.write_file(path, content)
            await notify_write(ctx, CONTENT_UPDATED, path)
            logger.info(f"Updated: {path}")
            return f"Updated: {path}"

        @_write_tool(
            annotations=ToolAnnotations(
                title="Edit file",
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            )
        )
        async def edit_content(
            file_path: ContentPath,
            sha: FileSha,
            edits: Annotated[
                list[EditOperation],
                Field(min_length=1, description="Ordered list of edits to apply"),
            ],
            ctx: Context,
        ) -> dict:
            """
            Apply targeted string-replacement edits to an existing file.

            Each edit replaces an exact occurrence of old_string with new_string.
            Edits are applied sequentially — later edits see the result of earlier
            ones. All edits are validated in memory and the file is written once;
            if any edit fails, nothing is written.

            Args:
                file_path: File path relative to content root
                sha: SHA-256 hex digest of the current file content (from read_content)
                edits: Ordered list of edit operations to apply
            Returns:
                A dict with path, result status, and new_sha
            """
            current = filesystem.read_file(file_path)
            current_sha = hashlib.sha256(current.encode("utf-8")).hexdigest()
            if sha != current_sha:
                raise ValueError(
                    f"SHA mismatch for '{file_path}': expected {current_sha}, got {sha}. "
                    "The file may have changed since it was last read."
                )
            new_content = _apply_edits(current, edits, file_path)
            filesystem.write_file(file_path, new_content)
            await notify_write(ctx, CONTENT_UPDATED, file_path)
            logger.info(f"Edited: {file_path}")
            new_sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
            return {"path": file_path, "result": "ok", "new_sha": new_sha}

        @_write_tool(
            annotations=ToolAnnotations(
                title="Edit multiple files",
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            )
        )
        async def edit_content_batch(
            edit_operations: Annotated[
                list[FileEditOperation],
                Field(
                    min_length=1,
                    max_length=10,
                    description="Per-file edit operations (max 10 files, no duplicates)",
                ),
            ],
            ctx: Context,
        ) -> dict:
            """
            Atomically apply edits to multiple files (max 10 per call).

            All validations run before any writes — if any file fails validation
            the entire operation is aborted and no files are modified.

            Args:
                edit_operations: List of per-file edit operations (max 10)
            Returns:
                A dict with a results list containing path, result status, and new_sha per file
            """
            if len(edit_operations) == 0:
                raise ValueError("At least one edit operation is required.")
            if len(edit_operations) > 10:
                raise ValueError(
                    f"Maximum 10 files per batch edit. Got {len(edit_operations)}."
                )
            # Reject duplicate file paths
            paths = [op.file_path for op in edit_operations]
            if len(paths) != len(set(paths)):
                raise ValueError("Duplicate file_path entries are not allowed in a single edit_content_batch call.")

            # Phase 1: read all files and validate SHAs
            originals: dict[str, str] = {}
            for op in edit_operations:
                current = filesystem.read_file(op.file_path)
                current_sha = hashlib.sha256(current.encode("utf-8")).hexdigest()
                if op.sha != current_sha:
                    raise ValueError(
                        f"SHA mismatch for '{op.file_path}': expected {current_sha}, got {op.sha}. "
                        "The file may have changed since it was last read."
                    )
                originals[op.file_path] = current

            # Phase 2: apply all edits in memory
            new_contents: dict[str, str] = {}
            for op in edit_operations:
                new_contents[op.file_path] = _apply_edits(originals[op.file_path], op.edits, op.file_path)

            # Phase 3: write all files and send notifications
            results = []
            for op in edit_operations:
                filesystem.write_file(op.file_path, new_contents[op.file_path])
                await notify_write(ctx, CONTENT_UPDATED, op.file_path)
                logger.info(f"Edited: {op.file_path}")
                new_sha = hashlib.sha256(new_contents[op.file_path].encode("utf-8")).hexdigest()
                results.append({"path": op.file_path, "result": "ok", "new_sha": new_sha})

            return {"results": results}

        @_write_tool(
            annotations=ToolAnnotations(
                title="Delete file",
                readOnlyHint=False,
                destructiveHint=True,
                openWorldHint=False,
            )
        )
        async def delete_content(
            path: ContentPath,
            sha: FileSha,
            ctx: Context,
        ) -> str:
            """
            Delete a content file.

            If other files still link to or embed the deleted file, the
            confirmation lists them so the dangling references can be fixed.
            Only links, images and stash-embed sources are tracked, not
            plain-text mentions of the path; if the check could not run, or
            had to skip some documents, the confirmation says so.

            Args:
                path: File path relative to content root
                sha: SHA-256 hex digest of the current file — the text sha
                    from read_content, or the raw-bytes sha from
                    upload_content (either is accepted; binary files such as
                    images only have the raw-bytes sha)
            Returns:
                Confirmation message, followed by any files left with dangling
                references to the deleted file
            """
            # No await between the sha check and delete_file: yielding here
            # would let a concurrent write land, and then be deleted.
            raw = filesystem.read_bytes(path)
            raw_sha = hashlib.sha256(raw).hexdigest()
            if sha != raw_sha:
                # read_content hashes decoded text (universal newlines), which
                # differs from the raw bytes for CRLF files. Accept that sha
                # too; binary files have no text form, so only raw_sha applies.
                try:
                    text = filesystem.read_file(path)
                except FileSystemError:
                    text = None
                expected = (
                    raw_sha if text is None
                    else hashlib.sha256(text.encode("utf-8")).hexdigest()
                )
                if sha != expected:
                    raise ValueError(
                        f"SHA mismatch for '{path}': expected {expected}, got {sha}. "
                        "The file may have changed since it was last read."
                    )
            filesystem.delete_file(path)
            await notify_write(ctx, CONTENT_DELETED, path)
            logger.info(f"Deleted: {path}")
            message = f"Deleted: {path}"
            def _references() -> tuple[list, list[str]]:
                links = visible_links()
                return links.backlinks(_content_key(path)), links.unscanned()

            try:
                dangling, unscanned = await asyncio.to_thread(_references)
            except Exception:
                logger.warning("Link scan after delete failed", exc_info=True)
                return message + _LINKS_NOT_CHECKED
            if dangling:
                names = ", ".join(link.path for link in dangling[:_MAX_BROKEN_LINKS])
                if len(dangling) > _MAX_BROKEN_LINKS:
                    names += f", \u2026 and {len(dangling) - _MAX_BROKEN_LINKS} more"
                message += (
                    f"\n\n{len(dangling)} file{'s' if len(dangling) != 1 else ''} still "
                    f"reference{'s' if len(dangling) == 1 else ''} the deleted file and now "
                    f"{'has a' if len(dangling) == 1 else 'have'} dangling "
                    f"link{'s' if len(dangling) != 1 else ''}: {names}"
                )
            return message + _format_unscanned(unscanned)

    # --- Read-only tools (always registered) ---

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Read file content",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def read_content(
        path: ContentPath,
        max_lines: MaxLines = None,
    ) -> dict:
        """
        Read and return the contents of a file along with its SHA-256 hash.
        The sha is required by overwrite_content, edit_content, and
        delete_content to ensure the file has not changed since it was read.

        Args:
            path: File path relative to content root
            max_lines: Optional maximum number of lines to return from the
                beginning of the file. If omitted, returns the full file.
                There is no offset parameter — to read past the truncation
                point, call again without max_lines.
        Returns:
            A dict with 'content' (file text), 'sha' (SHA-256 hex digest of
            the FULL file, even when truncated), 'truncated' (bool), and
            'total_lines' (line count of the full file)
        """
        try:
            content = await asyncio.to_thread(filesystem.read_file, path)
        except FileSystemError as e:
            if isinstance(e.__context__, UnicodeDecodeError):
                raise ValueError(
                    f"'{path}' is not UTF-8 text (likely an image or other binary "
                    "file) and cannot be read as text. To replace or delete it, "
                    "use the raw-bytes sha returned by upload_content."
                ) from None
            raise
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        total_lines = _count_lines(content)
        truncated = False
        if max_lines is not None:
            if max_lines < 1:
                raise ValueError("max_lines must be a positive integer.")
            content, truncated = _truncate_lines(content, max_lines)
        return {
            "content": content,
            "sha": sha,
            "truncated": truncated,
            "total_lines": total_lines,
        }

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Read multiple files",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def read_content_batch(
        paths: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=10,
                description="File paths relative to content root (max 10, no duplicates)",
            ),
        ],
        max_lines: MaxLines = None,
    ) -> dict:
        """Read multiple files and return their contents with SHA-256 hashes.

        Reads up to 10 files in a single call. Each file's sha is required
        by overwrite_content, edit_content, and delete_content.

        Args:
            paths: List of file paths relative to content root (max 10)
            max_lines: Optional maximum number of lines to return from the
                beginning of each file. If omitted, returns full content.
        Returns:
            A dict with 'results' list, each containing 'path', 'content',
            'sha', 'truncated', 'total_lines', and 'error' (null on success;
            per-file failures set 'error' without failing the whole call)
        """
        if not paths:
            raise ValueError("At least one path is required.")
        if len(paths) > 10:
            raise ValueError(f"Maximum 10 files per batch read. Got {len(paths)}.")
        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate paths are not allowed in a single batch read.")
        if max_lines is not None and max_lines < 1:
            raise ValueError("max_lines must be a positive integer.")

        results = []
        for path in paths:
            try:
                content = await asyncio.to_thread(filesystem.read_file, path)
                sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                total_lines = _count_lines(content)
                truncated = False
                if max_lines is not None:
                    content, truncated = _truncate_lines(content, max_lines)
                results.append({
                    "path": path, "content": content, "sha": sha,
                    "truncated": truncated, "total_lines": total_lines,
                    "error": None,
                })
            except (FileNotFoundError, InvalidPathError) as exc:
                results.append({
                    "path": path, "content": None, "sha": None,
                    "truncated": False, "total_lines": None,
                    "error": str(exc),
                })
        return {"results": results}

    @mcp.tool(
        annotations=ToolAnnotations(
            title="List files and directories",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def list_content(
        path: Annotated[
            str,
            Field(description="Directory path relative to content root; empty string is the root"),
        ] = "",
        recursive: Annotated[
            bool,
            Field(description="If true, list every file under path as full relative paths"),
        ] = False,
    ) -> str:
        """List files and directories in the content store.

        Non-recursive listings show one entry per line with a 📁 prefix for
        directories and 📄 for files; entries are names only, so join them
        with *path* to build full paths. Recursive listings return full
        relative file paths, one per line, with no prefixes. Hidden files
        (dotfiles) are excluded.

        Args:
            path: Path relative to content root (defaults to root)
            recursive: If true, list all files recursively
        Returns:
            A formatted string listing the files and directories
        """
        if recursive:
            files = filesystem.list_all_files(path)
            if not files:
                return f"No files found under '{path or '/'}'"
            return "\n".join(files)
        else:
            items = filesystem.list_files(path)
            lines = []
            for name, is_dir in items:
                prefix = "📁 " if is_dir else "📄 "
                lines.append(f"{prefix}{name}")
            if not lines:
                return f"Empty directory: '{path or '/'}'"
            return "\n".join(lines)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Inspect content structure",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def inspect_content_structure(
        path: Annotated[
            str,
            Field(description="Markdown file path (.md or .markdown) relative to content root"),
        ],
    ) -> dict:
        """Read a markdown file and return its document structure based on headings.

        Parses the heading hierarchy (h1-h6) and returns a nested outline of
        the document. Useful for understanding document organization before
        reading full content.

        Args:
            path: File path relative to content root (must be a .md or .markdown file)
        Returns:
            A dict with 'path', 'title' (first h1 if present), and 'sections'
            (nested list of {heading, level, line_number, children} entries)
        """
        suffix = PurePosixPath(path).suffix.lower()
        if suffix not in {".md", ".markdown"}:
            raise ValueError(
                f"inspect_content_structure only supports markdown files (.md, .markdown). Got: {path}"
            )
        content = filesystem.read_file(path)
        sections = parse_markdown_structure(content)
        title = None
        for heading in sections:
            if heading["level"] == 1:
                title = heading["heading"]
                break
        return {"path": path, "title": title, "sections": sections}

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Inspect content structure (batch)",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def inspect_content_structure_batch(
        paths: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=10,
                description="Markdown file paths (.md or .markdown) relative to "
                "content root (max 10, no duplicates)",
            ),
        ],
    ) -> dict:
        """Return the heading structure of multiple markdown files.

        Parses up to 10 markdown files and returns their heading hierarchies.
        Useful for scanning a documentation tree to understand content organization
        across multiple files.

        Args:
            paths: List of markdown file paths relative to content root (max 10)
        Returns:
            A dict with 'results' list, each containing the path, title, sections
            (nested {heading, level, line_number, children} entries), and error
            (null on success; per-file failures set 'error' without failing
            the whole call)
        """
        if len(paths) == 0:
            raise ValueError("At least one path is required.")
        if len(paths) > 10:
            raise ValueError(f"Maximum 10 files per batch. Got {len(paths)}.")
        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate paths are not allowed in a single batch call.")

        results = []
        for path in paths:
            try:
                suffix = PurePosixPath(path).suffix.lower()
                if suffix not in (".md", ".markdown"):
                    raise ValueError(
                        f"inspect_content_structure only supports markdown files "
                        f"(.md, .markdown). Got: {path}"
                    )
                content = filesystem.read_file(path)
                sections = parse_markdown_structure(content)
                title = None
                for s in sections:
                    if s["level"] == 1:
                        title = s["heading"]
                        break
                results.append({
                    "path": path,
                    "title": title,
                    "sections": sections,
                    "error": None,
                })
            except (FileNotFoundError, InvalidPathError, ValueError) as exc:
                results.append({
                    "path": path,
                    "title": None,
                    "sections": None,
                    "error": str(exc),
                })
        return {"results": results}

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Inspect content links",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def inspect_content_links(path: ContentPath) -> dict:
        """List the files that reference a file, and the files it references.

        Covers markdown links, images, reference-style links, raw HTML
        href/src attributes, and stash-embed blocks, each resolved to a
        content-root path. Unlike a text search for the file name, this finds
        a reference however it is written (relative, '../', or
        root-absolute) and ignores links inside code blocks.

        Use it before moving, renaming, or deleting a file to see what
        depends on it, to find broken links in a document ('exists': false
        under 'outgoing'), and to navigate between related documents.

        Any file can be the target — for example, which documents embed an
        image. Only markdown and HTML files have outgoing references.

        Args:
            path: File path relative to content root
        Returns:
            A dict with 'path', 'exists' (false if no such file — 'incoming'
            then lists dangling references to it), 'incoming' (list of
            {path, title, kind}), 'outgoing' (list of {path, kind, exists}),
            'incoming_count', and 'outgoing_count'. 'kind' is 'link' or
            'embed' (images, media, stash-embed blocks). Each list is capped
            at 200 entries; 'truncated' is true when a count exceeds that.
            'unscanned_files' lists documents whose links could not be read
            (too large, unreadable, or not renderable): while it is not
            empty, 'incoming' may be missing references from those documents.
        """
        resolved = filesystem._resolve_path(path)
        if resolved.is_dir():
            raise ValueError(
                f"inspect_content_links works on files; '{path}' is a directory."
            )
        key = _content_key(path)
        links = visible_links()
        incoming = await asyncio.to_thread(links.backlinks, key)
        outgoing = await asyncio.to_thread(links.outgoing, key)
        unscanned = await asyncio.to_thread(links.unscanned)
        return {
            "path": key,
            "exists": resolved.is_file(),
            "incoming": [
                {"path": link.path, "title": link.title, "kind": link.kind}
                for link in incoming[:_MAX_INSPECTED_LINKS]
            ],
            "outgoing": [
                {"path": link.path, "kind": link.kind, "exists": link.exists}
                for link in outgoing[:_MAX_INSPECTED_LINKS]
            ],
            "incoming_count": len(incoming),
            "outgoing_count": len(outgoing),
            "truncated": max(len(incoming), len(outgoing)) > _MAX_INSPECTED_LINKS,
            "unscanned_files": unscanned[:_MAX_BROKEN_LINKS],
            "unscanned_count": len(unscanned),
        }

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Find literal matches in content",
            readOnlyHint=True,
            openWorldHint=False,
        )
    )
    async def find_content(
        pattern: str,
        is_regex: bool = False,
        case_sensitive: bool = False,
        max_results: int = 50,
        file_types: str | None = None,
        path_prefix: str | None = None,
        context_lines: int = 0,
    ) -> dict:
        """Find every line matching a literal string or regex.

        Exhaustive enumeration, not ranked retrieval. Use this for
        completeness queries: every reference to a symbol, every file
        containing an env var, every match of an error string.
        Only files with recognized text extensions are scanned; binaries
        and unknown extensions are skipped.

        For conceptual queries ("how does X work"), use search_content.

        Args:
            pattern: Literal substring (default) or regex (when is_regex=True).
            is_regex: Treat pattern as a Python regex.
            case_sensitive: Match case-sensitively. Default false.
            max_results: Hard cap on total matches returned. Default 50.
            file_types: Optional comma-separated file extensions
                (e.g. ".md,.py").
            path_prefix: Optional path prefix to limit the search
                (e.g. "docs/" restricts to that subtree).
            context_lines: Lines of context to include before and after
                each match. Default 0, max 10.
        Returns:
            A dict with 'matches' (list of {file_path, line_number, line,
            context_before, context_after}), 'truncated' (bool), and
            'files_scanned' (int).
        """
        if not pattern:
            raise ValueError("pattern must be a non-empty string")
        if max_results < 1:
            raise ValueError("max_results must be a positive integer")
        if max_results > Config.FIND_MAX_RESULTS_CEILING:
            raise ValueError(
                f"max_results exceeds ceiling of {Config.FIND_MAX_RESULTS_CEILING}"
            )
        if context_lines < 0:
            raise ValueError("context_lines must be non-negative")
        if context_lines > 10:
            raise ValueError("context_lines capped at 10")

        flags = 0 if case_sensitive else re.IGNORECASE
        if is_regex:
            try:
                compiled = re.compile(pattern, flags)
            except re.error as e:
                raise ValueError(f"Invalid regex: {e}") from e
        else:
            compiled = re.compile(re.escape(pattern), flags)

        types_list = None
        if file_types:
            types_list = [t.strip() for t in file_types.split(",") if t.strip()]

        try:
            all_files = await asyncio.to_thread(
                filesystem.list_all_files, path_prefix or ""
            )
        except InvalidPathError as exc:
            raise ValueError(str(exc)) from exc

        matches: list[dict] = []
        files_scanned = 0
        truncated = False

        for fp in all_files:
            if not _is_searchable(fp):
                continue
            if types_list and not any(fp.endswith(ext) for ext in types_list):
                continue
            content = await asyncio.to_thread(filesystem.try_read_text, fp, discoverable_only=True)
            if content is None:
                continue
            files_scanned += 1
            lines = content.splitlines()
            for i, line in enumerate(lines, start=1):
                if compiled.search(line):
                    ctx_before = (
                        lines[max(0, i - 1 - context_lines):i - 1]
                        if context_lines else []
                    )
                    ctx_after = (
                        lines[i:i + context_lines]
                        if context_lines else []
                    )
                    matches.append({
                        "file_path": fp,
                        "line_number": i,
                        "line": line,
                        "context_before": ctx_before,
                        "context_after": ctx_after,
                    })
                    if len(matches) >= max_results:
                        truncated = True
                        break
            if truncated:
                break

        return {
            "matches": matches,
            "truncated": truncated,
            "files_scanned": files_scanned,
        }

    if not Config.READ_ONLY:

        @_write_tool(
            annotations=ToolAnnotations(
                title="Move or rename file",
                readOnlyHint=False,
                destructiveHint=False,
                openWorldHint=False,
            )
        )
        async def move_content(
            source_path: Annotated[
                str, Field(description="Current file path relative to content root")
            ],
            dest_path: Annotated[
                str,
                Field(
                    description="New file path relative to content root; "
                    "must not already exist"
                ),
            ],
            ctx: Context,
        ) -> str:
            """Move or rename a content file.

            The destination must not already exist (files are never
            overwritten by a move); missing parent directories are created
            automatically. Use move_content_directory for whole directories.

            Links are not rewritten. The confirmation lists every link the
            move broke — other files still pointing at the old path, and
            relative links inside the moved file — so they can be fixed.
            Only links, images and stash-embed sources are tracked, not
            plain-text mentions of the path; if the check could not run, or
            had to skip some documents, the confirmation says so.

            Args:
                source_path: Current file path relative to content root
                dest_path: New file path relative to content root
            Returns:
                Confirmation message, followed by any links broken by the move
            """
            links_before = await _link_snapshot()
            filesystem.move_file(source_path, dest_path)
            await notify_write(ctx, CONTENT_MOVED, dest_path, source_path)
            logger.info(f"Moved: {source_path} -> {dest_path}")
            message = f"Moved: {source_path} -> {dest_path}"
            checked = _links_broken_by(links_before, {source_path: dest_path})
            if checked is None:
                return message + _LINKS_NOT_CHECKED
            broken, unscanned = checked
            if broken:
                message += _format_broken_links(broken)
            return message + _format_unscanned(unscanned)

        @_write_tool(
            annotations=ToolAnnotations(
                title="Move content directory",
                readOnlyHint=False,
                destructiveHint=False,
                openWorldHint=False,
            )
        )
        async def move_content_directory(
            source_path: Annotated[
                str, Field(description="Current directory path relative to content root")
            ],
            dest_path: Annotated[
                str,
                Field(
                    description="New directory path relative to content root; "
                    "must not already exist"
                ),
            ],
            ctx: Context,
        ) -> dict:
            """Move or rename an entire directory tree.

            Moves all files and subdirectories from source_path to dest_path.
            The destination must not already exist.

            Links are not rewritten. Relative links between files that moved
            together keep working; every link the move did break is returned
            in 'broken_links' so it can be fixed.

            Args:
                source_path: Current directory path relative to content root
                dest_path: New directory path relative to content root
            Returns:
                A dict with 'source', 'destination', 'files_moved' count,
                'link_check', and 'broken_links': a list of
                {file, old_target, new_target} — edit 'file' so the link that
                reached 'old_target' reaches 'new_target' (capped at 50;
                'broken_links_total' is set when there are more).
                'link_check' is "complete", "partial" (links inside the
                documents listed in 'unscanned_files' are unknown — check
                those yourself) or "unavailable" (the check did not run and
                'broken_links' is absent). Plain-text mentions of a path are
                never tracked.
            """
            links_before = await _link_snapshot()
            moved_files = filesystem.move_directory(source_path, dest_path)

            # Handle resource registration changes for any README.md files
            resources_changed = False
            for old_path, new_path in moved_files:
                if await notify_write(ctx, CONTENT_MOVED, new_path, old_path, batch=True):
                    resources_changed = True

            if resources_changed:
                await ctx.send_resource_list_changed()

            logger.info(f"Moved directory: {source_path} -> {dest_path} ({len(moved_files)} files)")
            checked = _links_broken_by(
                links_before, dict(moved_files), {source_path: dest_path}
            )
            return {
                "source": source_path,
                "destination": dest_path,
                "files_moved": len(moved_files),
                **_link_check_fields(checked),
            }

        @_write_tool(
            annotations=ToolAnnotations(
                title="Move multiple files",
                readOnlyHint=False,
                destructiveHint=False,
                openWorldHint=False,
            )
        )
        async def move_content_batch(
            moves: Annotated[
                list[MoveOperation],
                Field(
                    min_length=1,
                    max_length=10,
                    description="Move operations (max 10); no duplicate sources or "
                    "destinations, and no path may be both",
                ),
            ],
            ctx: Context,
        ) -> dict:
            """Move or rename multiple files in a single operation.

            All validations run before any moves — if any move fails validation
            the entire operation is aborted and no files are moved. Destinations
            must not already exist.

            Links are not rewritten. Every link the moves broke is returned in
            'broken_links' so it can be fixed.

            Args:
                moves: List of move operations (max 10), each with source_path and dest_path
            Returns:
                A dict with 'results' list containing source, destination, and
                status per file, 'link_check', and 'broken_links': a list of
                {file, old_target, new_target} — edit 'file' so the link that
                reached 'old_target' reaches 'new_target'. 'link_check' is
                "complete", "partial" (links inside the documents listed in
                'unscanned_files' are unknown — check those yourself) or
                "unavailable" (the check did not run and 'broken_links' is
                absent). Plain-text mentions of a path are never tracked.
            """
            if len(moves) == 0:
                raise ValueError("At least one move operation is required.")
            if len(moves) > 10:
                raise ValueError(f"Maximum 10 moves per batch. Got {len(moves)}.")

            sources = [m.source_path for m in moves]
            if len(sources) != len(set(sources)):
                raise ValueError("Duplicate source paths are not allowed in a single batch move.")

            dests = [m.dest_path for m in moves]
            if len(dests) != len(set(dests)):
                raise ValueError(
                    "Duplicate destination paths are not allowed in a single batch move."
                )

            source_set = set(sources)
            dest_set = set(dests)
            overlap = source_set & dest_set
            if overlap:
                raise ValueError(
                    f"Paths cannot appear as both source and destination: {overlap}. "
                    "Use intermediate paths for swap operations."
                )

            # The link scan awaits, so it must come before the filesystem
            # checks: nothing may yield between those checks and the moves,
            # or another request could invalidate them and leave the batch
            # half applied.
            links_before = await _link_snapshot()

            for m in moves:
                if not filesystem.file_exists(m.source_path):
                    raise ValueError(f"Source file not found: {m.source_path}")
                dst = filesystem._resolve_path(m.dest_path)
                if dst.exists():
                    raise ValueError(f"Destination already exists: {m.dest_path}")

            results = []
            resources_changed = False

            for m in moves:
                filesystem.move_file(m.source_path, m.dest_path)
                if await notify_write(ctx, CONTENT_MOVED, m.dest_path, m.source_path, batch=True):
                    resources_changed = True
                logger.info(f"Moved: {m.source_path} -> {m.dest_path}")
                results.append({
                    "source": m.source_path,
                    "destination": m.dest_path,
                    "result": "ok",
                })

            if resources_changed:
                await ctx.send_resource_list_changed()

            checked = _links_broken_by(
                links_before, {m.source_path: m.dest_path for m in moves}
            )
            return {"results": results, **_link_check_fields(checked)}

    # --- Search tool (conditional) ---

    if search_engine is not None:

        @mcp.tool(
            annotations=ToolAnnotations(
                title="Search content by meaning",
                readOnlyHint=True,
                openWorldHint=False,
            )
        )
        async def search_content(
            query: str,
            max_results: int = 5,
            file_types: str | None = None,
        ) -> str:
            """Search for content by meaning using semantic similarity.

            Best for conceptual or open-ended queries where the most relevant
            chunks matter even if the exact wording differs — e.g. "how does
            the transaction system handle rollback", "what's the indexing
            strategy for embeddings". Returns the top-k ranked results.

            For literal substring or regex matching with exhaustive results
            (every file mentioning STASH_FOO, every reference to an old
            symbol, every occurrence of an error string), use find_content
            instead — it returns every match up to max_results (see the
            truncated flag) rather than a ranked top-k.

            Results are ranked best-first, and a search always returns its
            nearest neighbours — even for a question the store has nothing
            on. Each result therefore shows its similarity to the query, and
            is marked "below noise floor" when it matches no better than
            unrelated text does on this server. When every result is below
            the floor the output opens with "No close match": treat that as
            "the store does not cover this", not as an answer to read.
            Similarity is comparable across queries on one server; its scale
            depends on the embedding model, so judge it by the floor rather
            than by the raw number.

            Args:
                query: Natural language search query
                max_results: Maximum number of results (default 5)
                file_types: Optional comma-separated file extensions
                    (e.g. ".md,.py")
            Returns:
                Search results formatted as a string; each result shows the
                path, its similarity and a snippet
            """
            types_list = None
            if file_types:
                types_list = [
                    t.strip() for t in file_types.split(",") if t.strip()
                ]

            # A cold floor can await remote embedding calls. Retrieve and
            # validate snippets after that wait, just as the REST endpoint does.
            floor = await search_engine.noise_floor("question")
            t0 = time.perf_counter()
            results = await search_engine.search(
                query, max_results=max_results, file_types=types_list
            )
            get_metrics().record_search_query(
                query=query,
                provider=Config.SEARCH_EMBEDDER_MODEL,
                result_count=len(results),
                duration_ms=(time.perf_counter() - t0) * 1000,
            )

            if not results:
                return "No results found."

            similarities = [r.similarity for r in results if r.similarity is not None]
            lines = []
            if floor is not None and similarities and max(similarities) < floor:
                lines.append(
                    f"No close match: the best similarity here "
                    f"({max(similarities):.2f}) is below this index's noise floor "
                    f"({floor:.2f}), the level unrelated queries reach. These are "
                    f"nearest neighbours, not answers — rephrase the query, or use "
                    f"find_content for a literal string."
                )
                lines.append("")
            for r in results:
                if r.similarity is None:
                    relevance = "similarity unknown"
                elif floor is not None and r.similarity < floor:
                    relevance = f"similarity {r.similarity:.2f}, below noise floor"
                else:
                    relevance = f"similarity {r.similarity:.2f}"
                lines.append(f"📄 {r.file_path} ({relevance})")
                if r.context:
                    lines.append(f"   Context: {r.context}")
                if r.last_changed_at:
                    lines.append(f"   Last changed: {r.last_changed_at} by {r.changed_by}")
                if r.commit_message:
                    lines.append(f"   Commit: {r.commit_message}")
                snippet = r.content[:200]
                if len(r.content) > 200:
                    snippet += "..."
                lines.append(f"   {snippet}")
                lines.append("")
            return "\n".join(lines)

    # --- Git tools (registered only when GIT_TRACKING is enabled) ---

    if git_backend is not None:
        def git_path(view: FileSystem, path: str) -> str:
            return view._resolve_path(path).relative_to(view.content_dir).as_posix()

        def working_tree_file(path: str):
            view = tm.current_filesystem() if tm is not None else published_fs
            # Git expands a directory pathspec to every tracked descendant.
            # A file diff must not include a nested administrative directory.
            full = view._resolve_path(path)
            if full.is_dir():
                raise ValueError("Select a file for diff or blame.")
            relative = full.relative_to(view.content_dir).as_posix()
            if view is published_fs:
                return git_backend, relative
            from .git_backend import GitBackend

            return GitBackend(view.content_dir), relative

        @mcp.tool(
            annotations=ToolAnnotations(
                title="Log file history",
                readOnlyHint=True,
                openWorldHint=False,
            )
        )
        async def log_content(
            path: ContentPath,
            max_count: Annotated[
                int, Field(ge=1, description="Maximum number of commits to return")
            ] = 20,
        ) -> str:
            """Return recent git commits touching a file.

            Each line is: short hash, ISO timestamp, author, commit message.
            Uncommitted changes (e.g. writes in an open transaction) do not
            appear until committed.

            Args:
                path: File path relative to content root
                max_count: Maximum number of commits to return (default 20)
            Returns:
                Commit history formatted as a string, or a "No git history
                found" message for files with no commits
            """
            import asyncio

            path = git_path(published_fs, path)
            entries = await asyncio.to_thread(git_backend.log, path, max_count)
            if not entries:
                return f"No git history found for '{path}'."
            lines = []
            for e in entries:
                lines.append(
                    f"{e.commit_hash[:8]}  {e.timestamp.isoformat()}  {e.author}  {e.message}"
                )
            return "\n".join(lines)

        @mcp.tool(
            annotations=ToolAnnotations(
                title="View file changes",
                readOnlyHint=True,
                openWorldHint=False,
            )
        )
        async def diff_content(
            path: ContentPath,
            ref: Annotated[
                str | None,
                Field(
                    description="Git ref to diff against (default HEAD~1). "
                    "Use 'HEAD' to see uncommitted changes"
                ),
            ] = None,
        ) -> str:
            """Show what changed in a file since a given git ref.

            Compares the file's current on-disk content (working tree)
            against *ref*. The default HEAD~1 shows changes since the
            previous commit; pass ref='HEAD' to see only uncommitted
            changes, such as pending edits in an open transaction.

            Args:
                path: File path relative to content root
                ref: Git ref to diff against (default: HEAD~1)
            Returns:
                Unified diff as a string; an empty string means no changes.
                Invalid refs return git's error text instead of a diff.
            """
            import asyncio

            backend, path = working_tree_file(path)
            return await asyncio.to_thread(backend.diff, path, ref)

        @mcp.tool(
            annotations=ToolAnnotations(
                title="View file blame",
                readOnlyHint=True,
                openWorldHint=False,
            )
        )
        async def blame_content(
            path: ContentPath,
            start_line: Annotated[
                int | None,
                Field(
                    ge=1,
                    description="1-based start line (inclusive); requires end_line "
                    "to also be set, otherwise the whole file is blamed",
                ),
            ] = None,
            end_line: Annotated[
                int | None,
                Field(
                    ge=1,
                    description="1-based end line (inclusive); requires start_line "
                    "to also be set, otherwise the whole file is blamed",
                ),
            ] = None,
        ) -> str:
            """Return line-level authorship and timestamps for a file.

            The line range applies only when BOTH start_line and end_line are
            provided; if either is omitted, the entire file is blamed.

            Args:
                path: File path relative to content root
                start_line: Optional 1-based start line (requires end_line)
                end_line: Optional 1-based end line (requires start_line)
            Returns:
                Blame information formatted as a string
            """
            import asyncio

            backend, path = working_tree_file(path)
            blame_lines = await asyncio.to_thread(backend.blame, path, start_line, end_line)
            if not blame_lines:
                return f"No blame data available for '{path}'."
            lines = []
            for bl in blame_lines:
                lines.append(
                    f"{bl.line_number:4d}  {bl.commit_hash[:8]}  "
                    f"{bl.timestamp.isoformat()}  {bl.author}  {bl.content}"
                )
            return "\n".join(lines)

    # --- Transaction tools (only when write mode + git tracking are both active) ---

    if not Config.READ_ONLY and git_backend is not None:
        if tm is not None:

            @mcp.tool(
                annotations=ToolAnnotations(
                    title="Start transaction",
                    readOnlyHint=False,
                    destructiveHint=False,
                    openWorldHint=False,
                )
            )
            async def start_content_transaction(ctx: Context) -> str:
                """Begin a write transaction and return its UUID.

                Acquires the global transaction lock.  All subsequent mutating
                tool calls (create_content, overwrite_content, edit_content,
                edit_content_batch, delete_content, move_content,
                move_content_directory, move_content_batch) on this session
                will be part of the transaction.  Call
                commit_content_transaction to commit or abort_content_transaction
                to discard.  Only one transaction may be active at a time
                across all sessions; idle transactions are auto-aborted after
                a timeout.

                Returns:
                    Transaction UUID string
                """
                session_id = session_key(ctx)
                try:
                    txn_id = await tm.start_transaction(
                        session_id,
                        Config.TRANSACTION_TIMEOUT,
                        Config.TRANSACTION_LOCK_WAIT,
                    )
                except TransactionError as exc:
                    raise ValueError(str(exc))
                return (
                    f"Transaction started: {txn_id}\n\n"
                    "IMPORTANT: When you are finished making changes, call "
                    "`commit_content_transaction` to save them. If you want to "
                    "discard all changes, call `abort_content_transaction` instead."
                )

            @mcp.tool(
                annotations=ToolAnnotations(
                    title="Commit transaction",
                    readOnlyHint=False,
                    destructiveHint=False,
                    openWorldHint=False,
                )
            )
            async def commit_content_transaction(
                message: Annotated[
                    str,
                    Field(description="Git commit message describing the changes"),
                ],
                ctx: Context,
                author: Annotated[
                    str | None,
                    Field(
                        description='Optional commit author as "Name <email>"; '
                        "defaults to the repository's configured identity"
                    ),
                ] = None,
                transaction_id: str | None = None,
            ) -> str:
                """Commit all changes in the active transaction.

                Publishes the private changes to the local repository and, when
                GIT_SYNC_ENABLED is true, pushes the resulting commit.
                Releases the transaction lock so other sessions may proceed.

                Args:
                    message: Commit message describing the changes
                    transaction_id: ID from start_content_transaction. Supply it for retries.
                    author: Optional commit author in ``"Name <email>"`` format.
                        Defaults to the repository's configured identity.
                Returns:
                    Confirmation string
                """
                session_id = session_key(ctx)
                sync_remote = Config.GIT_SYNC_REMOTE if Config.GIT_SYNC_ENABLED else None
                sync_branch = Config.GIT_SYNC_BRANCH if Config.GIT_SYNC_ENABLED else None
                try:
                    commit = await tm.end_transaction(
                        session_id, message, author, sync_remote, sync_branch,
                        transaction_id=transaction_id,
                    )
                except TransactionError as exc:
                    raise ValueError(str(exc))
                return f"Transaction committed: {commit} — {message}"

            @mcp.tool(
                annotations=ToolAnnotations(
                    title="Abort transaction",
                    readOnlyHint=False,
                    destructiveHint=True,
                    idempotentHint=True,
                    openWorldHint=False,
                )
            )
            async def abort_content_transaction(
                ctx: Context, transaction_id: str | None = None,
            ) -> str:
                """Abort the active transaction and discard all uncommitted changes.

                Removes the private workspace and releases the transaction lock.
                Supply the ID from start_content_transaction when retrying an abort.

                Returns:
                    Confirmation string
                """
                session_id = session_key(ctx)
                try:
                    await tm.abort_transaction(session_id, transaction_id=transaction_id)
                except TransactionError as exc:
                    raise ValueError(str(exc))
                return "Transaction aborted."

            @mcp.tool(
                annotations=ToolAnnotations(
                    title="List transactions",
                    readOnlyHint=True,
                    openWorldHint=False,
                )
            )
            async def list_content_transactions(ctx: Context) -> dict:
                """List active content transactions.

                Returns the current transaction state including whether a
                transaction is active, its ID, which session owns it, and
                whether this session is the owner.  Useful for agent
                retry/recovery scenarios where the agent needs to know if a
                transaction is still open before attempting to start a new one.

                Returns:
                    A dict with 'has_active_transaction' (bool) and optional
                    transaction details.
                """
                session_id = session_key(ctx)
                return tm.get_transaction_status(session_id)

    return mcp
