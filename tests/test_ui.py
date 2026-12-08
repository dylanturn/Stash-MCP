"""Tests for UI routes."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient

from stash_mcp.api import create_api
from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import create_ui_router


class _HistoryGitBackend:
    def activity(self, path=None, max_count=20, skip=0):
        from datetime import UTC, datetime

        from stash_mcp.git_backend import ActivityEntry, ChangedFile, LogEntry
        changed_path = path or "docs/what?#.md"
        return [
            ActivityEntry(
                LogEntry(
                    "abcdef123456",
                    "Alex",
                    datetime(2026, 8, 25, tzinfo=UTC),
                    f"Update {path or 'stash'}",
                ),
                [ChangedFile(changed_path, "M")],
            )
        ]

    def revision_diff(self, path, commit_hash):
        return "\n".join(
            [
                f"diff --git a/{path} b/{path}",
                f"--- a/{path}",
                f"+++ b/{path}",
                "@@ -1 +1 @@",
                "-old <unsafe>",
                "+new & improved",
            ]
        )


# Simple mock embedding for search-enabled UI tests
async def _mock_embed(texts: list[str]) -> list[list[float]]:
    keywords = [
        "auth", "oauth", "flow", "meeting", "notes",
        "config", "database", "test", "search", "content",
        "section", "project", "file", "data", "code", "doc",
    ]
    embeddings = []
    for text in texts:
        text_lower = text.lower()
        vec = [float(text_lower.count(kw)) for kw in keywords]
        vec[0] += 0.1
        embeddings.append(vec)
    return embeddings


@pytest.fixture
def ui_client():
    """Create a test client with UI router and temporary filesystem."""
    with TemporaryDirectory() as tmpdir:
        fs = FileSystem(Path(tmpdir))
        fs.write_file("hello.md", "# Hello World")
        fs.write_file("docs/readme.md", "# README\nSome content here.")
        fs.write_file("data/config.json", '{"key": "value"}')

        app = create_api(fs)
        router = create_ui_router(fs)
        app.include_router(router)
        client = TestClient(app)
        yield client


class TestUIHome:
    """Tests for /ui redirect."""

    def test_ui_redirects_to_browse(self, ui_client):
        """GET /ui redirects to /ui/browse/."""
        response = ui_client.get("/ui", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/ui/browse/"


class TestUIBrowse:
    """Tests for /ui/browse/ routes."""

    @pytest.mark.parametrize("route", ["api/content", "ui/raw", "ui/browse", "ui/edit"])
    def test_content_routes_exclude_git_metadata(self, tmp_path, route):
        fs = FileSystem(tmp_path)
        fs.write_file("guide.md", "Public guide")
        admin = tmp_path / "project" / ".git"
        admin.mkdir(parents=True)
        metadata = admin / "note.md"
        metadata.write_text("Internal fixture text", encoding="utf-8")
        (tmp_path / "alias.md").symlink_to(metadata)
        app = create_api(fs)
        app.include_router(create_ui_router(fs))

        with TestClient(app) as client:
            normal = client.get(f"/{route}/guide.md")
            assert normal.status_code == 200
            assert "Public guide" in normal.text
            for path in ["project/.git/note.md", "alias.md"]:
                response = client.get(f"/{route}/{path}")
                assert "Internal fixture text" not in response.text
                assert response.status_code in (400, 403, 404) or (
                    response.status_code == 200 and 'class="error-msg"' in response.text
                )

    def test_browse_root_lists_files(self, ui_client):
        """GET /ui/browse/ shows root directory listing."""
        response = ui_client.get("/ui/browse/")
        assert response.status_code == 200
        body = response.text
        assert "hello.md" in body
        assert "docs" in body
        assert "data" in body

    def test_browse_subdirectory(self, ui_client):
        """GET /ui/browse/docs lists directory contents."""
        response = ui_client.get("/ui/browse/docs")
        assert response.status_code == 200
        body = response.text
        assert "readme.md" in body

    def test_browse_file_shows_content(self, ui_client):
        """GET /ui/browse/hello.md shows file content rendered as markdown."""
        response = ui_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        body = response.text
        # Markdown files are rendered to HTML
        assert "Hello World</h1>" in body
        assert "markdown-body" in body
        # Should show metadata panel
        assert "text/markdown" in body
        # Should have edit link
        assert "/ui/edit/hello.md" in body

    def test_browse_file_no_breadcrumbs(self, ui_client):
        """File view does not include breadcrumb navigation."""
        response = ui_client.get("/ui/browse/docs/readme.md")
        assert response.status_code == 200
        body = response.text
        assert "breadcrumbs" not in body or 'class="breadcrumbs"' not in body

    def test_browse_file_has_metadata(self, ui_client):
        """File view shows metadata in right panel."""
        response = ui_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        body = response.text
        assert "Document Metadata" in body
        assert "Words" in body
        assert "Characters" in body

    def test_browse_directory_has_sidebar_tree(self, ui_client):
        """Browse page includes sidebar with file tree."""
        response = ui_client.get("/ui/browse/")
        assert response.status_code == 200
        body = response.text
        assert "Stash-MCP" in body
        assert "New Document" in body
        assert 'class="tree-folder-link" href="/ui/browse/docs"' in body

        folder = ui_client.get("/ui/browse/docs").text
        assert 'class="tree-folder-link selected" href="/ui/browse/docs"' in folder

    def test_directory_uses_view_and_history_tabs(self, ui_client):
        root = ui_client.get("/ui/browse/").text
        assert 'class="mode-tab active" href="/ui/browse/"' in root
        assert 'class="mode-tab" href="/ui/activity"' in root
        assert "View changes" not in root

        folder = ui_client.get("/ui/browse/docs").text
        assert 'class="mode-tab active" href="/ui/browse/docs"' in folder
        assert 'class="mode-tab" href="/ui/activity?path=docs"' in folder


class TestUIActivity:
    @pytest.mark.parametrize("visible_first", [False, True])
    def test_activity_bounds_scan_of_hidden_commits(self, tmp_path, visible_first):
        class HiddenHistoryBackend(_HistoryGitBackend):
            def __init__(self):
                self.skips = []

            def activity(self, path=None, max_count=20, skip=0):
                self.skips.append(skip)
                assert len(self.skips) <= 10, "Activity scanned too many pages"
                entries = super().activity(path=".hidden.md") * max_count
                if visible_first and skip == 0:
                    entries[0] = super().activity(path="visible.md")[0]
                return entries

        backend = HiddenHistoryBackend()
        fs = FileSystem(tmp_path)
        app = create_api(fs)
        app.include_router(create_ui_router(fs, git_backend=backend))

        response = TestClient(app).get("/ui/activity")

        assert response.status_code == 200
        assert backend.skips == list(range(0, 300, 30))
        assert "Older commits were not scanned." in response.text
        assert ".hidden.md" not in response.text
        assert ("Update visible.md" in response.text) is visible_first

    def test_directory_listing_url_encodes_folder_and_file_links(self, tmp_path):
        from bs4 import BeautifulSoup

        fs = FileSystem(tmp_path)
        fs.write_file("docs?#/note?#.md", "reserved path content")
        app = create_api(fs)
        app.include_router(create_ui_router(fs))
        client = TestClient(app)

        root = BeautifulSoup(client.get("/ui/browse/").text, "html.parser")
        folder_link = root.select_one("td.dir a")["href"]
        assert folder_link == "/ui/browse/docs%3F%23"
        folder = client.get(folder_link)
        assert folder.status_code == 200
        listing = BeautifulSoup(folder.text, "html.parser")
        file_link = listing.select_one("td.name a")["href"]
        assert file_link == "/ui/browse/docs%3F%23/note%3F%23.md"
        file_response = client.get(file_link)
        assert file_response.status_code == 200
        assert "reserved path content" in file_response.text

    @pytest.mark.parametrize("revision", ["", "abcdef123456"])
    def test_history_without_git_shows_enablement_message(self, ui_client, revision):
        response = ui_client.get("/ui/history/hello.md", params={"revision": revision})

        assert response.status_code == 200
        assert "Enable Git tracking to see change history." in response.text
        assert "No textual changes in this revision." not in response.text
        assert "Revision diff" not in response.text

    @pytest.mark.parametrize("revision", ["", "abcdef123456"])
    @pytest.mark.parametrize("read_only", [False, True])
    @pytest.mark.parametrize("git_enabled", [False, True])
    def test_history_edit_tab_respects_read_only(
        self, tmp_path, revision, read_only, git_enabled
    ):
        fs = FileSystem(tmp_path)
        fs.write_file("hello.md", "hello")
        app = create_api(fs)
        app.include_router(
            create_ui_router(
                fs,
                read_only=read_only,
                git_backend=_HistoryGitBackend() if git_enabled else None,
            )
        )
        response = TestClient(app).get(
            "/ui/history/hello.md", params={"revision": revision}
        )

        assert response.status_code == 200
        assert ('href="/ui/edit/hello.md"' in response.text) is (not read_only)
        assert 'href="/ui/browse/hello.md"' in response.text
        assert 'class="mode-tab active" href="/ui/history/hello.md"' in response.text

    def test_stash_folder_and_file_history(self):
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("docs/readme.md", "hello")
            app = create_api(fs)
            app.include_router(create_ui_router(fs, git_backend=_HistoryGitBackend()))
            client = TestClient(app)
            stash = client.get("/ui/activity")
            assert stash.status_code == 200
            assert "Entire stash" in stash.text
            assert "/ui/history/docs/what%3F%23.md" in stash.text
            folder_history = client.get("/ui/activity?path=docs").text
            assert "Update docs" in folder_history
            assert 'class="mode-tab" href="/ui/browse/docs"' in folder_history
            assert (
                'class="mode-tab active" href="/ui/activity?path=docs"'
                in folder_history
            )
            assert "File history" in client.get("/ui/history/docs/readme.md").text

            file_history = client.get("/ui/history/docs/readme.md").text
            assert (
                "/ui/history/docs/readme.md?revision=abcdef123456" in file_history
            )
            revision = client.get(
                "/ui/history/docs/readme.md?revision=abcdef123456"
            )
            assert revision.status_code == 200
            assert "Revision diff" in revision.text
            assert 'class="diff-line diff-del"' in revision.text
            assert "-old &lt;unsafe&gt;" in revision.text
            assert 'class="diff-line diff-add"' in revision.text
            assert "+new &amp; improved" in revision.text

    def test_new_activity_links_url_encode_paths(self):
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("docs?#/readme.md", "hello")
            app = create_api(fs)
            app.include_router(create_ui_router(fs, git_backend=_HistoryGitBackend()))
            client = TestClient(app)

            root = client.get("/ui/browse/")
            assert 'href="/ui/browse/docs%3F%23"' in root.text

            folder = client.get("/ui/browse/docs%3F%23")
            assert '/ui/activity?path=docs%3F%23' in folder.text

            history = client.get("/ui/history/docs%3F%23/readme.md")
            assert '/ui/activity?path=docs%3F%23' in history.text
            assert '/ui/history/docs%3F%23/readme.md' in history.text

    def test_activity_hides_filtered_paths_and_empty_commits(self):
        class FilteredHistoryBackend(_HistoryGitBackend):
            def activity(self, path=None, max_count=20, skip=0):
                from datetime import UTC, datetime

                from stash_mcp.git_backend import ActivityEntry, ChangedFile, LogEntry

                timestamp = datetime(2026, 8, 25, tzinfo=UTC)
                return [
                    ActivityEntry(
                        LogEntry("visible", "Alex", timestamp, "Mixed changes"),
                        [
                            ChangedFile("visible.md", "M"),
                            ChangedFile("excluded.txt", "M"),
                            ChangedFile(".secret.md", "M"),
                            ChangedFile("docs/.private/note.md", "M"),
                        ],
                    ),
                    ActivityEntry(
                        LogEntry("hidden", "Alex", timestamp, "Hidden only"),
                        [ChangedFile("excluded.txt", "M")],
                    ),
                ]

        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir), include_patterns=["**/*.md", "*.md"])
            app = create_api(fs)
            app.include_router(create_ui_router(fs, git_backend=FilteredHistoryBackend()))
            body = TestClient(app).get("/ui/activity").text

            assert "visible.md" in body
            assert "excluded.txt" not in body
            assert ".secret.md" not in body
            assert ".private" not in body
            assert "Mixed changes" in body
            assert "Hidden only" not in body

    def test_history_rejects_hidden_excluded_and_traversal_paths(self):
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir), include_patterns=["*.md"])
            fs.write_file("visible.md", "visible")
            app = create_api(fs)
            app.include_router(create_ui_router(fs, git_backend=_HistoryGitBackend()))
            client = TestClient(app)

            assert client.get("/ui/history/visible.md").status_code == 200
            assert client.get("/ui/history/.secret.md").status_code == 404
            assert client.get("/ui/history/excluded.txt").status_code == 404
            assert client.get("/ui/history/%2E%2E/outside.md").status_code == 404

    def test_activity_paginates_past_commits_with_no_visible_files(self):
        class PaginatedBackend(_HistoryGitBackend):
            def activity(self, path=None, max_count=20, skip=0):
                from datetime import UTC, datetime

                from stash_mcp.git_backend import ActivityEntry, ChangedFile, LogEntry

                if skip == 0:
                    return [
                        ActivityEntry(
                            LogEntry(str(i), "Alex", datetime(2026, 9, 5, tzinfo=UTC), "Hidden"),
                            [ChangedFile(f".hidden-{i}.md", "M")],
                        )
                        for i in range(max_count)
                    ]
                return [
                    ActivityEntry(
                        LogEntry("visible", "Alex", datetime(2026, 9, 5, tzinfo=UTC), "Visible"),
                        [ChangedFile("visible.md", "M")],
                    )
                ]

        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            app = create_api(fs)
            app.include_router(create_ui_router(fs, git_backend=PaginatedBackend()))
            body = TestClient(app).get("/ui/activity").text

            assert "Visible" in body
            assert ".hidden" not in body

    def test_file_view_links_to_history(self, ui_client):
        assert '/ui/history/hello.md' in ui_client.get("/ui/browse/hello.md").text


class TestUIEdit:
    """Tests for /ui/edit/ routes."""

    def test_edit_shows_editor(self, ui_client):
        """GET /ui/edit/hello.md shows editor with file content."""
        response = ui_client.get("/ui/edit/hello.md")
        assert response.status_code == 200
        body = response.text
        assert "# Hello World" in body
        assert "textarea" in body.lower()
        assert "Save" in body
        assert "Cancel" in body

    def test_edit_nonexistent_shows_error(self, ui_client):
        """GET /ui/edit/nonexistent.md shows error message."""
        response = ui_client.get("/ui/edit/nonexistent.md")
        assert response.status_code == 200
        body = response.text
        assert "Error" in body


class TestUINew:
    """Tests for /ui/new route."""

    def test_new_shows_creation_form(self, ui_client):
        """GET /ui/new shows a new document form."""
        response = ui_client.get("/ui/new")
        assert response.status_code == 200
        body = response.text
        assert "New Document" in body
        assert "textarea" in body.lower()
        assert 'name="path"' in body
        assert "Create" in body


class TestUISave:
    """Tests for POST /ui/save."""

    def test_save_creates_new_file(self, ui_client):
        """POST /ui/save creates a file and redirects to browse."""
        response = ui_client.post(
            "/ui/save",
            data={"path": "new-file.md", "content": "# New File"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "/ui/browse/new-file.md" in response.headers["location"]

        # Verify file was created (markdown rendered to HTML)
        view_resp = ui_client.get("/ui/browse/new-file.md")
        assert "New File</h1>" in view_resp.text

    def test_save_updates_existing_file(self, ui_client):
        """POST /ui/save updates existing file content."""
        response = ui_client.post(
            "/ui/save",
            data={"path": "hello.md", "content": "# Updated"},
            follow_redirects=False,
        )
        assert response.status_code == 303

        view_resp = ui_client.get("/ui/browse/hello.md")
        assert "Updated</h1>" in view_resp.text

    def test_save_creates_nested_path(self, ui_client):
        """POST /ui/save creates parent directories as needed."""
        response = ui_client.post(
            "/ui/save",
            data={"path": "deep/nested/file.md", "content": "nested content"},
            follow_redirects=False,
        )
        assert response.status_code == 303

        view_resp = ui_client.get("/ui/browse/deep/nested/file.md")
        assert "nested content" in view_resp.text


class TestUIDelete:
    """Tests for POST /ui/delete/."""

    def test_delete_removes_file(self, ui_client):
        """POST /ui/delete/hello.md removes the file and redirects to parent."""
        response = ui_client.post("/ui/delete/hello.md", follow_redirects=False)
        assert response.status_code == 303
        # Should redirect to root (parent of hello.md)
        assert "/ui/browse/" in response.headers["location"]

        # File should be gone
        view_resp = ui_client.get("/ui/browse/hello.md")
        assert "not found" in view_resp.text.lower() or "Path not found" in view_resp.text

    def test_delete_nested_redirects_to_parent(self, ui_client):
        """POST /ui/delete/docs/readme.md redirects to /ui/browse/docs."""
        response = ui_client.post("/ui/delete/docs/readme.md", follow_redirects=False)
        assert response.status_code == 303
        assert "/ui/browse/docs" in response.headers["location"]

    def test_delete_nonexistent_redirects_gracefully(self, ui_client):
        """POST /ui/delete/nonexistent.md still redirects without error."""
        response = ui_client.post("/ui/delete/nonexistent.md", follow_redirects=False)
        assert response.status_code == 303


class TestUIMove:
    """Tests for POST /ui/move/."""

    def test_move_renames_file(self, ui_client):
        """POST /ui/move/hello.md renames the file and redirects to new location."""
        response = ui_client.post(
            "/ui/move/hello.md",
            data={"destination": "renamed.md"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "/ui/browse/renamed.md" in response.headers["location"]

        # Verify file is at new location
        view_resp = ui_client.get("/ui/browse/renamed.md")
        assert "Hello World</h1>" in view_resp.text

        # Verify old path is gone
        old_resp = ui_client.get("/ui/browse/hello.md")
        assert "not found" in old_resp.text.lower() or "Path not found" in old_resp.text

    def test_move_nested_file(self, ui_client):
        """POST /ui/move/docs/readme.md moves to a new path and redirects."""
        response = ui_client.post(
            "/ui/move/docs/readme.md",
            data={"destination": "notes/readme.md"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "/ui/browse/notes/readme.md" in response.headers["location"]

    def test_move_form_present(self, ui_client):
        """GET browse page for a file shows the rename form."""
        response = ui_client.get("/ui/browse/hello.md")
        body = response.text
        assert "Rename / Move" in body
        assert "rename-form" in body
        assert "/ui/move/hello.md" in body
        assert 'name="destination"' in body


class TestUIBacklinks:
    """Tests for the "Referenced By" section of the file view."""

    @pytest.fixture
    def client(self, tmp_path):
        fs = FileSystem(tmp_path)
        fs.write_file("mockups/board.html", "<html><body>board</body></html>")
        fs.write_file(
            "docs/plan & scope.md",
            '# Plan "A" & B\n\n```stash-embed\nsrc: /mockups/board.html\n```\n',
        )
        fs.write_file("index.md", "# Home\n\n[board](mockups/board.html)")
        fs.write_file("lonely.md", "# Lonely\n\nNothing links here.")
        app = create_api(fs)
        app.include_router(create_ui_router(fs))
        client = TestClient(app)
        client.fs = fs
        return client

    def test_lists_referencing_pages(self, client):
        body = client.get("/ui/browse/mockups/board.html").text
        assert "Referenced By" in body
        assert '<span class="backlinks-count">2</span>' in body
        assert '<details class="meta-accordion" id="backlinks" open>' in body
        # Title and path are escaped; the href is URL-encoded.
        assert 'href="/ui/browse/docs/plan%20%26%20scope.md"' in body
        assert '<span class="backlink-title">Plan &quot;A&quot; &amp; B</span>' in body
        assert '<span class="backlink-path">docs/plan &amp; scope.md</span>' in body
        assert 'href="/ui/browse/index.md"' in body
        # Only the stash-embed reference is tagged as an embed.
        assert body.count('<span class="backlink-kind">embed</span>') == 1
        # Sits above the metadata accordion.
        assert body.index("Referenced By") < body.index("Document Metadata")

    def test_embed_source_with_url_characters_is_listed(self, client):
        """The viewer reads a stash-embed src literally; so must the backlinks."""
        client.fs.write_file("mockups/board#1.html", "<html><body>hash board</body></html>")
        client.fs.write_file(
            "hash.md", '# Hash\n\n```stash-embed\nsrc: "/mockups/board#1.html"\n```\n'
        )
        assert "hash board" in client.get("/ui/browse/hash.md").text
        body = client.get("/ui/browse/mockups/board%231.html").text
        assert '<span class="backlinks-count">1</span>' in body
        assert 'href="/ui/browse/hash.md"' in body

    def test_collapsed_when_nothing_references_the_page(self, client):
        body = client.get("/ui/browse/lonely.md").text
        assert '<details class="meta-accordion" id="backlinks">' in body
        assert '<span class="backlinks-count">0</span>' in body
        assert "No other pages reference this one." in body

    def test_reflects_edits_without_restart(self, client):
        client.fs.write_file("lonely.md", "# Lonely\n\nNow see [home](index.md).")
        body = client.get("/ui/browse/index.md").text
        assert '<span class="backlinks-count">1</span>' in body
        assert 'href="/ui/browse/lonely.md"' in body

    def test_directories_have_no_backlinks_section(self, client):
        assert "Referenced By" not in client.get("/ui/browse/docs").text

    def test_links_to_the_document_map(self, client):
        body = client.get("/ui/browse/docs/plan & scope.md").text
        assert 'href="/ui/map?focus=docs/plan%20%26%20scope.md"' in body


class TestUIMap:
    """Tests for the document map page."""

    @staticmethod
    def _client(fs):
        app = create_api(fs)
        app.include_router(create_ui_router(fs))
        return TestClient(app)

    @staticmethod
    def _graph(body):
        import json

        start = body.index('StashMap.render(document.getElementById("map-root"),')
        payload = body[body.index("{", start):]
        graph, end = json.JSONDecoder().raw_decode(payload)
        options = payload[end:payload.index(");", end)]
        return graph, options

    def test_sidebar_links_to_the_map(self, ui_client):
        assert 'href="/ui/map"' in ui_client.get("/ui/browse/").text

    def test_renders_graph_data_and_stats(self, tmp_path):
        fs = FileSystem(tmp_path)
        fs.write_file("index.md", "# Home\n\n[a](docs/a.md) ![logo](logo.png)")
        fs.write_file("docs/a.md", "# A\n\n[home](../index.md)")
        fs.write_file("docs/orphan.md", "# Orphan")
        fs.write_file("logo.png", "x")
        response = self._client(fs).get("/ui/map")
        assert response.status_code == 200
        body = response.text
        assert "3 pages \u00b7 3 links \u00b7 1 unlinked" in body
        assert "vendor/stash-map.js" in body
        graph, options = self._graph(body)
        assert [n["path"] for n in graph["nodes"]] == [
            "docs/a.md", "docs/orphan.md", "index.md", "logo.png",
        ]
        assert len(graph["edges"]) == 3
        assert options == ',{focus:"",listId:"map-list"}'

    def test_focus_is_passed_to_the_map_and_selected_in_the_tree(self, tmp_path):
        fs = FileSystem(tmp_path)
        fs.write_file("docs/a.md", "# A")
        body = self._client(fs).get("/ui/map", params={"focus": "docs/a.md"}).text
        _, options = self._graph(body)
        assert options == ',{focus:"docs/a.md",listId:"map-list"}'
        assert 'class="tree-file selected"' in body

    def test_data_cannot_break_out_of_the_script(self, tmp_path):
        fs = FileSystem(tmp_path)
        fs.write_file(
            "a.html",
            "<title>&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;</title>"
            '<a href="b.md">b</a>',
        )
        fs.write_file("b.md", "# B")
        body = self._client(fs).get("/ui/map", params={"focus": "</script>x"}).text
        assert "</script><script>alert(1)" not in body
        assert "</script>x" not in body
        graph, _ = self._graph(body.replace("<\\/", "</"))
        assert graph["nodes"][0]["title"] == "</script><script>alert(1)</script>"

    def test_lists_pages_and_links_as_plain_html(self, tmp_path):
        """The canvas is unreadable to assistive technology; the list is not."""
        fs = FileSystem(tmp_path)
        fs.write_file("index.md", "# Home\n\n[a](docs/a & b.md) ![logo](logo.png)")
        fs.write_file("docs/a & b.md", '# A "quoted" <b>\n\n[home](../index.md)')
        fs.write_file("docs/orphan.md", "No heading here.")
        fs.write_file("logo.png", "x")
        body = self._client(fs).get("/ui/map").text
        start = body.index('<details class="map-list" id="map-list">')
        listing = body[start:body.index("</details>", start)]
        assert "<summary>Pages and links as a list (4)</summary>" in listing

        # Every page is a real link, labelled with its title and path.
        assert (
            '<a class="map-list-page" href="/ui/browse/index.md">Home</a> '
            '<span class="map-list-path">index.md</span>'
        ) in listing
        assert 'href="/ui/browse/docs/a%20%26%20b.md">A &quot;quoted&quot;</a>' in listing
        assert '<span class="map-list-path">docs/a &amp; b.md</span>' in listing

        # Both directions are listed, with embeds marked.
        home = listing[listing.index('href="/ui/browse/index.md">Home</a> <span'):]
        home = home[:home.index("</ul></li>")]
        assert '<span class="map-list-label">Links to (2):</span>' in home
        assert 'aria-label="A &quot;quoted&quot;, docs/a &amp; b.md"' in home
        assert (
            'aria-label="logo.png, logo.png" title="logo.png">logo.png</a> '
            '<span class="map-list-kind">(embed)</span>'
        ) in home
        assert '<span class="map-list-label">Linked from (1):</span>' in home

        # Unlinked pages say so rather than showing empty lists.
        orphan = listing[listing.index('href="/ui/browse/docs/orphan.md">orphan.md</a>'):]
        assert "No links to or from this page." in orphan[:orphan.index("</ul></li>")]

    def test_empty_stash_shows_a_message(self, tmp_path):
        fs = FileSystem(tmp_path)
        fs.write_file("data.json", "{}")
        body = self._client(fs).get("/ui/map").text
        assert "No markdown or HTML documents to map yet." in body
        assert "StashMap.render" not in body
        assert 'id="map-list"' not in body


class TestUIMarkdown:
    """Tests for markdown rendering."""

    def test_markdown_file_rendered_as_html(self, ui_client):
        """Markdown files should be rendered to HTML, not shown raw."""
        response = ui_client.get("/ui/browse/hello.md")
        body = response.text
        assert "markdown-body" in body
        assert "Hello World</h1>" in body

    def test_non_markdown_file_shown_as_preformatted(self, ui_client):
        """Non-markdown files should be shown in pre tags."""
        response = ui_client.get("/ui/browse/data/config.json")
        body = response.text
        assert "<pre>" in body
        assert "&quot;key&quot;" in body

    def test_markdown_with_formatting(self, ui_client):
        """Markdown with headings and content renders properly."""
        response = ui_client.get("/ui/browse/docs/readme.md")
        body = response.text
        assert "README</h1>" in body
        assert "Some content here." in body


_SAMPLE_OPENAPI = """{
  "openapi": "3.0.0",
  "info": {"title": "Orders API", "version": "1.0.0"},
  "paths": {
    "/orders": {
      "get": {"tags": ["orders"], "summary": "List orders",
              "operationId": "listOrders", "responses": {"200": {"description": "OK"}}},
      "post": {"tags": ["orders"], "summary": "Create order",
               "operationId": "createOrder", "responses": {"201": {"description": "Created"}}}
    },
    "/health": {
      "get": {"tags": ["health"], "summary": "Healthcheck",
              "operationId": "health", "responses": {"200": {"description": "OK"}}}
    }
  },
  "components": {"schemas": {"Order": {"type": "object"}}}
}
"""


@pytest.fixture
def embed_client():
    """UI client with an OpenAPI spec and markdown documents that embed it."""
    with TemporaryDirectory() as tmpdir:
        fs = FileSystem(Path(tmpdir))
        fs.write_file("specs/orders.json", _SAMPLE_OPENAPI)
        fs.write_file(
            "plans/q2.md",
            "# Q2 Plan\n\n"
            "```stash-embed\n"
            "src: /specs/orders.json\n"
            "tag: orders\n"
            "```\n\n"
            "More notes.\n",
        )
        fs.write_file(
            "plans/relative.md",
            "```stash-embed\n"
            "src: ../specs/orders.json\n"
            "path: /health\n"
            "```\n",
        )
        fs.write_file(
            "plans/missing.md",
            "```stash-embed\nsrc: specs/nope.json\n```\n",
        )
        fs.write_file(
            "plans/notapi.md",
            "```stash-embed\nsrc: /plans/q2.md\n```\n",
        )
        fs.write_file(
            "plans/nomatch.md",
            "```stash-embed\nsrc: /specs/orders.json\ntag: ghost\n```\n",
        )
        fs.write_file(
            "plans/badyaml.md",
            "```stash-embed\nsrc: /specs/orders.json\n  tag: : :\n  - bad\n```\n",
        )
        fs.write_file(
            "plans/nosrc.md",
            "```stash-embed\ntag: orders\n```\n",
        )

        app = create_api(fs)
        router = create_ui_router(fs)
        app.include_router(router)
        yield TestClient(app)


class TestUIEmbed:
    """Tests for ```stash-embed``` OpenAPI fragment embedding."""

    def test_embed_by_tag_renders_inline_openapi(self, embed_client):
        body = embed_client.get("/ui/browse/plans/q2.md").text
        assert "embedded-openapi" in body
        assert "Orders API</h1>" in body
        # Surrounding markdown is preserved.
        assert "Q2 Plan</h1>" in body
        assert "More notes." in body
        # Tag filter kept orders operations and excluded health.
        assert "List orders" in body
        assert "Create order" in body
        assert "Healthcheck" not in body
        # Filtered embeds drop the schemas block.
        assert "SCHEMA" not in body

    def test_embed_resolves_relative_src(self, embed_client):
        body = embed_client.get("/ui/browse/plans/relative.md").text
        assert "embedded-openapi" in body
        # path filter kept only /health.
        assert "Healthcheck" in body
        assert "List orders" not in body
        assert "Create order" not in body

    def test_embed_missing_source_shows_error(self, embed_client):
        body = embed_client.get("/ui/browse/plans/missing.md").text
        assert "Embed error" in body
        assert "source not found" in body

    def test_embed_non_openapi_source_shows_error(self, embed_client):
        body = embed_client.get("/ui/browse/plans/notapi.md").text
        assert "Embed error" in body
        # The dispatcher can't infer a type from a markdown source.
        assert "could not determine embed type" in body

    def test_embed_no_matches_shows_error(self, embed_client):
        body = embed_client.get("/ui/browse/plans/nomatch.md").text
        assert "Embed error" in body
        assert "no operations" in body

    def test_embed_invalid_yaml_shows_error(self, embed_client):
        body = embed_client.get("/ui/browse/plans/badyaml.md").text
        assert "Embed error" in body

    def test_embed_missing_src_shows_error(self, embed_client):
        body = embed_client.get("/ui/browse/plans/nosrc.md").text
        assert "Embed error" in body
        assert "src" in body and "field" in body

    def test_embed_src_with_dotdot_segments_is_normalized(self):
        """A `src` with `..` segments that stays inside the content root should
        normalize cleanly — no `/ui/raw/plans/../reports/...`-style URLs end
        up in the rendered output (brittle for caches and path-based
        middleware)."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "reports/q2.html",
                "<body><div id=\"a\"><img src=\"images/foo.png\"></div></body>",
            )
            fs.write_file(
                "plans/draft.md",
                # `../reports/q2.html` from plans/ resolves to reports/q2.html
                # — the `..` should be collapsed before any URL is emitted.
                "```stash-embed\nsrc: ../reports/q2.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/plans/draft.md").text

        # Resolved URL is clean — no `..` segment leaks through.
        assert 'src="/ui/raw/reports/images/foo.png"' in body
        assert ".." not in body.split("embedded-html")[1].split("</div>")[0]

    def test_static_url_caches_mtime(self):
        """`_static_url` should stat each asset at most once per process —
        otherwise every page render does N filesystem hits for the vendor JS."""
        import stash_mcp.ui as ui_mod
        # Clear cache so we start from a known state.
        ui_mod._static_url.cache_clear()
        url1 = ui_mod._static_url("vendor/stash-gantt.js")
        info1 = ui_mod._static_url.cache_info()
        # Second call must be a cache hit (no new miss).
        url2 = ui_mod._static_url("vendor/stash-gantt.js")
        info2 = ui_mod._static_url.cache_info()
        assert url1 == url2
        assert info1.misses == 1
        assert info2.misses == 1
        assert info2.hits >= 1

    def test_embed_src_escaping_content_root_shows_dedicated_error(self):
        """A `src` containing `..` segments that escape the content root must
        produce a clean embed error, not leak the raw `InvalidPathError`
        message through the generic exception handler."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "plans/escape.md",
                "```stash-embed\nsrc: ../../etc/passwd\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/plans/escape.md").text

        assert "Embed error" in body
        assert "outside content directory" in body
        # The generic handler's phrasing must NOT surface here.
        assert "failed to read" not in body


_SAMPLE_HTML = """<!DOCTYPE html>
<html>
<head><title>Q2 Report</title></head>
<body>
<section id="summary"><h2>Summary</h2><p>Things are on track.</p></section>
<section id="risks" class="callout"><h2>Risks</h2>
<ul><li>backfill throughput</li><li>region drift</li></ul></section>
<section id="links"><a href="/internal">internal</a></section>
</body>
</html>
"""


@pytest.fixture
def html_embed_client():
    """UI client with an HTML doc and markdown that embeds slices of it."""
    with TemporaryDirectory() as tmpdir:
        fs = FileSystem(Path(tmpdir))
        fs.write_file("reports/q2.html", _SAMPLE_HTML)
        fs.write_file(
            "plans/with_selector.md",
            "# Plan\n\n"
            "```stash-embed\n"
            "src: /reports/q2.html\n"
            "selector: \"#risks\"\n"
            "```\n",
        )
        fs.write_file(
            "plans/no_selector.md",
            "```stash-embed\nsrc: /reports/q2.html\n```\n",
        )
        fs.write_file(
            "plans/no_match.md",
            "```stash-embed\nsrc: /reports/q2.html\nselector: \"#ghost\"\n```\n",
        )
        fs.write_file(
            "plans/class_selector.md",
            "```stash-embed\nsrc: /reports/q2.html\nselector: \".callout li\"\n```\n",
        )
        # Force a non-html-extension file to be treated as html via the override.
        fs.write_file("snippets/raw.txt", "<div id=\"note\">forced</div>")
        fs.write_file(
            "plans/type_override.md",
            "```stash-embed\n"
            "src: /snippets/raw.txt\n"
            "type: html\n"
            "selector: \"#note\"\n"
            "```\n",
        )
        # Ambiguous file (plain .txt) without an override should error.
        fs.write_file("snippets/plain.txt", "just some text")
        fs.write_file(
            "plans/ambiguous.md",
            "```stash-embed\nsrc: /snippets/plain.txt\n```\n",
        )

        app = create_api(fs)
        router = create_ui_router(fs)
        app.include_router(router)
        yield TestClient(app)


class TestUIEmbedHTML:
    """Tests for HTML fragment embedding via ```stash-embed```."""

    def test_embed_html_by_id_selector(self, html_embed_client):
        body = html_embed_client.get("/ui/browse/plans/with_selector.md").text
        assert "embedded-html" in body
        # Selector kept #risks and its contents.
        assert "Risks</h2>" in body
        assert "backfill throughput" in body
        # Other sections were excluded.
        assert "Summary</h2>" not in body
        assert "Things are on track" not in body

    def test_embed_html_compound_selector(self, html_embed_client):
        body = html_embed_client.get("/ui/browse/plans/class_selector.md").text
        assert "embedded-html" in body
        assert "backfill throughput" in body
        assert "region drift" in body
        # Headings outside the selector are gone.
        assert "Risks</h2>" not in body

    def test_embed_html_without_selector_returns_body(self, html_embed_client):
        import re as _re
        body = html_embed_client.get("/ui/browse/plans/no_selector.md").text
        match = _re.search(
            r'<div class="embedded-html[^"]*">(.*?)</div>\s*<', body, _re.DOTALL,
        )
        assert match, "embedded-html block not found"
        embed_inner = match.group(1)
        # All three sections present when no selector filters them.
        assert "Summary</h2>" in embed_inner
        assert "Risks</h2>" in embed_inner
        # We return body's *contents*, not the <body> tag itself.
        assert "<body" not in embed_inner

    def test_embed_html_no_match_shows_error(self, html_embed_client):
        body = html_embed_client.get("/ui/browse/plans/no_match.md").text
        assert "Embed error" in body
        assert "no elements" in body
        assert "#ghost" in body

    def test_embed_type_override_forces_html(self, html_embed_client):
        body = html_embed_client.get("/ui/browse/plans/type_override.md").text
        assert "embedded-html" in body
        assert "forced" in body

    def test_embed_ambiguous_src_without_type_errors(self, html_embed_client):
        body = html_embed_client.get("/ui/browse/plans/ambiguous.md").text
        assert "Embed error" in body
        assert "could not determine embed type" in body

    def test_embed_html_rewrites_root_selectors_to_scope(self):
        """`body { color }` in the source should become `:scope { color }` so
        it applies to the embed wrapper, not to a (nonexistent) <body> inside
        the embed. Other selectors also get a `:scope ` prefix to gain
        class-level specificity (see test_embed_html_boosts_selector_specificity)."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<!DOCTYPE html><html><head>"
                "<style>"
                "body { color: #1e1e2e; font-family: serif; }"
                "html, body { margin: 0; }"
                ":root { --accent: red; }"
                ".body-text { color: blue; }"
                "p body { not-a-real-rule: 1; }"
                "</style></head><body>"
                "<section id=\"a\">hi</section>"
                "</body></html>",
            )
            fs.write_file("host.md", "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n")
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Root selectors got rewritten to :scope.
        assert ":scope { color: #1e1e2e; font-family: serif; }" in body
        assert ":scope, :scope { margin: 0; }" in body
        assert ":scope { --accent: red; }" in body
        # Non-root selectors get the specificity-boost prefix; the `body`
        # substring inside class names and non-leading positions is preserved.
        assert ":scope .body-text { color: blue; }" in body
        assert ":scope p body { not-a-real-rule: 1; }" in body

    def test_embed_html_emits_host_style_reset(self):
        """A reset block forces text-bearing elements to revert host styles so
        rules like `.markdown-body th { background }` and `.markdown-body code
        { background }` don't bleed into the embed. The reset uses `all: revert`
        with specificity (0,1,1) — ties host's `.markdown-body <el>` rules and
        wins by source order. Source class rules (0,2,0+) still override it."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<head><style>body { color: green; } h2 { margin-top: 0; } "
                ".metric { color: red; }</style></head>"
                "<body><section id=\"a\"><h2>x</h2></section></body>",
            )
            fs.write_file("host.md", "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n")
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Reset is present and uses `all: revert`.
        reset_idx = body.find(":scope h1, :scope h2")
        source_h2_idx = body.find(":scope h2 { margin-top: 0; }")
        source_root_idx = body.find(":scope { color: green; }")
        assert reset_idx >= 0
        assert "all: revert" in body
        # Reset comes before the source's own rules so source wins by order.
        assert source_h2_idx > reset_idx
        assert source_root_idx > reset_idx
        # The reset covers common host-bleed elements: headings, lists, tables,
        # code blocks, inline emphasis.
        for token in ["h1", "h2", "h3", "p", "a", "li", "th", "td",
                      "blockquote", "code", "pre", "strong"]:
            assert f":scope {token}" in body

    def test_embed_html_emits_reset_even_without_source_styles(self):
        """A source with no <style> block still needs the reset so host
        markdown rules like `.markdown-body code { background: #181825 }`
        don't leak through to bare HTML snippets."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "snippet.html",
                "<div id=\"note\">Use <code>x</code> here.</div>",
            )
            fs.write_file(
                "host.md",
                "```stash-embed\nsrc: /snippet.html\nselector: \"#note\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Even with no <style> in the source, the @scope block + reset is emitted.
        assert "<style>@scope (.embed-" in body
        assert "all: revert" in body
        assert ":scope code" in body

    def test_embed_html_boosts_selector_specificity(self):
        """Every non-root selector gets a `:scope ` prefix so source rules tie
        with host rules like `.markdown-body h2 { color: ... }` and win on
        source order. Without this, naked `h2 { ... }` in the source has
        specificity (0,0,1) and loses to the host's (0,1,1)."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<head><style>"
                "h2 { color: green; }"
                "section.callout { background: yellow; }"
                ".metric { font-weight: 700; }"
                "</style></head><body>"
                "<section id=\"a\" class=\"callout\"><h2>hi</h2></section>"
                "</body>",
            )
            fs.write_file("host.md", "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n")
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        assert ":scope h2 { color: green; }" in body
        assert ":scope section.callout { background: yellow; }" in body
        assert ":scope .metric { font-weight: 700; }" in body

    def test_embed_html_styled_source(self):
        """Standalone test: source with <style> emits a scoped @scope block."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<!DOCTYPE html><html><head>"
                "<style>section { border-left: 3px solid red; } "
                ".callout { background: yellow; }</style>"
                "</head><body>"
                "<section id=\"a\" class=\"callout\">hello</section>"
                "</body></html>",
            )
            fs.write_file(
                "host.md",
                "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # The fragment is present.
        assert "hello" in body
        # The source's <style> rules were copied across, with :scope prefix.
        assert ":scope section { border-left: 3px solid red" in body
        assert ":scope .callout { background: yellow" in body
        # And they were wrapped in an @scope rule keyed to this embed.
        assert "@scope (.embed-" in body
        # The fragment carries the matching scope class on its wrapper.
        import re as _re
        scope_match = _re.search(r"@scope \(\.(embed-[a-f0-9]+)\)", body)
        assert scope_match
        scope_class = scope_match.group(1)
        assert f'class="embedded-html {scope_class}"' in body

    def test_embed_html_preserves_functional_pseudo_classes(self):
        """Selector lists inside `:is(...)`, `:not(...)`, `:where(...)`,
        `[attr="a,b"]` etc. must NOT be split on their inner commas. A naive
        `s.split(",")` would shred `:is(h1, h2)` into `:is(h1` and `h2)`,
        producing invalid CSS."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<head><style>"
                ":is(h1, h2, h3) { color: green; }"
                ":not(.x, .y) { padding: 0; }"
                ":where(article, section) p { line-height: 1.5; }"
                "[data-tag=\"a,b\"] { display: none; }"
                "li:nth-child(2n+1 of .ok, .also-ok) { background: blue; }"
                "</style></head>"
                "<body><section id=\"a\">hi</section></body>",
            )
            fs.write_file(
                "host.md",
                "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Inner commas preserved; functional pseudo-classes not fractured.
        assert ":scope :is(h1, h2, h3) { color: green; }" in body
        assert ":scope :not(.x, .y) { padding: 0; }" in body
        assert ":scope :where(article, section) p { line-height: 1.5; }" in body
        assert ':scope [data-tag="a,b"] { display: none; }' in body
        assert ":scope li:nth-child(2n+1 of .ok, .also-ok) { background: blue; }" in body
        # Negative checks: no fragments from a bad comma split.
        assert ":scope h2, h3)" not in body
        assert ":scope .y)" not in body

    def test_embed_html_preserves_keyframes(self):
        """`@keyframes` step lists (`0%`, `from`, `to`) are NOT CSS selectors —
        they must not be prefixed with `:scope` or the animation breaks."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<head><style>"
                "@keyframes fade { 0% { opacity: 0; } 100% { opacity: 1; } }"
                "@-webkit-keyframes slide { from { left: 0; } to { left: 10px; } }"
                ".box { animation: fade 1s; }"
                "</style></head>"
                "<body><section id=\"a\"><div class=\"box\">hi</div></section></body>",
            )
            fs.write_file(
                "host.md",
                "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Keyframe step lists pass through unchanged — no `:scope` prefix
        # injected into `0%`, `100%`, `from`, `to`.
        assert "0% { opacity: 0; }" in body
        assert "100% { opacity: 1; }" in body
        assert "from { left: 0; }" in body
        assert "to { left: 10px; }" in body
        assert ":scope 0%" not in body
        assert ":scope from " not in body
        assert ":scope to " not in body
        # The keyframes at-rule prelude itself is also intact.
        assert "@keyframes fade" in body
        assert "@-webkit-keyframes slide" in body
        # Non-keyframe selectors still get scoped.
        assert ":scope .box" in body

    def test_embed_html_strips_scripts(self):
        """`<script>` elements and `on*` event handlers from embedded HTML are
        stripped so they can't execute in the host document's origin (standalone
        `.html` views run in a sandboxed iframe; embeds inject directly)."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "src.html",
                "<body>"
                "<script>window.pwned = 1;</script>"
                "<div id=\"a\" onclick=\"alert(1)\" onmouseover=\"x()\">"
                "<a href=\"javascript:alert(2)\">bad</a>"
                "<a href=\"/safe\">good</a>"
                "</div></body>",
            )
            fs.write_file(
                "host.md",
                "```stash-embed\nsrc: /src.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/host.md").text

        # Isolate the embed wrapper — the host UI has its own onclick handlers
        # on sidebar buttons, so we can't assert against the whole page.
        import re as _re
        m = _re.search(r'<div class="embedded-html[^"]*">(.*?)</div>', body, _re.DOTALL)
        assert m, "embedded-html wrapper not found"
        embed = m.group(1)

        # No <script>, no event handler attrs, no javascript: URL.
        assert "window.pwned" not in body
        assert "<script" not in embed
        assert "onclick" not in embed
        assert "onmouseover" not in embed
        assert "javascript:alert" not in embed
        # But the safe link and surrounding content are kept.
        assert 'href="/safe"' in embed
        assert ">good<" in embed

    def test_embed_html_rewrites_relative_urls_to_source_dir(self):
        """Relative `src`/`href` inside an embedded fragment must resolve
        relative to the *source HTML's* directory, not the embedding markdown's
        directory. Otherwise `<img src="images/foo.png">` in `reports/q2.html`
        embedded from `plans/draft.md` points at `/ui/raw/plans/images/foo.png`."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file(
                "reports/q2.html",
                "<body><div id=\"a\">"
                "<img src=\"images/foo.png\">"
                "<a href=\"sibling.html\">sib</a>"
                "</div></body>",
            )
            fs.write_file(
                "plans/draft.md",
                "```stash-embed\nsrc: /reports/q2.html\nselector: \"#a\"\n```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/plans/draft.md").text

        # img src rewritten under reports/, not plans/.
        assert 'src="/ui/raw/reports/images/foo.png"' in body
        assert "/ui/raw/plans/images/" not in body
        # anchor href rewritten under reports/ via /ui/browse/.
        assert 'href="/ui/browse/reports/sibling.html"' in body


