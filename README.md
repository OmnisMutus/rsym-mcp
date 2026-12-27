# rsym-mcp

**Less context rereading for coding agents — with source-backed memory and visible staleness.**

`rsym-mcp` is an MCP memory server for agents that keep coming back to the same codebase. It reads your files once and keeps two layers:

- **Compact cards** your agent reads first. Each card summarizes one file (or one section of a long file) and keeps constraints **verbatim**: every line labelled `CONSTRAINT:`, plus rules it infers (`Never …`, `Do not …`). If a file has more inferred rules than fit, the card says how many were left out.
- **The original text**, recoverable on demand with a live **SHA-256** check, so the agent can always get back to the exact source.

When a file changes after it was ingested, `rsym_context` re-ingests it before answering. If it can't (the file is gone, unreadable, or over the per-call limit), the answer names the file as **stale** or **missing** instead of silently serving outdated notes.

The product is the Python package in [`rsym-mcp/`](./rsym-mcp/): pure standard library, Python 3.10+, no required dependencies. (The TypeScript server at the repo root is [legacy](#legacy-typescript-server).)

## Quick start with Claude Code

### 1. Install

```bash
pip install rsym-mcp
```

This puts `rsym-mcp` (the server), `rsym-ingest` and `rsym-reminder` on your PATH.

### 2. Connect it to Claude Code

```bash
claude mcp add -s user rsym -- rsym-mcp
```

Or, with no install step at all, let `uvx` fetch and run it:

```bash
claude mcp add -s user rsym -- uvx rsym-mcp
```

Memory lives in one local SQLite file, `~/.rsym/memory.db`. The server, `rsym-ingest` and `rsym-reminder` all use it by default; set `RSYM_DB_PATH` (or pass `--db`) to put it elsewhere.

### 3. Ingest your repository

```bash
rsym-ingest path/to/your-repo --project myrepo
```

```text
Ingested path/to/your-repo as project MYREPO (evidence=source)
  files: 6 read, 0 skipped
  records: 6 new, 0 updated, 0 unchanged, 0 failed
  tokens: ~2,598 raw text vs ~1,109 in cards
  redacted (secrets, emails, phones): 5 in files: docs/INCIDENTS.md, docs/MEETING_NOTES.md
```

(That output is from the bundled [`demo/sample_repo`](./rsym-mcp/demo/sample_repo).) It skips `.git`, `node_modules`, `dist`/`build`, virtualenvs, lockfiles and binary files. Re-run it whenever you like: unchanged files are skipped, changed ones are updated, and `--prune` drops records for files you deleted. Your agent can also ingest by itself with the `rsym_ingest` tool.

### 4. Use it

In a Claude Code session, ask for the brief before diving into files:

> Use `rsym_index` for myrepo, then answer from the cards. Expand only what you need.

The agent reads the brief (one card per file), searches with `rsym_context`, and pulls exact source with `rsym_expand` only for the records it needs.

### 5. Optional: remind the agent every session

Agents forget to check memory. `rsym-reminder` prints a short (under ~250 tokens) note of what memory holds and which files changed since ingest. It is read-only and always exits 0. Add it yourself in `~/.claude/settings.json` (nothing in this package edits your settings):

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "rsym-reminder" }] }
    ]
  }
}
```

### Other MCP clients (Claude Desktop, Cursor, Windsurf)

```json
{
  "mcpServers": {
    "rsym": { "command": "rsym-mcp" }
  }
}
```

If `rsym-mcp` isn't on that client's PATH, use `"command": "python", "args": ["-m", "rsym_mcp"]` with the Python you installed it into.

## Tools

| Tool | What it does |
|---|---|
| `rsym_ingest` | Read a file or folder into memory (one record per file; long files split at headings). Re-runs skip unchanged files. |
| `rsym_index` | The brief for a project or file: every record's card. A `STALE`/`MISSING` line means the source changed or vanished since ingest. |
| `rsym_context` | Search memory, or just one `project`, optionally with other wordings of the question (`also`), and return compact cards within a token budget, plus one-line references to further matches if there is room. Changed source files are re-ingested first; any it could not refresh are named. |
| `rsym_expand` | Recover the exact original text of one record, with live SHA-256 verification. Warns first if the source file changed. |
| `rsym_projects` | List projects with record, file, stale and missing counts. |
| `rsym_store` | Store a note or decision directly (not from a file). |
| `rsym_update_canonical` | Change a record's text; its card is marked `STALE_DRIFT` instead of being silently rewritten. |
| `rsym_reindex` | Re-derive and re-verify a card from its current text, clearing `STALE_DRIFT`. |
| `rsym_usage` | Tokens served vs. raw-equivalent tokens, from the local usage log: an upper bound, and a conservative figure that counts one file per answer. UI panel reads are listed but not counted. |

## What it stores, and what it doesn't

- **Everything stays local.** Records go into one SQLite file on your machine (WAL + FTS5). Nothing is sent anywhere.
- **Secrets and PII are scrubbed by pattern before storage:** private keys, common API token formats (GitHub, GitLab, Slack, AWS, Google, Hugging Face, npm, PyPI, JWTs, `sk-…` keys, Bearer tokens), passwords in URLs, `key=value` and `key: value` secrets, emails, US-format phone numbers (bare 10-digit runs only next to a word like "phone", so timestamps and ids survive) and SSNs — in text, titles, metadata and constraints. **This is regex-based and not a privacy guarantee.** Anything that doesn't match a pattern is stored as-is, so don't point it at data you couldn't otherwise keep locally, and don't treat it as a data-loss-prevention control.
- **Sensitive tiers stay in RAM.** Records tagged `biometric`, `keystroke`, `pointer` or `ephemeral` (or stored with `tier: volatile`) never touch disk.
- **The usage log records counts, not content:** tokens served vs. raw for each read call, with no query text, content or paths. Turn it off with `RSYM_USAGE_LOG=0`.
- **Searching can write.** When `rsym_context` finds a card whose source file changed, it re-reads that file from the path it was ingested from and updates its records (at most 5 files per call). Set `RSYM_AUTO_REFRESH=0` to only flag changed files.
- **The optional HTTP server** (`rsym-mcp --transport http`) binds to `127.0.0.1`, supports Bearer auth via `RSYM_HTTP_TOKEN` (timing-safe comparison), caps request bodies at 1 MiB, and sends CORS headers only for allowlisted origins. It reads and writes the same memory file as the stdio server, so set a token before exposing it beyond your machine.

## Keeping the file small

Every card rewrite leaves pieces of the search index behind. An ingest that changes records merges them once the index has doubled in size since the last merge. To also give the free space back to the disk:

```bash
rsym-mcp --compact            # or --db path/to/memory.db
```

On a 5,000-record memory this took about 5 seconds and shrank the file from 218 MB to 150 MB. Other servers using the file wait while it runs.

Each Claude session starts its own server on the same file. Reads run side by side, but writes take turns, so a long write (a big ingest, or a compaction) makes other servers' writes wait for up to 60 seconds before they give up.

## When not to use it

It isn't always a win. From the package's own measurements ([details](./rsym-mcp/README.md)):

- **Tiny corpora (≲ 1,000 tokens):** card overhead approaches the raw text; just give the agent the files.
- **Static, read-only Q&A on one document with prompt caching:** cached full context can beat it on cost.
- **Tight line-by-line editing loops,** where the agent needs exact text every turn: expanding every time adds round-trips that full context doesn't.

## More

- **Python library, HTTP transport, benchmarks and the 20-turn demo:** [`rsym-mcp/README.md`](./rsym-mcp/README.md)
- **Protocol specification:** [`rsym-mcp/SPEC.md`](./rsym-mcp/SPEC.md)
- **Releasing to PyPI:** [`rsym-mcp/RELEASING.md`](./rsym-mcp/RELEASING.md)
- **Run the checks from source:**

  ```bash
  git clone https://github.com/OmnisMutus/rsym-mcp.git
  cd rsym-mcp/rsym-mcp
  pip install -e .
  python -m unittest discover -s tests
  ```

## Legacy TypeScript server

The TypeScript server at the repo root (`src/`, Node.js 22.5+) implements the five original tools (`rsym_context`, `rsym_expand`, `rsym_store`, `rsym_update_canonical`, `rsym_reindex`). It lacks `rsym_ingest`/`rsym_index`, source freshness tracking, the usage log, the reminder and the broader secret-scrub patterns. New users should use the Python package.

**It is deprecated.** It gets no new features, only fixes that keep it safe to run against a database the Python package also uses. Its search does not use the Python package's `record_fts` index, but its writes are still indexed there, because SQL triggers keep that index current.

```bash
npm install && npm run build && npm test
node dist/server/cli.js --storage sqlite --db /absolute/path/to/memory.db
```

Its spec is [`SPEC.md`](./SPEC.md) at the repo root.

## License

MIT — see [`LICENSE`](./LICENSE).

AETHER-ENGINEERS have an additional permission to use the Software without the notice requirement — see [`LICENSE-EXCEPTION`](./LICENSE-EXCEPTION).
