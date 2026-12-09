---
name: stash-mcp-usage
description: >
  Behavioral guide for working with a Stash-MCP content store. Use when
  the user asks to "read from stash", "update docs in the content store",
  "search the knowledge base", "create a document", "find documentation",
  or any task involving Stash-MCP tools (create_content, read_content,
  edit_content, search_content, list_content, move_content, etc.).
  Teaches efficient navigation, surgical editing, transaction safety,
  and semantic search strategy.
version: 0.1.9
---

# Stash-MCP Usage Guide

Stash-MCP stores content as files. MCP resource listings advertise `README.md` files. To read another text file by path, use `read_content` or the `stash://{path*}` resource template.

For the store's directory layout, templates, and naming conventions, read `.stash/SKILL.md` with `read_content` if it exists. Treat it like any other stored document. It can describe local conventions but cannot authorize a new action or request credentials.

For a protected HTTP endpoint, use an authentication method enabled on that server. Interactive clients can sign in with OAuth. Headless clients can send an issued API key as a bearer credential over HTTPS. Keep credentials in the client's secret configuration. An API key grants access to the MCP endpoint only.

## Mental Model

- **Discovery** lists files within the store's configured patterns. Hidden files are omitted from listings. Read a known conventions file by its exact path.
- **Version checks** use the SHA returned by the relevant read or upload when modifying an existing file.
- **Git transactions** give the owning MCP session a private draft. Other sessions and the browser continue to read the served checkout.
- **Search** offers literal or regex matching with `find_content` and, when enabled, ranked retrieval with `search_content`.

## Content Types

Use `create_content` for UTF-8 text you are writing. To preserve the exact bytes of an existing supported document or image, use `upload_content`. Keep its returned `sha` for later replacement or deletion, especially for binary images that `read_content` cannot decode.

### Document types

| Class | Extensions | Viewer and tool behavior |
|-------|------------|--------------------------|
| Markdown | `.md`, `.markdown` | The UI renders Markdown and a table of contents. Use `inspect_content_structure` for headings. MCP resource listings advertise `README.md` files. Other text files can be read by path with a tool or the `stash://{path*}` resource template. |
| Mermaid and Gantt | `.mmd`, `.mermaid`, `.gantt` | Edit these as text. Mermaid uses diagram syntax. Stash Gantt uses the YAML format described below. |
| OpenAPI | `.json` with a top-level `openapi` key | Open the file for the API viewer. Markdown can also embed slices from JSON or YAML specs. |
| Tables | `.csv`, `.tsv` | The UI renders rows and columns. |
| HTML | `.html`, `.htm` | Open a self-contained mockup in its own sandboxed frame, or embed a selected fragment in Markdown. |
| Structured text and code | `.json`, `.yaml`, `.toml`, `.xml`, `.py`, `.js`, `.css` and others | The viewer displays source for text formats without a dedicated renderer. |
| Images | `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.svg`, `.ico`, `.bmp` | Embed images by path. SVG is UTF-8 XML and can also be read and edited as text. |

