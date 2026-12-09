# Tool Reference

Behavioral guide for every Stash-MCP tool, organized by category. This supplements tool descriptions (which explain *what*) with guidance on *when* and *how*.

## Discovery & Navigation

### list_content(path?, recursive?)

Use a shallow listing to see the immediate names in a directory. Join each name to `path` to get a content-root-relative path. With `recursive=true`, the result contains full relative **file** paths, one per line. Discovery skips hidden entries and applies the server's include patterns. A known content path excluded by a discovery pattern can still be read directly.

### inspect_content_structure(path) / inspect_content_structure_batch(paths[])

Get the nested heading outline of a `.md` or `.markdown` file. Each section has a heading, level, one-based line number and children. The batch accepts 1–10 distinct paths. Use it after listing candidate documents to identify which files to read.

### find_content(pattern, is_regex?, case_sensitive?, max_results?, file_types?, path_prefix?, context_lines?)

Find matching lines in discoverable UTF-8 files with recognized text extensions. Use it for identifiers, error messages and references written in prose or code. It works without a semantic index and sees the owning session's private draft.

- Use `pattern` for a literal substring. Matching is case-insensitive by default. Set `is_regex=true` for a Python regular expression.
- Limit the scan with `path_prefix="docs/"` or an exact file path and with a comma-separated extension filter such as `file_types=".md,.html"`.
- Each match includes `file_path`, `line_number`, `line`, `context_before` and `context_after`. Set `context_lines` to 0–10. Check `truncated` before treating the result as complete. At the default cap of 50 matching lines, split the search by directory or increase `max_results` within the server's ceiling.

### inspect_content_links(path)

Before moving or deleting a file, record its `incoming` references and review its `outgoing` targets. Incoming entries give the referring document's path, title and kind (`link` or `embed`). Outgoing entries give the target's path, kind and `exists`. A missing file can still have incoming references. An existing image or other filtered asset can be checked by its known path.

The graph scans discoverable Markdown (`.md`, `.markdown`) and HTML (`.htm`, `.html`) documents up to 2,000,000 bytes. It resolves internal Markdown links and images, supported HTML attributes, and `stash-embed` sources. For plain-text mentions, CSS URLs, `srcset` or `poster`, use `find_content` and inspect the matches. A known source excluded from discovery needs a direct read.

Each direction shows up to 200 entries. Compare `incoming_count` and `outgoing_count` with the lists when `truncated` is true. `unscanned_files` names up to 50 documents whose references could not be read. `unscanned_count` gives the full count. Link inspection uses the private draft for its owner and published files for other sessions.

### search_content(query, max_results?, file_types?)

Search published content by meaning when the server offers this tool. A focused question returns ranked snippets, paths and available query similarity. `max_results` defaults to 5, and `file_types` accepts comma-separated extensions such as `".md,.py"`. A `No close match` result means the measured similarities fall below the server's noise floor. Inspect the source before relying on a snippet. To check unpublished edits in your own draft, use `find_content` or `read_content`. [Search strategy](search-strategy.md)

## Reading

### read_content(path, max_lines?) / read_content_batch(paths[], max_lines?)

Read a UTF-8 file and get `content`, `sha`, `truncated` and `total_lines`. The SHA-256 identifies the **full decoded text**, even when `max_lines` restricts the return to its first N lines. For content beyond that prefix, read the full file or use `find_content` with a distinctive phrase and surrounding lines. Batch reads accept 1–10 distinct paths. Check each result's `error` field for path failures.

Use the current text `sha` for `edit_content`, `overwrite_content` or `delete_content`. If the server reports a mismatch, read again and reapply the intended change against the current content. Reading from the owning session returns its private draft when a transaction is open.

## Writing

Write tools are available on writable servers. If transaction tools are registered, perform writes in the session that owns the draft. Other sessions see the changes after publication.

### create_content(path, content)

Create a new text file, including any missing parent directories. If the path already exists, use `edit_content` or `overwrite_content` with its current text SHA.

### upload_content(path, data_base64, sha?)

Store the decoded bytes of an existing document or image. Supply standard or URL-safe base64, optionally with a base64 data-URL prefix. The tool checks an allowlisted extension and UTF-8 text without NUL bytes or a recognized raster image signature. Formats include Markdown, HTML, JSON, YAML, CSV, SVG, PNG, JPEG, GIF, WebP, BMP and ICO. The default decoded limit is 10 MiB (`STASH_MAX_UPLOAD_BYTES`).

Omit `sha` to create a new file. To replace one, supply the SHA-256 of its current **raw bytes**. Save the returned `sha` along with `path`, `created`, `size_bytes` and `mime_type`. An uploaded text file with CRLF endings can have a different `read_content` hash. For binary assets, keep the raw hash to authorize replacement or deletion.

### edit_content(file_path, sha, edits[]) / edit_content_batch(edit_operations[])

Use targeted string replacements for changes to part of a file. Each edit has a nonempty `old_string` and a `new_string`. The old text must occur exactly once unless `replace_all=true`. Edits apply in order, so each sees the changes made by earlier edits. On success use `new_sha` for the next edit.

The batch accepts up to 10 distinct files. Each item has `file_path`, `sha` and `edits`. All SHAs and replacements are validated before any file is written. An I/O failure during the subsequent writes can leave earlier files changed. Inspect the affected paths before retrying, especially when writing directly without transactions.

