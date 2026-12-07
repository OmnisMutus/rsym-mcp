# rsym-mcp

**A model-independent progressive-disclosure memory layer for MCP-compatible LLMs.**

> **Status:** the Python package in [`rsym-mcp/`](./rsym-mcp/) is the reference implementation. The TypeScript server at the repo root is legacy and has a reduced scope: it lacks the broader secret-scrub patterns added in Python 0.3.0, source freshness tracking, the usage log and the reminder. Its constraint matching and context baseline follow the Python behaviour.

`rsym-mcp` separates authoritative canonical records from compact symbolic context. It provides on-demand canonical recovery, SHA-256 drift detection, constraint-preserving retrieval, PII scrubbing, and durable or volatile-RAM storage.

## Capabilities

- Canonical and symbolic memory separation
- Progressive context retrieval
- Verbatim canonical expansion
- Canonical updates without silent symbolic overwrite
- Explicit symbolic re-indexing
- SHA-256 drift detection
- PII scrubbing
- SQLite WAL and FTS5 durable storage
- In-memory volatile storage
- Stdio MCP transport
- Loopback-only Streamable HTTP transport
- Bearer authentication and request body limits
- SQLite integrity and FTS5 recovery checks
- Reproducible benchmark and 20-turn demonstration

## MCP Tools

| Tool | Purpose |
|---|---|
| `rsym_context` | Retrieve compact symbolic context within a token budget |
| `rsym_expand` | Recover the authoritative canonical record |
| `rsym_store` | Store canonical text and derive a symbolic card |
| `rsym_update_canonical` | Update canonical text while marking the symbolic card stale |
| `rsym_reindex` | Re-derive and verify the symbolic card |

## Requirements

- Node.js 22.5 or later
- SQLite support through Node's built-in `node:sqlite`

No native C++ build is required.

## Installation

```bash
git clone https://github.com/OmnisMutus/rsym-mcp.git
cd rsym-mcp
npm install
npm run build
npm test
```

## Claude Desktop or Cursor

Add `rsym-mcp` as a stdio MCP server:

```json
{
  "mcpServers": {
    "rsym": {
      "command": "node",
      "args": [
        "/ABSOLUTE/PATH/TO/rsym-mcp/dist/server/cli.js",
        "--storage",
        "sqlite",
        "--db",
        "/ABSOLUTE/PATH/TO/.rsym/memory.db"
      ]
    }
  }
}
```

Run strictly in-memory:

```bash
node dist/server/cli.js --storage ram
```

Enable optional local Ollama extraction:

```bash
RSYM_EXTRACTOR_MODEL=qwen2.5:7b \
RSYM_OLLAMA_HOST=http://127.0.0.1:11434 \
node dist/server/cli.js --extractor ollama
```

## Streamable HTTP

The HTTP server binds to `127.0.0.1` by default:

```bash
npm run start:http
```

It exposes:

- `POST /mcp` — JSON-RPC MCP transport
- `GET /health` — server and storage integrity status

For bearer authentication:

```bash
RSYM_HTTP_TOKEN='replace-with-a-long-random-secret' \
npm run start:http
```

Send authenticated requests with:

```text
Authorization: Bearer replace-with-a-long-random-secret
```

The default request-size limit is 1 MiB.

## Storage Tiers

### Durable

SQLite records use:

- WAL journaling
- FTS5 full-text search
- Canonical/symbolic foreign-key linkage
- Schema migration
- Integrity checking
- FTS5 rebuild recovery

### Volatile

Sensitive or ephemeral records may be routed to RAM-only storage.

By default, these domains are automatically classified as volatile:

- `biometric`
- `keystroke`
- `pointer`
- `ephemeral`

Sensitive records must not be placed in SQLite storage.

## PII Handling

Before storage, `rsym-mcp` scrubs configured PII patterns from:

- Canonical text
- Titles
- Metadata
- Observations
- Constraints
- Open tasks

PII scrubbing is pattern-based and should not be treated as a substitute for a formal privacy system or organizational data-loss-prevention controls.

## Canonical Drift and Re-indexing

A canonical record can be updated without rewriting its symbolic card:

```text
rsym_update_canonical
  -> updates canonical text
  -> computes a new SHA-256 digest
  -> marks the symbolic card STALE_DRIFT
```

The symbolic card remains stale until explicitly re-indexed:

```text
rsym_reindex
  -> re-derives observations and constraints
  -> updates verifiedCanonicalSha256
  -> validates the symbolic card
  -> clears STALE_DRIFT
```

## Verification and Evaluation

Run tests:

```bash
npm test
```

Run the four-corpus benchmark:

```bash
npm run bench
```

Run the reproducible 20-turn demo:

```bash
npm run demo
```

Export benchmark or demo audit data:

```bash
npx tsx benchmarks/run-bench.ts --out /tmp/rsym-bench-audit.json
npx tsx demo/run-demo.ts --out /tmp/rsym-demo-audit.json
```

## Project Structure

```text
src/
  core/       Engine, DSL, extraction, hashing, and types
  server/     MCP stdio and HTTP servers
  storage/    SQLite and volatile-RAM adapters
benchmarks/   Reproducible evaluation corpora
demo/         20-turn sample-repository demonstration
tests/        Engine, hardening, HTTP, and lifecycle tests
SPEC.md       Protocol specification
```

## Protocol Specification

See [`SPEC.md`](./SPEC.md) for the storage contract, symbolic-card format, tool interfaces, and invariant requirements.

## License

MIT — see [`LICENSE`](./LICENSE).

AETHER-ENGINEERS have an additional permission to use the Software without the notice requirement — see [`LICENSE-EXCEPTION`](./LICENSE-EXCEPTION).
```

