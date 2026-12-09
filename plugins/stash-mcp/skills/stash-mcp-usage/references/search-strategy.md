# Search Strategy

| What you need | Tool | Example |
|---|---|---|
| Where the store explains a concept | `search_content` (when enabled) | `search_content(query="How are failed webhook deliveries retried?", file_types=".md")` |
| Lines containing a symbol, setting, label, or error message | `find_content` | `find_content(pattern="STASH_PORT", case_sensitive=true, context_lines=2)` |
| Which documents link to a known path | `inspect_content_links` | `inspect_content_links(path="specs/api.json")` |
| Which files exist or where a heading appears | `list_content`, `inspect_content_structure` | `list_content(path="docs", recursive=true)` |

## Search by meaning

Ask a focused question using terms a reader might use. The server ranks chunks of published text. Depending on configuration, keyword matching, heading context, diversification and reranking can also affect their order. `max_results` defaults to 5. Use a comma-separated `file_types` filter such as `".md,.py"` when the question concerns particular formats.

Each hit gives a path, a snippet and the query-to-chunk similarity when available. Use the server's **below noise floor** label to judge the similarity against unrelated queries on this index. **No close match** means none of the available similarities cleared that floor. If the similarity is unknown or the server has no calibrated floor, check the source directly. The same numeric similarity can indicate different levels of relevance on different models.

If a question has several parts, search for each separately. For example, ask about retry timing, then about delivery failure alerts. If the results are weak, try terminology from a promising document or use a known phrase with `find_content`. Confirm the answer in context with `read_content`. For a long Markdown document, `inspect_content_structure` gives heading line numbers. The `max_lines` argument to `read_content` returns a prefix, so omit it to read through a later section.

## Find literal matches

`find_content` works even when semantic search is disabled. It scans discoverable UTF-8 files with recognized text extensions, one line at a time. A literal substring matches case-insensitively by default. Set `case_sensitive=true` when case matters, or `is_regex=true` for a Python regular expression.

```text
find_content(pattern="retry_count", path_prefix="src/", file_types=".py", context_lines=2)
```

Each hit includes the file path, one-based line number, matching line and requested context (up to 10 lines on either side). The default cap is 50 matching lines. When `truncated` is true, narrow by directory or file type, or increase `max_results` within the server's configured ceiling. `files_scanned` counts files actually read before the scan stopped. A missing match only describes the files and lines covered by that call.

## Private drafts and published content

In a Git transaction, use `find_content`, `list_content`, `inspect_content_links` and `read_content` in the owning MCP session to check draft edits. Other sessions see the published checkout. `search_content` uses the published index even for the draft owner, and indexing can lag publication. For an immediate check after publishing, use `find_content` or read the known path directly.