class TestUIEmbedOpenAPIYamlOverride:
    """Edge case: `type: openapi` with a YAML spec under a non-yaml extension."""

    def test_openapi_yaml_under_txt_with_explicit_type(self):
        """YAML 1.1 parses JSON as a subset, so a single `yaml.safe_load` should
        handle openapi specs regardless of file extension when the user sets
        `type: openapi` explicitly."""
        yaml_spec = (
            "openapi: 3.0.0\n"
            "info:\n"
            "  title: X\n"
            "  version: '1.0'\n"
            "paths:\n"
            "  /things:\n"
            "    get:\n"
            "      operationId: listThings\n"
            "      responses:\n"
            "        '200':\n"
            "          description: OK\n"
        )
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            # Stored under .txt — `_infer_embed_type` would not pick this up
            # automatically; the user must override with `type: openapi`.
            fs.write_file("specs/things.txt", yaml_spec)
            fs.write_file(
                "plans/use.md",
                "```stash-embed\n"
                "src: /specs/things.txt\n"
                "type: openapi\n"
                "```\n",
            )
            app = create_api(fs)
            app.include_router(create_ui_router(fs))
            body = TestClient(app).get("/ui/browse/plans/use.md").text

        # Parsed correctly: operation appears in the embed.
        assert "Embed error" not in body
        assert "listThings" in body
        assert "embedded-openapi" in body


