# RSYM-MCP Protocol Specification (`v0.1`)

`rsym-mcp` defines a **model-independent progressive-disclosure memory layer** between any MCP-capable LLM (Claude, ChatGPT Business/Enterprise/Responses API, Cursor, local Ollama/VOID.NET agents) and durable/volatile storage.

> **Core Principle:** The LLM does the reasoning. RSYM manages what information the LLM needs to reason with.

---

## 1. Two-Layer Storage Contract

RSYM never deletes original records to save tokens. Every memory item exists in two cryptographically linked layers:

1. **Canonical Memory (`canonical_records`)**
   - Stores verbatim original text, provenance (`source_id`), structured metadata, explicit `constraints[]`, `open_tasks[]`, and `sha256(canonical_text)`.
   - Acts as the single source of truth.
2. **Symbolic Memory (`symbolic_records`)**
   - Stores a compact, **plain structured English** card derived from Canonical Memory, plus `verified_canonical_sha256`.
   - Acts strictly as a shortcut to Canonical Memory, never a destructive replacement.

### Storage Tier Separation (`durable` vs. `volatile`)

- **`tier: "durable"`**: Research notes, paper sections, code decisions, and experiment logs persisted in SQLite (`WAL` + `FTS5`).
- **`tier: "volatile"`**: Sensitive telemetry, behavioral timing streams (`domain: "biometric" | "keystroke" | "pointer" | "ephemeral"`), or transient scratchpads restricted strictly to zeroable volatile RAM.
- **Hard Invariant**: Durable adapters (`SqliteStorageAdapter`) MUST refuse any `tier: "volatile"` write rather than silently persisting it to disk.

---

## 2. Symbolic DSL Format (Tokenizer-Friendly by Rule)

Compression is **not** automatically token reduction. Invented symbol codes (`@RSYM#SYM_01|P:ENOKI|OBS1::CH5_6...`) split into excessive BPE subwords and drop caveats. Conformant implementations MUST render concise structured English:

```text
SYMBOL_REF: SYM_ENOKI_01
PROJECT: ENOKI
SPECIES: Flammulina velutipes
CHANNELS: 7
DATA: extracellular voltage
OBSERVATIONS:
  CH5_6 <-> CH7_8: positive correlation (r > 0.62 after Shell 0 SVD drift removal)
  CH7_8 <-> CH13_14: negative correlation across localized spike bursts
CONSTRAINT:
  electrical activity != proof of awareness
OPEN_TASK:
  investigate temporal dependencies
SOURCE: dataset_001
```

### Mandatory Invariants
1. **Verbatim Constraints**: Every string in `canonical.constraints` MUST appear verbatim under `CONSTRAINT:` unless the caller explicitly sets `include_constraints: false`.
2. **SHA-256 Drift Detection**: On every read (`rsym_context` and `rsym_expand`), recompute `sha256(canonical.canonicalText)` and compare against `symbolic.verifiedCanonicalSha256`. On mismatch, mark `status: "STALE_DRIFT"` and emit a visible `WARNING:` line.
3. **Provenance Pointer**: Every symbolic block MUST end with `SOURCE: <source_id>`.

---

## 3. Standard MCP Tool Interface (3 Tools)

| Tool | Purpose | Key Inputs |
| :--- | :--- | :--- |
| `rsym_context` | Retrieve compact symbolic context within a token budget | `query`, `max_tokens` (default `400`), `include_constraints` (default `true`), `auto_expand_if_under_tokens` (default `0`) |
| `rsym_expand` | Recover verbatim canonical text + SHA-256 verification proof | `ref_id` (`symbolId`, `canonicalId`, or `sourceId`) |
| `rsym_store` | Store canonical text (with PII scrubbing) + derive verified symbolic card | `title`, `project`, `source_id`, `canonical_text`, `tier?`, `domain?`, `observations?`, `constraints?`, `open_tasks?` |

---

## 4. Mitigating the Three Production Failure Modes

1. **Two-Hop Tax**: Calling `rsym_expand` on every turn negates latency and token gains. Conformant servers support `auto_expand_if_under_tokens` (returns canonical detail in 1 hop when a single small record matches) and benchmark `expand_rate` alongside token reduction.
2. **Write-Time Extraction Drift**: `rsym_store` is schema-first (callers or deterministic parsers supply structured fields directly). Optional LLM extractors (`OllamaExtractor`) are pluggable adapters behind `ExtractorAdapter` and can never remove caller-declared `constraints[]`.
3. **Real BPE Measurement**: Benchmarks MUST report real tokenizer counts (`o200k_base` / `cl100k_base` via `js-tiktoken`), `expand_rate`, and constraint-retention accuracy rather than character ratios.
