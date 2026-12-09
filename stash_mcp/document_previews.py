"""Render document content at the boundary between Stash and its authors."""

import base64
import html
import json
import posixpath
import re
import secrets
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import nh3
import tinycss2
from bs4 import BeautifulSoup, Doctype

from .filesystem import FileSystem, InvalidPathError

_DOCUMENT_ID = "stash-doc-"
_MARKDOWN_TAGS = set(
    "a abbr b blockquote br caption code dd del details div dl dt em figcaption figure h1 h2 "
    "h3 h4 h5 h6 hr i img kbd li mark ol p picture pre s samp small source span strong sub "
    "summary sup table tbody td tfoot th thead tr u ul var".split()
)
_PREVIEW_ASSET_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}
_MAX_ASSET_BYTES = 10 * 1024 * 1024


_SRCSET_URL = re.compile(r"[^\t\r\n\f ]+")


def _srcset(value: str, resolve) -> str:
    # A URL ends at ASCII whitespace. A trailing comma ends a candidate
    # without a descriptor; commas inside a data URL belong to the URL.
    candidates = []
    pos = 0
    while pos < len(value):
        while pos < len(value) and value[pos] in " ,\t\r\n\f":
            pos += 1
        match = _SRCSET_URL.match(value, pos)
        if not match:
            break
        url = match.group()
        pos += len(url)
        descriptor = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            comma = value.find(",", pos)
            end = len(value) if comma == -1 else comma
            descriptor = value[pos:end].strip()
            pos = end + 1
        if descriptor and not re.fullmatch(
            r"(?:[1-9][0-9]*w|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)x)", descriptor
        ):
            continue
        uri = resolve(url)
        if uri:
            candidates.append((uri + " " + descriptor).rstrip())
    return ", ".join(candidates)