class TestUISearch:
    """Tests for sidebar search functionality."""

    def test_sidebar_has_search_input(self, ui_client):
        """Sidebar should contain a search input."""
        response = ui_client.get("/ui/browse/")
        body = response.text
        assert "tree-search" in body
        assert "handleSearch" in body

    def test_sidebar_without_search_engine_has_filename_filter(self, ui_client):
        """Without search engine, sidebar uses file name placeholder."""
        response = ui_client.get("/ui/browse/")
        body = response.text
        assert "Search files..." in body
        assert 'data-vector-search="true"' not in body
        assert 'id="search-results"' not in body

    def test_sidebar_with_search_engine_has_vector_search(self):
        """With search engine, sidebar uses vector search placeholder and container."""
        from stash_mcp.search import SearchEngine

        with TemporaryDirectory() as tmpdir, TemporaryDirectory() as idx_dir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("hello.md", "# Hello World")
            engine = SearchEngine(
                content_dir=Path(tmpdir),
                index_dir=Path(idx_dir),
                embed_fn=_mock_embed,
            )
            app = create_api(fs)
            router = create_ui_router(fs, search_engine=engine)
            app.include_router(router)
            client = TestClient(app)
            response = client.get("/ui/browse/")
            body = response.text
            assert "Search content" in body
            assert "data-vector-search" in body
            assert 'id="search-results"' in body
            assert "data.indexing" in body
            assert "index is being rebuilt" in body
            assert "search-spinner" in body
            assert "search-loading" in body

    def test_ui_search_endpoint_returns_results(self):
        """GET /ui/search returns vector search results as JSON."""
        from stash_mcp.search import SearchEngine

        with TemporaryDirectory() as tmpdir, TemporaryDirectory() as idx_dir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("docs/auth.md", "# Auth\n\nOAuth2 flow here.")
            fs.write_file("notes.md", "# Meeting Notes\n\nDiscussed timeline.")
            engine = SearchEngine(
                content_dir=Path(tmpdir),
                index_dir=Path(idx_dir),
                embed_fn=_mock_embed,
                filesystem=fs,
            )
            app = create_api(fs)
            router = create_ui_router(fs, search_engine=engine)
            app.include_router(router)
            client = TestClient(app)

            # Build index first
            import asyncio
            asyncio.run(engine.build_index(fs.list_all_files()))

            response = client.get("/ui/search", params={"q": "authentication OAuth"})
            assert response.status_code == 200
            data = response.json()
            assert "results" in data
            assert data["total"] > 0
            assert "indexing" in data
            assert data["indexing"] is False
            result = data["results"][0]
            assert "file_path" in result
            assert "content" in result
            assert "score" in result

    def test_ui_search_empty_query_returns_empty(self):
        """GET /ui/search with empty query returns empty results."""
        from stash_mcp.search import SearchEngine

        with TemporaryDirectory() as tmpdir, TemporaryDirectory() as idx_dir:
            fs = FileSystem(Path(tmpdir))
            engine = SearchEngine(
                content_dir=Path(tmpdir),
                index_dir=Path(idx_dir),
                embed_fn=_mock_embed,
            )
            app = create_api(fs)
            router = create_ui_router(fs, search_engine=engine)
            app.include_router(router)
            client = TestClient(app)

            response = client.get("/ui/search", params={"q": ""})
            assert response.status_code == 200
            data = response.json()
            assert data["results"] == []
            assert data["total"] == 0

    def test_no_search_endpoint_without_engine(self, ui_client):
        """GET /ui/search returns 404 when search engine is not enabled."""
        response = ui_client.get("/ui/search", params={"q": "test"})
        assert response.status_code in (404, 405)


