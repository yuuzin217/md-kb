---
name: md-kb
description: Index Markdown into SQLite (FTS5 trigram) for search-then-get agent workflows (daily logs or generic folders).
---

# md-kb

Index Markdown folders into a SQLite FTS5 (trigram) knowledge base for agent workflows: **search** for light snippets, then **get** one section body.

## Tool

`md-kb` (or `python3 md_kb.py` from a checkout). Stdlib only; requires Python 3.11+ and SQLite FTS5 with trigram.

## Workflow

1. Pick profile: **`daily`** (`YYYY-MM-DD.md` in one folder); **`generic`** (recursive `.md`); **`claude-memory`**; **`agent-docs`** (rules/docs `.md`/`.mdc`). Multi-source: JSON config + `build --config` / `sync --config`.
2. **`build`** — full atomic rebuild; **`sync`** — incremental update after the first index. Source trees are read-only. DB path is replaced or updated atomically where applicable.
3. **`stats`** — file/section counts, date range (daily), frontmatter keys (generic).
4. Answer questions: **`search`** → pick `id` → **`get`**. Use **`sql`** for aggregates; typical columns are **`docs`**: `id`, `path`, `title`, `date`, `meta` and **`sections`**: `id`, `doc_id`, `title`, `start_line`, `end_line`, `body` (plus `json_extract(meta, '$.key')` on `docs`).
5. After Markdown changes, run **`sync`** (or **`build`** for a full rebuild).

## Commands

```bash
md-kb build <src> <db> --profile daily|generic|claude-memory|agent-docs [--json]
md-kb sync <src> <db> --profile ... [--checksum] [--json]
md-kb build --config md-kb.json
md-kb sync --config md-kb.json [--source NAME] [--checksum]
md-kb stats <db> [--json]
md-kb search <db> <terms...> [--limit N] [--sort rank|date] [--raw] [--json]
md-kb get <db> <section_id> [--json]
md-kb sql <db> "<SELECT ...>" [--json]
```

- Default search: whitespace-split terms, each as a phrase, **AND** combined. Use **`--raw`** for FTS5 syntax (e.g. `OR`).
- If any default (non-**`--raw`**) term has length ≤2, search uses SQL `LIKE` with ESCAPE on section title/body instead of FTS5 (trigram cannot index very short tokens reliably).
- Terms starting with **`-`** must appear after **`--`** (e.g. `search <db> -- -tag`).
- Not found: search returns `[]`; get returns error exit 1 on CLI / `None` in library.

## Notes

- Section breaks: lines starting with `## ` outside fenced code blocks. Preamble before the first `## ` is stored with an empty section title (shown as `(preamble)`).
- Line numbers in results are **original file** lines (frontmatter included).
- Schema version: `PRAGMA user_version = 1`; mismatch → rebuild.