def _store_url(value: str, source: str | None, *, base: bool = False):
    """Resolve local references on a synthetic store URL, without consulting the HTTP host."""
    if source is None:
        return None
    if value.startswith("//") or "\\" in value or any(ord(ch) < 32 for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc:
            return None
        # Quote the source separately: URL delimiters can be literal filename characters.
        absolute = urlsplit(urljoin("https://stash.invalid/" + quote(source, safe="/"), value))
    except ValueError:
        return None
    path = unquote(absolute.path).lstrip("/")
    for route in ("ui/browse/", "ui/raw/"):
        if path.startswith(route):
            path = path.removeprefix(route)
            break
    path = posixpath.normpath(path)
    if path == ".":
        if not base:
            return None
        path = ""
    if any(p.startswith(".") for p in PurePosixPath(path).parts):
        return None
    if base and path and absolute.path.endswith("/"):
        path += "/"
    if "\\" in path or any(ord(ch) < 32 for ch in path):
        return None
    return path, absolute.query, absolute.fragment


def _browse_url(path: str, query: str, fragment: str, *, markdown_anchor: bool = False) -> str:
    if markdown_anchor and fragment and path.lower().endswith((".md", ".markdown")):
        fragment = _DOCUMENT_ID + fragment
    return urlunsplit(("", "", "/ui/browse/" + quote(path, safe="/"), query, fragment))


def clean_markdown(
    markup: str, base_dir: str, *, toc: bool = False, slots=None, document_path: str | None = None
) -> str:
    """Clean the rendered HTML, then restore only this render's generated block elements.

    Links resolve against ``document_path`` when given, so a query-only link
    such as ``?view=source`` stays on the viewed document.
    """
    source = document_path or (base_dir + "/" if base_dir else "") + "document.md"
    attributes = {
        "*": {"id", "title"},
        "a": {"href"},
        "img": {"src", "srcset", "sizes", "alt", "width", "height"},
        "source": {"srcset", "sizes", "media", "type"},
        "details": {"open"},
        "td": {"align", "colspan", "rowspan", "style"},
        "th": {"align", "colspan", "rowspan", "style"},
        "ol": {"start", "reversed"},
        "code": {"class"},
        "div": {"class"},
    }
    slots = slots or {}
    if slots:
        attributes["div"].add("data-stash-slot")

    def allow_attr(tag, attr, value):
        if attr == "data-stash-slot":
            return value if value in slots else None
        if attr == "class":
            if toc and tag == "div" and value == "toc":
                return value
            if tag == "code" and re.fullmatch(r"language-[A-Za-z0-9_+#.-]+", value):
                return value
            return None
        if attr == "srcset":
            return _srcset(value, lambda url: allow_attr("img", "src", url)) or None
        if attr not in {"src", "href"}:
            return value
        if value.startswith("#"):
            return "#" + _DOCUMENT_ID + value[1:] if attr == "href" else None
        try:
            scheme = urlsplit(value).scheme.lower()
        except ValueError:
            return None
        if scheme:
            if scheme in {"http", "https"} or (scheme == "mailto" and attr == "href"):
                return value
            if attr == "src" and re.match(r"data:image/(?:png|jpeg|gif|webp);base64,", value, re.I):
                return value
            return None
        target = _store_url(value, source)
        if not target:
            return None
        if attr == "href":
            return _browse_url(*target, markdown_anchor=True)
        path, query, fragment = target
        return urlunsplit(("", "", "/ui/raw/" + quote(path, safe="/"), query, fragment))

    cleaned = nh3.clean(
        markup,
        tags=_MARKDOWN_TAGS,
        attributes=attributes,
        attribute_filter=allow_attr,
        clean_content_tags={
            "script",
            "style",
            "iframe",
            "object",
            "embed",
            "form",
            "svg",
            "math",
            "template",
            "textarea",
            "noscript",
            "xmp",
            "plaintext",
            "title",
        },
        url_schemes={"http", "https", "mailto", "data"},
        id_prefix=_DOCUMENT_ID,
        filter_style_properties={"text-align"},
    )
    if not slots:
        return cleaned
    # Restore DOM elements, never marker text inside an authored attribute or code sample.
    tree = BeautifulSoup(cleaned, "html.parser")
    for marker in tree.select("div[data-stash-slot]"):
        replacement = slots.pop(marker.get("data-stash-slot"), None)
        if replacement is not None:
            marker.replace_with(BeautifulSoup(replacement, "html.parser"))
    return str(tree)


class _FrameAssets:
    """Inline only recognized, bounded, root-confined files. The frame has no network access."""

    def __init__(self, filesystem: FileSystem):
        self.filesystem = filesystem
        self.remaining = _MAX_ASSET_BYTES

    def read(self, path: str) -> bytes | None:
        try:
            full = self.filesystem._resolve_path(path)
            relative = full.relative_to(self.filesystem.content_dir)
            if not self.filesystem._matches_patterns(path):
                return None
            if any(part.startswith(".") for part in relative.parts):
                return None
            if not self.filesystem._matches_patterns(relative.as_posix()) or not full.is_file():
                return None
            # A file named like an image must not inline the bytes of a differently
            # typed document reached through a symlink.
            suffix = PurePosixPath(path).suffix.lower()
            canonical = relative.suffix.lower()
            if canonical != suffix and {canonical, suffix} != {".jpg", ".jpeg"}:
                return None
            if full.stat().st_size > self.remaining:
                return None
            with full.open("rb") as stream:
                data = stream.read(self.remaining + 1)
        except (OSError, InvalidPathError, ValueError):
            return None
        if len(data) > self.remaining:
            return None
        self.remaining -= len(data)
        return data

    def uri(self, value: str, source: str | None) -> str | None:
        if value.lower().startswith("data:") or value.startswith("#"):
            return value
        target = _store_url(value, source)
        if not target:
            return None
        path, _, fragment = target
        mime = _PREVIEW_ASSET_TYPES.get(PurePosixPath(path).suffix.lower())
        if not mime:
            return None
        data = self.read(path)
        if data is None:
            return None
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        return uri + "#" + fragment if fragment else uri

    def css(self, css: str, source: str | None) -> str:
        def rewrite(tokens):
            for token in tokens:
                if token.type == "url":
                    uri = self.uri(token.value, source) or ""
                    token.representation = (
                        'url("' + tinycss2.serializer.serialize_string_value(uri) + '")'
                    )
                elif token.type == "function":
                    args = [
                        arg for arg in token.arguments if arg.type not in {"whitespace", "comment"}
                    ]
                    if token.lower_name == "url" and len(args) == 1 and args[0].type == "string":
                        uri = self.uri(args[0].value, source) or ""
                        args[0].representation = (
                            '"' + tinycss2.serializer.serialize_string_value(uri) + '"'
                        )
                    else:
                        rewrite(token.arguments)
                elif hasattr(token, "content"):
                    rewrite(token.content)

        tokens = tinycss2.parse_component_value_list(css)
        rewrite(tokens)
        return tinycss2.serialize(tokens)


# Only the static fragment helper receives the nonce in its script policy. The
# host treats every message as untrusted, including messages from standalone JS.
_FRAME_HELPER = """
const send=(type, value)=>parent.postMessage({stashPreview:KEY,type,value}, '*');
function resize(){send('height', Math.ceil(document.body.getBoundingClientRect().height)+16);}
addEventListener('load',resize);
if(window.ResizeObserver)new ResizeObserver(resize).observe(document.body);
document.addEventListener('click',event=>{
 const a=event.target.closest('a[data-stash-link]');
 if(a && event.isTrusted){event.preventDefault();send('link',Number(a.dataset.stashLink));}
});
"""


def html_preview(
    raw: str,
    source: str,
    filesystem: FileSystem,
    selector: str | None = None,
    *,
    standalone: bool = False,
) -> str:
    """Build a sandboxed mockup with styles and assets rooted at its source document."""
    soup = BeautifulSoup(raw, "html.parser")
    selected = soup.select(selector) if selector else None
    if selector and not selected:
        raise ValueError(f"no elements in '{source}' matched selector '{selector}'")
    asset_base = source
    base = soup.find("base", href=True)
    if base:
        resolved = _store_url(base["href"], source, base=True)
        asset_base = resolved[0] if resolved else None
    assets = _FrameAssets(filesystem)
    styles = []
    for element in soup.find_all(["style", "link"]):
        if element.name == "style":
            styles.append(assets.css(element.get_text(), asset_base))
        elif "stylesheet" in element.get("rel", ()):
            target = _store_url(element.get("href", ""), asset_base)
            if target and PurePosixPath(target[0]).suffix.lower() == ".css":
                css = assets.read(target[0])
                if css is not None:
                    styles.append(assets.css(css.decode("utf-8", errors="replace"), target[0]))
        element.decompose()
    for element in soup.find_all(["base", "meta", "iframe", "frame", "object", "embed"]):
        element.decompose()
    for script in soup.find_all("script"):
        if not standalone or script.has_attr("src"):
            script.decompose()

    # Keep body attributes and any head scripts in standalone mode. Fragments
    # inherit the original body styles when the source has a body element.
    if selected is not None:
        markup = "".join(str(node) for node in selected if node.name is not None)
    elif standalone:
        markup = str(soup)
    else:
        markup = str(soup.body or soup)
    fragment = BeautifulSoup(markup, "html.parser")
    links = []
    for element in fragment.find_all(True):
        if element.name == "script":
            continue
        for attr in list(element.attrs):
            if attr.startswith("data-stash-") or (not standalone and attr.startswith("on")):
                del element[attr]
        if element.has_attr("style"):
            element["style"] = assets.css(element["style"], asset_base)
        if element.name in {"img", "video", "audio", "source", "track", "input"}:
            if element.has_attr("srcset"):
                rewritten = _srcset(element["srcset"], lambda url: assets.uri(url, asset_base))
                if rewritten:
                    element["srcset"] = rewritten
                else:
                    del element["srcset"]
            for attr in ("src", "poster"):
                if element.has_attr(attr):
                    uri = assets.uri(element[attr], asset_base)
                    if uri:
                        element[attr] = uri
                    else:
                        del element[attr]
        if element.name == "a" and element.has_attr("href"):
            href = element["href"]
            element.attrs.pop("target", None)
            if href.startswith("#"):
                continue
            target = _store_url(href, asset_base)
            if target:
                url = _browse_url(*target, markdown_anchor=True)
                element["data-stash-link"] = str(len(links))
                links.append(url)
            element["href"] = "#"

    key = secrets.token_urlsafe(24)
    script_policy = "'unsafe-inline'" if standalone else f"'nonce-{key}'"
    policy = (
        f"default-src 'none'; script-src {script_policy}; style-src 'unsafe-inline'; "
        "img-src data:; media-src data:; font-src data:; connect-src 'none'; "
        "form-action 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'"
    )
    # Assemble a valid document even when the input was only a fragment. Put
    # the CSP before every authored token. Preserve standalone head scripts,
    # body handlers and CSS selectors that depend on body or html attributes.
    shell = BeautifulSoup("<html><head></head><body></body></html>", "html.parser")
    charset = shell.new_tag("meta", charset="utf-8")
    csp = shell.new_tag("meta", attrs={"http-equiv": "Content-Security-Policy", "content": policy})
    shell.head.extend([charset, csp])
    if styles:
        style = shell.new_tag("style")
        style.string = "\n".join(styles)
        shell.head.append(style)
    if fragment.html:
        for attribute in ("class", "dir", "lang", "style"):
            if attribute in fragment.html.attrs:
                shell.html[attribute] = fragment.html[attribute]
        fragment.html.unwrap()
    if fragment.head:
        shell.head.extend(list(fragment.head.contents))
        fragment.head.extract()
    if fragment.body:
        shell.body.attrs.update(fragment.body.attrs)
        fragment.body.unwrap()
    for node in list(fragment.contents):
        if not isinstance(node, Doctype):
            shell.body.append(node)
    helper = shell.new_tag("script", nonce=key)
    helper.string = _FRAME_HELPER.replace("KEY", json.dumps(key))
    shell.body.append(helper)
    doc = "<!doctype html>\n" + str(shell)
    kind = "standalone" if standalone else "fragment"
    frame_class = "viewer-html-frame" if standalone else "embedded-html"
    return (
        f'<div class="{frame_class}"><iframe sandbox="allow-scripts" referrerpolicy="no-referrer" '
        f'title="{html.escape(source)}" data-stash-preview="{key}" data-preview-kind="{kind}" '
        f'data-preview-links="{html.escape(json.dumps(links))}" '
        f'srcdoc="{html.escape(doc)}"></iframe>'
        '<a class="preview-open-link" hidden>Open linked document</a></div>'
    )