### overwrite_content(path, content, sha)

Replace the complete text of an existing file using its current text SHA. Use this for a full regeneration when you have the complete replacement. For a change to one section, `edit_content` keeps the rest of the file intact.

### delete_content(path, sha)

Delete the file using the current decoded-text SHA or raw-bytes SHA. Use the raw hash for binary files. The confirmation can list documents that still reference the old path and documents the scan skipped. Fix dangling references in the same draft before publishing. The scan limits below also apply to deletes.

### move_content(source_path, dest_path) / move_content_batch(moves[]) / move_content_directory(source_path, dest_path)

Move a file, up to 10 files, or an entire directory tree to unused destination paths. Each batch item has `source_path` and `dest_path`. Sources and destinations must be distinct, and a path cannot be both. The batch checks paths before moving files in sequence. If an operation fails during execution, inspect the paths before retrying. A directory move carries its entire subtree, including assets excluded by discovery patterns. Its `files_moved` count covers discovered files.

The move keeps link text as written. The single-file confirmation describes detected broken links. Batch and directory results include `link_check` and, when available, `broken_links`. Each entry gives the linking document's current path (`file`), its original target (`old_target`) and the intended destination (`new_target`). If only the linking document moved, the two target fields can be equal.

**Using the report**

- Before moving, record incoming links to important files and the outgoing links of documents that will move. For directory moves with discovery filters, include known assets such as images. The current report can flag a working relative link to an asset moved with its document, or miss a broken reference from outside that directory. Verify a reported link in its source before rewriting it.
- A `complete` check finished scanning its supported sources. A `partial` check lists skipped documents in `unscanned_files`. An `unavailable` check omits `broken_links`. The single-file tools describe skipped or unavailable checks in their confirmation text. A move or delete can succeed with either limitation.
- The structured report returns at most 50 broken links and 50 skipped paths. Check `broken_links_total` and `unscanned_files_total` when present. After the move, inspect **old target paths** for dangling incoming links and inspect the moved documents' outgoing links from their **new source paths**.
- To investigate omitted references, search for the old basename with `find_content(pattern="api.json")`, then read each match in its source context. For directory moves, search for the old directory name too. Follow up on `truncated`, duplicate basenames and skipped documents. A known filtered source may need a direct read. Report any files that remain unreadable.

## Transactions

On a writable Git-tracked server, every MCP content write belongs to the calling session’s private draft. With Git tracking disabled, writable tools change the live files directly. Read-only servers omit the write and transaction tools.

### list_content_transactions()

Inspect the current server process when recovering an interrupted workflow or diagnosing a busy writer. An active transaction includes its `transaction_id`, `phase` and `owned_by_current_session`. Only the owning MCP session can edit, commit or abort its draft.

### start_content_transaction()

Open a private checkout of the current local Git commit. Save the UUID from the `Transaction started: …` confirmation and keep using the same MCP session. Each server process admits one draft. A competing start on that process waits up to the configured lock wait. Idle drafts expire automatically.

The owner's file reads, listings, literal searches and link inspections use the draft. Read text inside the draft to obtain its current full-file SHA for editing or overwriting. Other sessions, REST and the UI continue to see the live checkout. Semantic search uses the published index. Other processes and live HTTP writes can change the checkout while a draft is open.

### commit_content_transaction(message, author?, transaction_id?)

Pass a descriptive `message` and the saved `transaction_id`. The optional `author` takes the form `Name <email>`. A successful publication puts the changes in one local Git commit. An unchanged draft returns its existing base commit. With Git sync enabled, Stash then attempts to push the resulting SHA.

- **“The private draft is still open.”** Inspect the draft before retrying. If its base commit or live branch has changed, save the intended edits, abort this draft, then start from the new base and reapply them using fresh file SHAs.
- **“Published commit … locally. Push failed.”** The changes are already published locally. Retry the commit from the same MCP session with the original ID and message before starting another transaction. This retries the push of that SHA.
- **Response lost.** Retry the same commit with its ID in the original session. Retry receipts are held in server memory. If the server restarted or the receipt is unavailable, check published history before applying the edits again.

### abort_content_transaction(transaction_id?)

Pass the saved ID to discard the open private draft and release its slot. This also discards new files and renames inside the draft. An idle timeout has the same effect. A locally published commit is already part of Git history.

## Git History

Git-tracked servers expose these tools in writable and read-only modes.

### log_content(path, max_count?)

List published commits that touched `path`, most recent first. The default limit is 20. Use this to find a recorded change even while editing a private draft.

### diff_content(path, ref?)

Compare the current working file with a commit reference. The default `HEAD~1` requires a parent commit. Pass `ref="HEAD"` to inspect pending edits against the current working checkout’s HEAD. For the draft owner this uses the private checkout. Choose a commit SHA available in that checkout when a tag or branch name does not resolve. After a failed publication attempt, compare against the original base SHA if known, as the private HEAD may have advanced.

### blame_content(path, start_line?, end_line?)

Show line-level authorship in the current working file. The owner sees the draft, so its output can include unpublished edits. Supply both 1-based line numbers for an inclusive range. Omit both for the whole file.