class TestUIFeatures:
    """Tests for UI enhancement features."""

    def test_keyboard_shortcuts_in_js(self, ui_client):
        """Page should include keyboard shortcut handlers."""
        response = ui_client.get("/ui/browse/hello.md")
        body = response.text
        assert "keydown" in body
        assert "ctrlKey" in body

    def test_unsaved_changes_warning_in_js(self, ui_client):
        """Edit page should include unsaved changes warning."""
        response = ui_client.get("/ui/edit/hello.md")
        body = response.text
        assert "beforeunload" in body
        assert "_unsaved" in body

    def test_save_bar_css(self, ui_client):
        """Action bar CSS should be present in edit page."""
        response = ui_client.get("/ui/edit/hello.md")
        body = response.text
        assert "action-bar" in body
        assert "btn-save" in body

    def test_scrollbar_css(self, ui_client):
        """Page should include custom scrollbar styles."""
        response = ui_client.get("/ui/browse/")
        body = response.text
        assert "scrollbar-width:thin" in body
        assert "::-webkit-scrollbar" in body


class TestUIEvents:
    """Tests for event emission from UI mutation routes."""

    @pytest.fixture
    def ui_client_with_listener(self):
        """Create a test client with event listener attached."""
        from unittest.mock import MagicMock

        from stash_mcp.events import _listeners, add_listener

        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("hello.md", "# Hello World")

            app = create_api(fs)
            router = create_ui_router(fs)
            app.include_router(router)
            client = TestClient(app)

            listener = MagicMock()
            add_listener(listener)
            yield client, listener
            _listeners.remove(listener)

    def test_ui_save_new_file_emits_created(self, ui_client_with_listener):
        """POST /ui/save for a new file emits content_created event."""
        client, listener = ui_client_with_listener
        client.post(
            "/ui/save",
            data={"path": "new.md", "content": "# New"},
            follow_redirects=False,
        )
        listener.assert_called_once()
        args = listener.call_args[0]
        assert args[0] == "content_created"
        assert args[1] == "new.md"

    def test_ui_save_existing_file_emits_updated(self, ui_client_with_listener):
        """POST /ui/save for an existing file emits content_updated event."""
        client, listener = ui_client_with_listener
        client.post(
            "/ui/save",
            data={"path": "hello.md", "content": "# Updated"},
            follow_redirects=False,
        )
        listener.assert_called_once()
        args = listener.call_args[0]
        assert args[0] == "content_updated"
        assert args[1] == "hello.md"

    def test_ui_delete_emits_deleted(self, ui_client_with_listener):
        """POST /ui/delete emits content_deleted event."""
        client, listener = ui_client_with_listener
        client.post("/ui/delete/hello.md", follow_redirects=False)
        listener.assert_called_once()
        args = listener.call_args[0]
        assert args[0] == "content_deleted"
        assert args[1] == "hello.md"

    def test_ui_move_emits_moved(self, ui_client_with_listener):
        """POST /ui/move emits content_moved event with correct kwargs."""
        client, listener = ui_client_with_listener
        client.post(
            "/ui/move/hello.md",
            data={"destination": "renamed.md"},
            follow_redirects=False,
        )
        listener.assert_called_once()
        args = listener.call_args[0]
        kwargs = listener.call_args[1]
        assert args[0] == "content_moved"
        assert args[1] == "renamed.md"
        assert kwargs.get("source_path") == "hello.md"


