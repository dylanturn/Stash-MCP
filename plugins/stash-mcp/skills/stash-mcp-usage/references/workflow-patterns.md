# Workflow Patterns

Complete choreography patterns for common Stash-MCP operations. Each pattern explains the sequence, the rationale, and what to watch for.

## Pattern: Content Discovery (Progressive Narrowing)

**When:** Starting work, exploring unfamiliar content, answering "what's in here?"

```
list_content(recursive=true)
  → map the full directory tree
  → identify candidate files by path and name

inspect_content_structure_batch(paths=candidate_markdown_paths)
  → understand document organization without reading content
  → decide which documents and sections are relevant

search_content(query="How does the release approval process work?")
  → find specific content by meaning
  → use the server's noise-floor labels and read the most relevant sources

read_content(path=document_path, max_lines=50)
  → sample the most promising files before full reads

read_content(path=document_path)
  → read only what you actually need
```

**Why this order:** Each step narrows scope before the next. An agent that skips to `read_content` on multiple files burns through context budget reading content that may be irrelevant. Progressive narrowing keeps context lean.

**Watch for:** Large stores with hundreds of files — use `search_content` early to cut through the noise rather than inspecting every file's structure.

## Pattern: Surgical Edit

**When:** Modifying part of an existing document. On a writable Git-tracked server, open or resume your own draft first. Keep the same MCP session for these calls.

```
read_content(path="docs/releases.md")
  → keep the returned sha and check the text to replace

edit_content(file_path="docs/releases.md", sha=current_sha, edits=[
  {"old_string": "Release on Monday", "new_string": "Release on Tuesday"}
])
  → keep new_sha for a follow-up edit to this file
```

Each `old_string` must match exactly once unless `replace_all` is true. Edits run in order. On a SHA mismatch, re-read the file in the same view and reassess the replacement. Commit the completed draft as shown below.

## Pattern: Transactional Write

**When:** The server offers `start_content_transaction` and the task changes content. Read-only servers omit content writes. On writable servers without transaction tools, apply the edit directly.

```
start_content_transaction()
  → save the UUID from the confirmation as transaction_id

read_content(path="docs/releases.md")
  → use the draft’s current sha when editing an existing text file

edit_content(file_path="docs/releases.md", sha=current_sha, edits=[
  {"old_string": "Release on Monday", "new_string": "Release on Tuesday"}
])

commit_content_transaction(message="Move the weekly release to Tuesday", transaction_id=transaction_id)
```

- If you are resuming an interrupted workflow, `list_content_transactions()` reports the current server process’s active draft and whether this session owns it. A competing start waits up to the configured lock wait. Other sessions can keep reading live content. Idle drafts expire.
- The owner can review draft files, links and literal search results before publication. Semantic search and Git log use published content.
- If a commit fails with the draft still open, inspect it. If the live branch or its HEAD changed, preserve your intended edits, call `abort_content_transaction(transaction_id=transaction_id)`, then open a fresh draft and reapply them against new file SHAs.
- If the server reports local publication followed by a push failure, retry the same commit call in the original session before opening another draft. The receipt identifies the already-published Git SHA.

## Pattern: Conflict Resolution via History

**When:** Documents contradict each other. Content seems stale. Need to understand the evolution of a decision.

```
log_content(path=document_path)
  → when was this last changed? by whom?
  → compare modification dates between contradicting documents

diff_content(path=document_path, ref="HEAD~3")
  → compare the current working file with the commit three parents back

blame_content(path=document_path, start_line=10, end_line=18)
  → who wrote this specific section and when?
  → is it from the same era as the rest of the document?
```

Compare the change descriptions with the passages in question. A formatting-only commit can make an older decision look recent. With a draft open, Git log still shows published history, while diff and blame inspect the owner’s working copy.

**Watch for:** Git history tools are only available when git tracking is enabled. Check the tool list before planning a workflow that depends on them.

## Pattern: Safe First Interaction

**When:** First time working with a Stash-MCP content store in a session.

```
read_content(path=".stash/SKILL.md")
  → read local conventions when available

list_content(recursive=true)
  → orient to the content store layout

inspect_content_structure_batch(paths=top_level_markdown_paths)
  → understand document organization at a glance
```

The plugin's session-start hook reminds Claude to read the optional guide. The MCP call reads it. If the file is absent, use the packaged skill and the server's advertised tools.

## Pattern: Template-Based Creation

**When:** Creating a new document that should follow an established format. Omit the start and commit calls when transaction tools are absent on a writable server.

```
start_content_transaction()
  → save the UUID as transaction_id on a writable Git-tracked server

list_content(path="_templates")
  → find available templates (if the store uses a templates directory)

read_content(path="_templates/appropriate-template.md")
  → get the template content + understand required sections

create_content(path="target/path/new-document.md", content=filled_template_content)
commit_content_transaction(message="Create the release checklist from the template", transaction_id=transaction_id)
```

**Why:** Templates enforce consistency across documents. Using the store's own templates (rather than inventing a format) means the new document fits with existing conventions.

**Watch for:** Not all stores use templates. Check `list_content` first. If no `_templates` directory exists, inspect similar existing documents to infer the expected format.

## Pattern: Large-Scale Reorganization

**When:** Moving files and updating references together on a writable Git-tracked server.

```
start_content_transaction()
  → save the UUID as transaction_id

list_content(recursive=true)
  → inspect the draft's current paths

move_content_directory(source_path="old/path", dest_path="new/path")
move_content_batch(moves=[
  {"source_path": "file1.md", "dest_path": "new-location/file1.md"},
  {"source_path": "file2.md", "dest_path": "new-location/file2.md"}
])
  → collect broken_links from both responses

read_content_batch(paths=referring_files)
  → read up to 10 distinct referring files in the draft and collect each file's sha

edit_content_batch(edit_operations=[
  {"file_path": "docs/index.md", "sha": index_sha, "edits": [
    {"old_string": "../file1.md", "new_string": "../new-location/file1.md"},
    {"old_string": "../file2.md", "new_string": "../new-location/file2.md"}
  ]}
])
  → group replacements by file, with up to 10 distinct files per batch

commit_content_transaction(message="Move release documents and update their links", transaction_id=transaction_id)
```

Use each report's `file` to find the referring document, then read the original link spelling and compute its new destination relative to that document. Review the resulting links inside the draft before publishing.

**Watch for:**
- `move_content_directory` requires the destination not to exist
- Moves do not rewrite links. Each move tool reports the links it broke (`broken_links`, or lines in `move_content`'s confirmation) — start by fixing those
- A `complete` link check covers discoverable, supported documents. A directory move can also move files excluded by content patterns, so account for references to those files separately. `partial` names missed documents under `unscanned_files`. For `unavailable`, use `find_content(pattern="file1.md")` to locate mentions in discoverable text and inspect known referring files directly.
- To check what depends on a file before moving or deleting it, call `inspect_content_links(path=document_path)`
- `broken_links` covers markdown/HTML links, images, and `stash-embed` sources; plain-text mentions of a path (prose, code samples, YAML) are not tracked — run `find_content` for the old file name as well when a rename matters
- Large reorganizations deserve a descriptive commit message explaining the rationale
