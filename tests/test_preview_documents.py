"""The host owns navigation and renderer markup. Document content remains inside its boundary."""

import json

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from stash_mcp.api import create_api
from stash_mcp.document_previews import clean_markdown, html_preview
from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import _render_markdown, create_ui_router


def test_markdown_formatting_toc_and_assets(tmp_path):
    fs = FileSystem(tmp_path)
    content = (
        "# A plan\n\n<details open><summary>More</summary>A section</details>\n\n"
        "| A | B |\n|---|---|\n| one | two |\n\n"
        "[Policy](/docs/policy.md#overview) ![image](images/example.png)\n\n"
        '<picture><source srcset="a.png 1x, b.png 2x"><img src="b.png"></picture>\n\n'
        "```gantt\ntitle: My schedule\n```"
    )
    rendered, toc = _render_markdown(content, fs, "folder")
    tree = BeautifulSoup(rendered, "html.parser")
    assert tree.h1["id"] == "stash-doc-a-plan"
    assert 'href="#stash-doc-a-plan"' in toc
    assert tree.details.has_attr("open") and tree.summary.text == "More"
    assert tree.td.text == "one"
    assert tree.img["src"] == "/ui/raw/folder/images/example.png"
    assert tree.source["srcset"] == "/ui/raw/folder/a.png 1x, /ui/raw/folder/b.png 2x"
    assert tree.a["href"] == "/ui/browse/docs/policy.md#stash-doc-overview"
    assert tree.select_one("pre > code.language-gantt").get_text().strip() == "title: My schedule"


