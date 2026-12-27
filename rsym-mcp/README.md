# rsym-mcp (Pure Python)

**Local memory for coding agents: short notes on your code, with the exact source one call away.** An MCP server and Python library.

`rsym-mcp` separates **authoritative canonical evidence** (stored in SQLite WAL + FTS5 or volatile RAM) from **compact, human-readable symbolic index cards** that keep constraints verbatim (every labelled one; inferred ones up to a cap, with the rest counted on the card), carry a live **SHA-256** parity digest, and expand back to full source text only on demand (`rsym_expand`).

## Why Pure Python?

- **Zero mandatory dependencies**: Runs on **Python 3.10+** standard library (`sqlite3` with built-in FTS5, `http.server`, `hashlib`, `hmac`, `unittest`).
- **Battle-tested SQLite in stdlib**: Zero Node `ExperimentalWarning: SQLite` banners, zero C-extension build chains, and full WAL + FTS5 BM25 out of the box.
- **Native AI lab & agent ecosystem**: Import `RsymEngine` directly in Python for **LangGraph**, **CrewAI**, **LongMemEval**, **LoCoMo**, **Hugging Face datasets**, and head-to-head **Mem0 / Zep** benchmarks — or serve over MCP `stdio` / `Streamable HTTP`.

---

## Quick Start

```bash
pip install rsym-mcp
# From a clone of this folder instead:
pip install -e .
# Optional: exact OpenAI o200k_base BPE counts instead of built-in heuristic
pip install -e ".[tiktoken]"
```