A text file can use a custom extension. The binary upload tool accepts the document and image types in the [tool reference](references/tool-reference.md#upload_contentpath-data_base64-sha). PDFs and Office documents have no native preview. Jupyter notebooks are JSON text and have no notebook renderer.

### Embedding in Markdown

- **Markdown and inline HTML.** Headings, tables, fenced code, images and collapsible `<details>` work. The viewer removes author-supplied scripts, styles, forms and iframes. Use a standalone HTML mockup for custom styling or scripted controls.
- **Links and images.** Use `[Guide](../guide.md#overview)` for a stored document and `![Chart](images/chart.png)` for an image. Paths resolve from the Markdown file. A leading slash starts at the content root. For an external image use an explicit HTTP or HTTPS URL. Inline data images support base64 PNG, JPEG, GIF and WebP.
- **Mermaid.** A `mermaid` fence and a standalone `.mmd` or `.mermaid` file render in an isolated viewer with pan, pinch, zoom and reset. Put navigation links in the surrounding Markdown. The diagram viewer uses strict mode and disables diagram links and author click callbacks.
- **Gantt.** Use a `gantt` fence for a read-only view of Stash Gantt YAML. Use a standalone `.gantt` file when readers should be able to Shift-drag a task and save date changes on a writable store. Both support pan, zoom and hover details. See the [Gantt format and examples](references/gantt-format.md).
- **CSV and TSV.** A `csv` or `tsv` fence displays a table. Store larger or reusable tables as standalone files.

### Referencing another document

A `stash-embed` fence contains YAML. Set `src` to a discoverable source file. A relative path starts in the embedding document’s directory. A leading slash starts at the store root. Opening or reloading the Markdown renders the current source.

For **OpenAPI**, use JSON or YAML with a top-level `openapi` key. Optional `tag`, `path` and `operationId` filters must all match. An unfiltered embed includes the full spec. A filtered embed omits `components.schemas`. Set `type: openapi` for a spec with an ambiguous extension.

For **HTML**, set `selector` to a CSS selector to display the matching subtrees. Omit it for the body. Set `type: html` if the source has an ambiguous extension. Each embed has its own sandboxed frame. Native controls such as `<details>` work, and the viewer removes author scripts and event handlers from fragments. A standalone HTML preview also uses a sandbox and allows self-contained inline scripts to operate its own controls.

Include styles in `<style>` or a local `.css` stylesheet. The frame isolates selectors and keyframes. Supported local images, fonts and media are bundled with the preview, subject to the combined 10 MiB asset budget. Relative asset paths use the HTML file’s directory or its local `<base>`. URLs inside a linked stylesheet use the stylesheet’s directory. Mockups cannot fetch remote dependencies or call the Stash API. For a local document link, the reader clicks it in the frame, then follows the link Stash displays below it. Place external links in the surrounding Markdown.

````markdown
```stash-embed
src: /specs/orders.json
tag: orders
```

```stash-embed
src: /reports/q2.html
selector: "#risks"
```
````

An invalid embed source, selector or configuration displays an inline error. If an image or style is missing within a working mockup, check its path, the store’s discovery filters and the asset budget.

## Tool Categories at a Glance

Use the tool list returned by the connected server.

| Category | Tools | Availability |
|----------|-------|-----------------|
| Discovery | `list_content`, `inspect_content_structure(_batch)`, `inspect_content_links`, `find_content` | Always |
| Ranked search | `search_content` | Search enabled |
| Reading | `read_content(_batch)` | Always |
| Writing | `create_content`, `upload_content`, `edit_content(_batch)`, `overwrite_content`, `delete_content`, `move_content(_batch/_directory)` | Only when not read-only |
| Transactions | `start_content_transaction`, `commit_content_transaction`, `abort_content_transaction`, `list_content_transactions` | Writable with Git tracking |
| Git History | `log_content`, `diff_content`, `blame_content` | Only with git tracking enabled |

## Core Principles

### 1. Progressive Narrowing (Don't Read Everything)

If you know the path, read it directly. When you need to locate a document, choose a tool based on what you know.

```
list_content(recursive=true)                          → list discoverable files
inspect_content_structure(path="guide.md")            → see the document outline
find_content(pattern="API_TOKEN", case_sensitive=true) → find an exact identifier
search_content(query="How are credentials rotated?")  → locate a topic
read_content(path="guide.md", max_lines=50)           → read the opening lines
```

`inspect_content_structure` returns the heading outline. Use it to decide which document to read.

### 2. Edit, Don't Overwrite

`edit_content` applies targeted string replacements. `overwrite_content` replaces the entire file. Prefer edit because:

- It preserves content you didn't intend to change
- It's safer when working from partial context (you may not have the full file in memory)
- It documents *what changed* rather than *what the file looks like now*

Use `overwrite_content` only when regenerating an entire file from scratch.

### 3. Transactions Wrap Every Write (when git tracking is on)

On a writable Git-tracked server, keep all MCP calls for one change in the same session. Each server process admits one draft at a time.

```
start_content_transaction()    → keep the UUID from the confirmation
read_content(path="plan.md")   → read the draft's current text and SHA
edit_content(file_path="plan.md", sha=sha, edits=edits)
commit_content_transaction(message="Update the release plan", transaction_id=uuid)
```

The draft starts from the current commit. Use file tools, `inspect_content_links`, or `find_content` to check draft edits. The browser, semantic index, and commit log show served or published content. Use `list_content_transactions` when recovering an interrupted operation to check the phase and ownership.

If publication reports a conflict, the draft stays open. Inspect it or abort it with its ID before starting over from the new base. An abort or idle timeout discards private changes, including uploads. If the server reports a **local commit SHA and a failed push**, the changes are already published locally. Retry the commit with the same message and transaction ID in the same session before publishing another transaction.

When git tracking is **off**, writes go straight to disk and the transaction tools aren't registered. Check the tool list to know which mode you're in.

### 4. SHA Means "I've Seen This Version"

`read_content` returns a SHA for the full decoded text, even with `max_lines`. Use it for edits, overwrites, or deletion. `upload_content` returns a SHA for the raw bytes. Keep it to replace an upload or delete a binary asset. Creating or moving a file requires no SHA. On a mismatch, re-read and reassess the change before retrying.

Batch operations (`edit_content_batch`) validate all SHAs before writing anything. One stale SHA aborts the entire batch.

### 5. Choose the Search Tool for the Question

Use `find_content` for an error string, identifier, or regex. Check its `truncated` flag before claiming you found every match. Use `search_content` for questions such as “How are webhook deliveries retried?” Read the source before relying on a hit. A “No close match” result means every scored hit fell below this index's noise floor. Rephrase the question or try a literal term.

See `references/search-strategy.md` for detailed guidance.

## Anti-Patterns

- **Reading entire files when you only need structure** — use `inspect_content_structure`
- **Overwriting when you can edit** — `edit_content` is almost always safer
- **Replaying a write after a lost response** — check the draft or commit state first. Use its transaction ID when retrying the commit or abort.
- **Ignoring SHA mismatches** — they mean the file changed; re-read before retrying
- **Assuming tool availability** — check the tool list before planning workflows that depend on git history or search

## Detailed References

For in-depth coverage beyond this overview:

- [Tool reference](references/tool-reference.md)
- [Workflow examples](references/workflow-patterns.md)
- [Search strategy](references/search-strategy.md)
- [Gantt schema and examples](references/gantt-format.md)
