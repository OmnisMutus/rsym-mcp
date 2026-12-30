# Changelog

Changes to the Python package `rsym-mcp`. Full notes, with measurements and upgrade steps, are on the [releases page](https://github.com/OmnisMutus/rsym-mcp/releases).

## Unreleased

**Added**
- Every tool says whether it only reads or can change data (MCP tool annotations), so apps can decide when to ask you.

## 0.6.0 (2026-12-27)

**Changed**
- Search answers cost about half as many tokens. Details for programs moved from a `# RSYM_META` block in the text to the result's `_meta["rsym-mcp/context"]`. **If you parse that block, read `_meta` instead.** (#44)
- The brief of a large project is now a map of its folders and key files, instead of an alphabetical list that stopped when space ran out. (#46)
- Briefs load only the requested project. **If you wrote your own `StorageAdapter`:** add an optional `project` argument to `list_canonical` and `list_symbolic`. (#46)

**Fixed**
- Notifications, such as a client cancelling a request, no longer get an error reply. (#45)

## 0.5.0 (2026-12-27)

**Fixed**
- Redaction no longer turns timestamps and ids into `[PHONE_REDACTED]`, and it now catches passwords in URLs, unquoted `password: value` lines, and Hugging Face, npm, GitLab and PyPI tokens. (#39)
- `rsym_usage` counts only agent reads and the records a brief shows, and adds a conservative ratio. (#37, #40)

**Added**
- `rsym_context` re-ingests changed source files before answering. (#31)
- `also`: other wordings of a question. (#41)
- One-line references to further matches in search answers. (#34)
- `rsym-mcp --compact`. (#38)

**Changed**
- A file that defines the function or class you search for ranks above files that only use it. (#36)
- The TypeScript server is deprecated. (#33)

**Upgrading:** restart all servers that share a database, then ingest your projects again to restore redacted numbers.

## 0.4.0 (2026-12-14)

- Search covers the full source text and matches word forms. (#28)
- `rsym_context` takes an optional `project`. (#27)
- Search loads only the records that can appear in the answer. (#26)
- Fixed a false report of a damaged search index. (#29)

## 0.3.3 (2026-12-13)

- Cards no longer drop constraints silently. (#23)

## 0.3.2 (2026-12-13)

- First version on PyPI.
- Faster ingest on large databases. (#20)

## 0.3.1 (2026-12-09)

Released on GitHub only.

- New README and quick start. (#18)
- Ingest keeps short trailing fragments of long files. (#17)

## 0.3.0 (2026-12-07)

Released on GitHub only.

- Secret scrubbing on ingest. (#7)
- Stale-card flags. (#8)
- Usage log and `rsym_usage`. (#9)
- `rsym-reminder` for a session-start hook. (#10)
- `reductionPct` measures against the records returned, not all of memory. (#11)