class TestUIReadOnly:
    """Tests for read-only mode (STASH_READ_ONLY=true) in the UI."""

    @pytest.fixture
    def ro_client(self):
        """Create a test client with UI router in read-only mode."""
        with TemporaryDirectory() as tmpdir:
            fs = FileSystem(Path(tmpdir))
            fs.write_file("hello.md", "# Hello World")
            fs.write_file("docs/readme.md", "# README")

            app = create_api(fs)
            router = create_ui_router(fs, read_only=True)
            app.include_router(router)
            client = TestClient(app)
            yield client

    # --- UI elements hidden in read-only mode ---

    def test_no_new_document_button(self, ro_client):
        """Sidebar should not show the New Document button in read-only mode."""
        response = ro_client.get("/ui/browse/")
        assert response.status_code == 200
        assert 'href="/ui/new"' not in response.text
        assert "New Document" not in response.text

    def test_no_edit_tab_in_browse(self, ro_client):
        """File view should not show the Edit tab in read-only mode."""
        response = ro_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        assert 'href="/ui/edit/hello.md"' not in response.text

    def test_no_rename_button_in_browse(self, ro_client):
        """File view should not show the Rename/Move button in read-only mode."""
        response = ro_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        assert 'class="btn-rename"' not in response.text
        assert "Rename / Move" not in response.text

    def test_no_delete_button_in_browse(self, ro_client):
        """File view should not show the Delete button in read-only mode."""
        response = ro_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        assert 'class="btn-delete"' not in response.text

    # --- Write endpoints return 403 in read-only mode ---

    def test_edit_page_returns_403(self, ro_client):
        """GET /ui/edit/ returns 403 in read-only mode."""
        response = ro_client.get("/ui/edit/hello.md")
        assert response.status_code == 403

    def test_new_page_returns_403(self, ro_client):
        """GET /ui/new returns 403 in read-only mode."""
        response = ro_client.get("/ui/new")
        assert response.status_code == 403

    def test_save_returns_403(self, ro_client):
        """POST /ui/save returns 403 in read-only mode."""
        response = ro_client.post(
            "/ui/save",
            data={"path": "new.md", "content": "# New"},
            follow_redirects=False,
        )
        assert response.status_code == 403

    def test_move_returns_403(self, ro_client):
        """POST /ui/move returns 403 in read-only mode."""
        response = ro_client.post(
            "/ui/move/hello.md",
            data={"destination": "renamed.md"},
            follow_redirects=False,
        )
        assert response.status_code == 403

    def test_delete_returns_403(self, ro_client):
        """POST /ui/delete returns 403 in read-only mode."""
        response = ro_client.post("/ui/delete/hello.md", follow_redirects=False)
        assert response.status_code == 403

    # --- Read operations still work in read-only mode ---

    def test_browse_still_works(self, ro_client):
        """GET /ui/browse/ still works in read-only mode."""
        response = ro_client.get("/ui/browse/")
        assert response.status_code == 200
        assert "hello.md" in response.text

    def test_browse_file_still_works(self, ro_client):
        """GET /ui/browse/<file> still works in read-only mode."""
        response = ro_client.get("/ui/browse/hello.md")
        assert response.status_code == 200
        assert "Hello World" in response.text