For the shortest path to using it with Claude Code (install, connect, ingest a repo), see the [quick start in the repository README](https://github.com/OmnisMutus/rsym-mcp#quick-start-with-claude-code).

### 1. Run as an MCP Server (`stdio` — Claude Desktop, Cursor, Windsurf)

```bash
rsym-mcp --transport stdio --storage sqlite --db .rsym/memory.sqlite
# or without installing console scripts:
python -m rsym_mcp --transport stdio --storage sqlite --db .rsym/memory.sqlite
```

Example MCP client config (`claude_desktop_config.json` / `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "rsym-mcp": {
      "command": "python",
      "args": [
        "-m", "rsym_mcp",
        "--transport", "stdio",
        "--storage", "sqlite",
        "--db", "/absolute/path/to/rsym_memory.sqlite"
      ]
    }
  }
}
```

### 2. Run as a Hardened Streamable HTTP MCP Server

```bash
export RSYM_HTTP_TOKEN="replace-with-random-secret"
rsym-mcp --transport http --host 127.0.0.1 --port 3847 --db .rsym/memory.sqlite
```

- **Endpoints**: `POST /mcp` (JSON-RPC 2.0) and `GET /health` (live SQLite integrity & FTS5 sync check).
- **Usage log**: every successful read call (`rsym_context`, `rsym_index`, `rsym_expand`, `rsym_projects`) logs tokens served vs raw-equivalent tokens (no query text, content or paths); read it with `rsym_usage`. Calls are labelled with the name the MCP client gives when it connects over stdio; set `RSYM_CLIENT=<name>` in an MCP config to choose another. Reads by a UI panel (JSON output, or a client whose name ends in `-panel` or `-ui`) are listed but not counted as savings. Set `RSYM_USAGE_LOG=0` to turn logging off.
- **Security defaults**: Binds strictly to `127.0.0.1`, supports timing-safe `hmac.compare_digest` Bearer auth via `RSYM_HTTP_TOKEN`, enforces a `1 MiB` body cap (`HTTP 413`), and emits CORS headers only for explicitly allowlisted origins.

### 3. Use Directly in Python (LangGraph, CrewAI, OpenAI, Anthropic, Gemini)

```python
from rsym_mcp import (
    RsymEngine,
    SqliteStorageAdapter,
    VolatileRamStorageAdapter,
    as_crewai_tools,
    as_langchain_tools,
    execute_tool_call,
    get_anthropic_tools,
    get_gemini_tools,
    get_openai_tools,
)

storage = SqliteStorageAdapter(".rsym/memory.sqlite")
volatile = VolatileRamStorageAdapter()  # RAM-only tier for biometric/ephemeral data
engine = RsymEngine(storage=storage, volatile_storage=volatile)

# LangGraph / LangChain ToolNode:
lc_tools = as_langchain_tools(engine)

# CrewAI Agent tools:
crew_tools = as_crewai_tools(engine)

# Frontier SDK function-calling schemas + unified in-process dispatcher:
openai_tools = get_openai_tools()
anthropic_tools = get_anthropic_tools()
gemini_tools = get_gemini_tools()
ok, output = execute_tool_call(engine, "rsym_context", {"query": "HMAC verification", "max_tokens": 300})
```

See runnable examples in [`examples/agent_sdk_tools.py`](./examples/agent_sdk_tools.py) and [`examples/langgraph_memory.py`](./examples/langgraph_memory.py).

### 4. Pack a Local File or Folder (`rsym-pack`)

```bash
rsym-pack ./my-repo --max-clusters 8 --out HANDOFF_PACK.md
```

Skips `.git`, `node_modules`, `.venv`, `__pycache__`, lockfiles, and binary files; splits headingless monoliths cleanly on the initial pass; scrubs PII; preserves constraints verbatim; and stamps each cluster with its SHA-256 prefix.

### Session reminder (`rsym-reminder`)

Agents should check RSYM memory before reading large files, but they forget. `rsym-reminder` prints a short
(under ~250 tokens) reminder of what memory holds: the rule, the projects by record count, files that changed
since ingest, and the last 7 days of savings (when the usage log has rows). It is read-only, never creates a
database, and always exits 0, so it cannot break session start. Use `--format text` for other agents,
`--no-freshness` to skip the stale-file check.

You add this to Claude Code yourself; nothing in this package edits your settings. In `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          { "type": "command", "command": "rsym-reminder --db C:/Users/you/.rsym/memory.db" }
        ]
      }
    ]
  }
}
```

If the console script is not on PATH, use `python -m rsym_mcp.reminder_cli --db <path>` as the command instead.

---

## The 5 MCP Tools

| Tool | Purpose |
|---|---|
| `rsym_context` | Retrieve compact, hash-verified symbolic cards within `max_tokens`, from all of memory or one `project`. `also` takes other wordings of the question and merges their results (supports `auto_expand_if_under_tokens` for single-hop small records). Re-ingests changed source files first and names any it could not refresh (`RSYM_AUTO_REFRESH=0` to only flag them). |
| `rsym_expand` | Recover full verbatim canonical evidence, provenance, and live SHA-256 verification status. |
| `rsym_store` | Ingest raw text with symmetric PII redaction, durable/volatile tier enforcement, automatic verbatim constraint extraction, and pre-persistence invariant checks. |
| `rsym_update_canonical` | Mutate canonical text in place **without** silently rewriting the symbolic card — immediately flags `STALE_DRIFT`. |
| `rsym_reindex` | Explicitly re-derive and re-verify the symbolic card from authoritative canonical text, clearing `STALE_DRIFT`. |
| `rsym_usage` | Report tokens served vs raw-equivalent from the per-call usage log, grouped by tool, project, client or day with two ratios: an upper bound (every record an answer covered) and a conservative one (one record per answer). |

---

## Example Benchmark Outputs (One Run of `run_bench.py`, `compare_memory.py`, `public_benchmarks.py`)

The figures below are example outputs from one run of the pure-Python scripts in this repository (no pre-crafted cards, no hidden API calls). Numbers vary with corpus, tokenizer and version, and no test asserts them.

CI runs only the schema smoke checks. The full evaluations (`run_bench.py`, `compare_memory.py`, `public_benchmarks.py`) are run by hand before a release. See [`BENCHMARKS.md`](./BENCHMARKS.md) for full methodology, tokenizer flags (`pip install -e ".[tiktoken]"`), and reproducibility rules.

### 1. 4-Corpus, 4-Baseline Evaluation (`python benchmarks/run_bench.py`)

Raw-only ingestion across **Codebase**, **Meeting Notes (with PII)**, **Research Paper**, and **Support History (with PII)** — 20 queries total on SQLite + FTS5 (`bpe-heuristic` tokenizer):

| Baseline | Top-1 Recall | Verbatim Constraints | Live SHA-256 Drift Detection | Expand Rate | Total Tokens | vs Full-Context | Median ms | P95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `full-context` | 20/20 (100.0%) | 20/20 (100.0%) | N/A (raw) | 100.0% | 23,130 | -0.0% | 0.928 | 1.849 |
| `standard-rag` | 20/20 (100.0%) | 20/20 (100.0%) | 0% (MISS) | 0.0% | 6,866 | -70.3% | 0.058 | 0.117 |
| `summaries-only` | 20/20 (100.0%) | 0/20 (0.0%) | 0% (MISS) | 0.0% | 5,480 | -76.3% | 3.468 | 6.041 |
| **`rsym-mcp`** | **20/20 (100.0%)** | **20/20 (100.0%)** | **100% (PASS)** | **40.0%** | **9,118** | **-60.6%** | **3.508** | **7.658** |

### 2. Memory-Layer Architecture Comparison (`python benchmarks/compare_memory.py`)

Head-to-head comparison across verbatim constraint retention, live knowledge-update staleness detection, cryptographic provenance, and token budget:

| Architecture | Verbatim Constraints | Staleness Detection | SHA-256 Provenance | Total Tokens | vs Full | Median ms |
|---|---:|---:|---|---:|---:|---:|
| `full-context-replay` | 100.0% | 0.0% | No | 23,130 | -0.0% | 0.915 |
| `flat-chunk-rag` | 100.0% | 0.0% | No | 6,866 | -70.3% | 0.401 |
| `lossy-fact-summary-memory` | 0.0% | 0.0% | No | 5,480 | -76.3% | 3.232 |
| **`rsym-mcp`** | **100.0%** | **100.0%** | **YES (live SHA-256)** | **9,118** | **-60.6%** | **4.144** |

### 3. Standard Public Benchmark Adapters — LongMemEval & LoCoMo (`benchmarks/public_benchmarks.py`)

Run directly against official external **LongMemEval** (`longmemeval_s.json` / `longmemeval_oracle.json`) or **LoCoMo** (`locomo10.json`) datasets, or verify the pipeline offline with built-in schema-smoke fixtures:

```bash
# Offline schema-smoke CI check (3-session tiny fixtures: 100% Recall@k & Evidence Hit):
python benchmarks/public_benchmarks.py --suite all

# Official external datasets:
python benchmarks/public_benchmarks.py --suite longmemeval --input /path/to/longmemeval_s.json --out lme.json
python benchmarks/public_benchmarks.py --suite locomo      --input /path/to/locomo10.json      --out locomo.json
```

### 4. Reproducible 20-Turn Engineering Demo (`python demo/run_demo.py`)

Run against the 6-file Python repository in [`demo/sample_repo/`](./demo/sample_repo/) (see [`demo/DEMO.md`](./demo/DEMO.md) for the full turn-by-turn trace):

| Strategy | Cumulative Input Tokens | Reduction vs Full-Context | Avg Verbatim Constraint Retention | Live Drift Caught (Turn 12) |
|---|---:|---:|---:|---:|
| `full-context` | 52,020 | -0.0% | 100.0% | N/A |
| `standard-rag` | 9,424 | -81.9% | 100.0% | No |
| `summaries-only` | 4,545 | -91.3% | 8.6% | No |
| **`rsym-mcp`** | **4,870** | **-90.6%** | **98.8%** | **Yes (`STALE_DRIFT` -> `rsym_reindex`)** |

Retention counts every constraint found in the source text of the returned records. The gap is Turn 11: the source gains a constraint that the stale card lacks until `rsym_reindex`, and the card says so (`CONSTRAINTS_OMITTED`).

### 5. Prompt-Caching Economics & Honest Failure Modes (`python benchmarks/economics.py`)

Conservatively bills `rsym-mcp` at **100% uncached input rates** while giving `full-context` full provider prompt-caching discounts (50–90% off):

| Corpus Size (20 turns, 25% expand, Sonnet-class 90% cache off) | Static Cache $ | Mutating Cache $ | `rsym-mcp` $ | vs Static Cache | vs Mutating Cache | Verdict |
|---|---:|---:|---:|---:|---:|---|
| Tiny note (500 tok, 2 files) | $0.0084 | $0.0137 | $0.0260 | +210.0% (loses) | +89.7% (loses) | `STATIC_CACHE_CHEAPER` |
| Small spec (1,500 tok, 4 files) | $0.0178 | $0.0335 | $0.0278 | +56.1% (loses) | -16.9% | `RSYM_WINS_MUTATING_ONLY` |
| Sample repo (3,565 tok, 6 files) | $0.0373 | $0.0744 | $0.0311 | -16.7% | -58.2% | `RSYM_WINS_ALL` |
| Medium repo (15,000 tok, 15 files) | $0.1454 | $0.3008 | $0.0372 | -74.4% | -87.6% | `RSYM_WINS_ALL` |
| Large paper/docs (50,000 tok, 25 files) | $0.4761 | $0.9938 | $0.0522 | -89.0% | -94.7% | `RSYM_WINS_ALL` |
| Enterprise corpus (200,000 tok, 60 files) | $1.8936 | $3.9638 | $0.0722 | -96.2% | -98.2% | `RSYM_WINS_ALL` |

**Where `rsym-mcp` explicitly loses**:
- Tiny corpora (`<= ~1,000 tokens`): symbolic framing overhead (~310 tok/card) approaches raw text — use `auto_expand_if_under_tokens` or full-context.
- Static read-only single-doc Q&A under 90% prompt caching (`<= 1,500 tokens`): static cache reads beat uncached `rsym-mcp` on dollar cost.
- Tight line-by-line editing loops (`~100%` expand rate): every-turn `rsym_expand` round-trips cross above cached full-context TTFT (`356 ms vs 320 ms` at 15k tokens).

### 6. Pluggable Live-LLM Task & Caveat-Violation Evaluator (`benchmarks/eval_llm.py`)

Score real downstream LLM verdict accuracy & caveat violations across all 4 baselines using any provider (keys read strictly from env vars):

```bash
# Offline CI dry-run simulator (no API key):
python benchmarks/eval_llm.py --provider dry-run

# Live local Ollama:
python benchmarks/eval_llm.py --provider ollama --model qwen2.5:7b --out eval-ollama.json

# Live Frontier APIs:
ANTHROPIC_API_KEY=... python benchmarks/eval_llm.py --provider anthropic --out eval-claude.json
OPENAI_API_KEY=...    python benchmarks/eval_llm.py --provider openai --out eval-openai.json
GEMINI_API_KEY=...    python benchmarks/eval_llm.py --provider gemini --out eval-gemini.json
```

Dry-run CI pipeline output (`python benchmarks/eval_llm.py --provider dry-run` — offline simulator, **not** a live LLM):
- `rsym-mcp`: **100.0%** verdict accuracy, **0.0%** caveat violation rate, **95.0%** evidence grounding (`9,635` prompt tokens).
- `summaries-only`: **0.0%** verdict accuracy, **100.0%** caveat violation rate (`5,817` prompt tokens).

---

## Testing & Verification

```bash
python -m unittest discover -s tests -v
```

Verifies all 11 test suites: durable SQLite persistence & volatile biometric isolation, single-hop `auto_expand_if_under_tokens`, symmetric PII scrubbing & false-positive-safe constraint extraction, `update_canonical` → `STALE_DRIFT` → `reindex` across SQLite & RAM, SQLite v1→v2 migrations / non-destructive `ON CONFLICT DO UPDATE` upserts / FK cascade / FTS5 corruption recovery / multi-connection WAL concurrency / 300-record scale, `stdio` MCP transport, live loopback Streamable HTTP transport (`401` auth, `413` body cap, full 5-tool lifecycle), `rsym-pack` clustering, all benchmark/demo invariants, LangGraph/CrewAI/SDK tool adapters, and LongMemEval/LoCoMo + memory-comparison harnesses.

## Specification, Citation & License

- Protocol & storage contract: [`SPEC.md`](./SPEC.md)
- Benchmark methodology & reproducibility: [`BENCHMARKS.md`](./BENCHMARKS.md)
- Academic / lab citation metadata: [`CITATION.cff`](./CITATION.cff)
- License: [MIT License](./LICENSE)