def test_markdown_cannot_supply_host_markup_or_controls(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_file("card.html", "<h1>Real card</h1>")
    source = (
        '<style>p{color:red}</style><form><input name="path"></form>'
        '<iframe srcdoc="untrusted"></iframe><script>document.title="changed"</script>'
        '<div id="tree-search" class="editor-area" data-stash-slot="invented" '
        'onclick="x()">Hi</div>'
        "\n\n```stash-embed\nsrc: card.html\n```"
    )
    clean, _ = _render_markdown(source, fs)
    page = BeautifulSoup(clean, "html.parser")
    assert not page.select("script, form, style, [onclick], .editor-area, [data-stash-slot]")
    assert not page.select_one("#tree-search")
    frames = page.select("iframe")
    assert len(frames) == 1 and frames[0]["title"] == "card.html"
    assert not page.find("h1")
    # The same placeholder text inside an attribute must never generate a frame.
    attr = '<p title="&lt;div data-stash-slot=&quot;known&quot;&gt;&lt;/div&gt;">ok</p>'
    attr_doc = clean_markdown(attr, "", slots={"known": "<iframe></iframe>"})
    assert BeautifulSoup(attr_doc, "html.parser").iframe is None


def test_selected_mockup_keeps_css_content_and_inlined_assets(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_bytes("reports/pic.png", b"icon")
    fs.write_bytes("reports/large.png", b"large")
    fs.write_file("reports/styles/card.css", "body { background: url(../pic.png); }")
    raw = (
        '<head><link rel="stylesheet" href="styles/card.css"><style>'
        "@keyframes fade {from {opacity:0} to {opacity:1}}"
        "body :is(h2,p) {animation:fade 1s}</style></head>"
        '<body><section id="card"><h2>Card</h2><details><summary>Details</summary></details>'
        '<picture><source srcset="pic.png 1x, large.png 2x"><img src="pic.png"></picture>'
        '<a href="../guide.md">Guide</a><button onclick="go()">Go</button></section>'
        '<section id="unused">Other</section><script>function go(){}</script></body>'
    )
    outer = BeautifulSoup(html_preview(raw, "reports/page.html", fs, "#card"), "html.parser")
    frame = outer.iframe
    assert frame["sandbox"] == ["allow-scripts"] and frame["referrerpolicy"] == "no-referrer"
    assert json.loads(frame["data-preview-links"]) == ["/ui/browse/guide.md"]
    assert not outer.select("h2, section, button, style")
    child = BeautifulSoup(frame["srcdoc"], "html.parser")
    assert child.h2.text == "Card" and child.summary.text == "Details"
    assert child.select_one("#unused") is None
    assert child.a["data-stash-link"] == "0"
    assert child.img["src"] == "data:image/png;base64,aWNvbg=="
    assert (
        child.source["srcset"]
        == "data:image/png;base64,aWNvbg== 1x, data:image/png;base64,bGFyZ2U= 2x"
    )
    assert "@keyframes fade" in child.style.text and ":is(h2,p)" in child.style.text
    assert "data:image/png;base64,aWNvbg==" in child.style.text
    assert not child.button.has_attr("onclick")
    scripts = child.select("script")
    assert len(scripts) == 1 and scripts[0].has_attr("nonce")
    policy = child.find("meta", attrs={"http-equiv": "Content-Security-Policy"})["content"]
    assert f"script-src 'nonce-{scripts[0]['nonce']}'" in policy
    assert "frame-src 'none'" in policy and "connect-src 'none'" in policy


def test_standalone_preserves_head_script_and_native_controls(tmp_path):
    raw = (
        "<!doctype html><html><head><script>function flip(){return 1}</script></head>"
        "<body><details open><summary>Tabs</summary>Panel</details>"
        '<button onclick="flip()">Switch</button></body></html>'
    )
    fs = FileSystem(tmp_path)
    fs.write_file("demo.html", raw)
    app = create_api(fs)
    app.include_router(create_ui_router(fs))
    page = BeautifulSoup(TestClient(app).get("/ui/browse/demo.html").text, "html.parser")
    frame = page.select_one(".viewer-html-frame iframe")
    assert frame["sandbox"] == ["allow-scripts"]
    child = BeautifulSoup(frame["srcdoc"], "html.parser")
    assert child.button["onclick"] == "flip()"
    assert child.summary.text == "Tabs" and "function flip()" in child.head.script.string
    policy = child.find("meta", attrs={"http-equiv": "Content-Security-Policy"})["content"]
    assert "script-src 'unsafe-inline'" in policy and "form-action 'none'" in policy
    assert frame["srcdoc"].index("Content-Security-Policy") < frame["srcdoc"].index(
        "function flip()"
    )
    assert "function flip()" not in "\n".join(str(tag) for tag in page.select("script"))


def test_frame_assets_check_canonical_and_lexical_visibility(tmp_path):
    root = tmp_path / "store"
    fs = FileSystem(root, ["public/**"])
    fs.write_bytes("private/photo.png", b"private")
    fs.write_bytes("public/local.png", b"ok")
    fs.write_bytes("public/data.txt", b"not an image")
    (root / "public" / "alias.png").symlink_to(root / "private/photo.png")
    (root / "public" / "alias-type.png").symlink_to(root / "public/data.txt")
    mock = "".join(
        f'<img src="{src}">'
        for src in [
            "local.png",
            "alias.png",
            "alias-type.png",
            "../private/photo.png",
            "https://example.com/image.png",
        ]
    )
    wrapper = BeautifulSoup(html_preview(mock, "public/doc.html", fs), "html.parser")
    imgs = BeautifulSoup(wrapper.iframe["srcdoc"], "html.parser").select("img")
    assert [img.get("src") for img in imgs] == [
        "data:image/png;base64,b2s=",
        None,
        None,
        None,
        None,
    ]


def test_raw_xml_carries_same_restrictions_as_raw_html(tmp_path):
    fs = FileSystem(tmp_path)
    app = create_api(fs)
    app.include_router(create_ui_router(fs))
    client = TestClient(app)
    for name in ("doc.xml", "doc.html", "picture.svg"):
        fs.write_file(name, "<x/>")
        response = client.get("/ui/raw/" + name)
        assert response.status_code == 200
        assert "sandbox" in response.headers["Content-Security-Policy"]
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_mockup_base_anchors_assets_and_links_without_changing_the_browser_base(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_bytes("shared/img.png", b"image")
    markup = (
        '<head><base href="../shared/"></head><body><img src="img.png"><a href="guide.md">G</a>'
    )
    frame = BeautifulSoup(html_preview(markup, "docs/page.html", fs), "html.parser").iframe
    child = BeautifulSoup(frame["srcdoc"], "html.parser")
    assert not child.find("base")
    assert child.img["src"] == "data:image/png;base64,aW1hZ2U="
    assert json.loads(frame["data-preview-links"]) == ["/ui/browse/shared/guide.md"]
    remote = markup.replace("../shared/", "https://example.com/shared/")
    frame = BeautifulSoup(html_preview(remote, "docs/page.html", fs), "html.parser").iframe
    assert not BeautifulSoup(frame["srcdoc"], "html.parser").img.has_attr("src")
    assert json.loads(frame["data-preview-links"]) == []


def test_query_only_links_stay_on_the_viewed_document(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_file(
        "docs/guide.md", "[Source](?view=source) [Here](#intro) [Sibling](other.md?x=1)\n"
    )
    app = create_api(fs)
    app.include_router(create_ui_router(fs))
    page = BeautifulSoup(TestClient(app).get("/ui/browse/docs/guide.md").text, "html.parser")
    links = {a.text: a["href"] for a in page.select(".markdown-body a")}
    assert links["Source"] == "/ui/browse/docs/guide.md?view=source"
    assert links["Here"] == "#stash-doc-intro"
    assert links["Sibling"] == "/ui/browse/docs/other.md?x=1"
