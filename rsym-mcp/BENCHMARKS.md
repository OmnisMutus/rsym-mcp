# Benchmarks & Reproducibility Methodology

This document defines the exact protocols, baselines, assumptions, and failure modes behind every number published in `rsym-mcp`. All offline evaluations run on **Python 3.10+ standard library only** (`sqlite3` + FTS5) with zero hidden API calls or pre-crafted summaries.

## 1. Reproducibility Principles

1. **Raw-only ingestion**: Every evaluation ingests raw source documents/sessions through `RsymEngine.store()` without caller-supplied summary cards.
2. **Tokenizer transparency**:
   - By default (`dependencies = []`), token counts use the deterministic calibrated `bpe-heuristic` estimator.
   - Install `pip install -e ".[tiktoken]"` to automatically switch every benchmark report to exact OpenAI `o200k_base` BPE counts (printed explicitly in the `Tokenizer:` header).
3. **Conservative economics**: `benchmarks/economics.py` bills `rsym-mcp` at **100% uncached input rates** while granting full-context full provider prompt-caching discounts (`50%`–`90%`), and explicitly lists regimes where `rsym-mcp` loses.
4. **No inflated dry-run claims**: `benchmarks/eval_llm.py --provider dry-run` and `benchmarks/public_benchmarks.py` (without `--input`) explicitly label themselves as offline CI simulations / schema-smoke fixtures. Real lab numbers should always be generated with live providers and official external dataset files.

---

## 2. Commands to Reproduce Every Evaluation

```bash
# 1. Core 4-corpus, 4-baseline evaluation (Codebase, Meeting Notes, Research Paper, Support History)
python benchmarks/run_bench.py --out bench-4corpus.json

# 2. Head-to-head memory-architecture comparison (verbatim constraints, staleness, provenance, tokens)
python benchmarks/compare_memory.py --out bench-compare.json

# 3. Prompt-caching economics, break-even curves & explicit failure modes
python benchmarks/economics.py --out bench-economics.json

# 4. Reproducible 20-turn Python repository session (includes live STALE_DRIFT + rsym_reindex)
python demo/run_demo.py --json --out bench-demo20.json

# 5. Public memory benchmark adapters (LongMemEval & LoCoMo)
# Offline schema-smoke CI check:
python benchmarks/public_benchmarks.py --suite all

# Official external datasets (download from Hugging Face / GitHub first):
python benchmarks/public_benchmarks.py --suite longmemeval --input /path/to/longmemeval_s.json --out lme-results.json
python benchmarks/public_benchmarks.py --suite locomo      --input /path/to/locomo10.json      --out locomo-results.json

# 6. Live LLM task & caveat-violation evaluation (read API keys from env vars only)
python benchmarks/eval_llm.py --provider ollama    --model qwen2.5:7b          --out llm-ollama.json
python benchmarks/eval_llm.py --provider anthropic --model claude-sonnet-4-20250514 --out llm-claude.json
python benchmarks/eval_llm.py --provider openai    --model gpt-4o-mini         --out llm-openai.json
python benchmarks/eval_llm.py --provider gemini    --model gemini-2.5-flash    --out llm-gemini.json

# 7. Search quality: is the right record ranked first?
python benchmarks/search_eval.py                       # bundled 12-question sample (smoke check)
python benchmarks/search_eval.py --suite repo --misses # 36 questions about this package's own code and docs
python benchmarks/search_eval.py --db ~/.rsym/memory.db --questions my_questions.jsonl --misses --out before.json
python benchmarks/search_eval.py --db ~/.rsym/memory.db --questions my_questions.jsonl --compare before.json
```

The bundled sample covers one six-file repository, so it only catches breakage. The `repo` suite asks 36 questions (12 keyword, 12 reworded, 12 identifier) about this package itself: its code, docs, benchmarks and examples (tests excluded), with the sample repository as a second project. Anyone can rerun it, but it is still small, and its scores move as the code changes. Right file first 69%, top 10 94%, in the default answer 75%. Reworded questions: first 33%, top 10 83%. Identifiers: first 100% (42% before the file that defines a name was ranked above the files that use it).

To judge a ranking change, write 50 or more questions about your own projects (format in the script's docstring) and compare before and after. The database is copied first and never changed. Keep question files about private projects out of the repository.

---

## 3. Known Limitations & Honest Failure Modes

- **Lexical vs. semantic recall**: Default zero-dependency retrieval uses SQLite FTS5 BM25 + exact `source_id`/`symbol_id` boosting. Pure synonym queries with zero lexical overlap can miss. Two standard-library query expansions were tried on a 50-question private set (December 2026) and both made ranking worse, so neither shipped:
  - Adding frequent words from the top results (pseudo-relevance feedback): right file first fell from 64% to 50–62% across 12 settings, and reworded questions did not improve.
  - Adding words that often appear in the same records as the query's words: right file first fell from 64% to 24–36%.

  What does help is letting the caller supply other wordings (`also` in `rsym_context`), since the calling model knows synonyms and this package does not. On the 14 reworded questions of the private set, with three wordings each written from the question text alone:

  | 14 reworded questions, default 400-token answer | question only | with `also` |
  |---|---|---|
  | right file first, all memory | 4 | 6 |
  | right file in the answer (card), all memory | 5 | 7 |
  | right file first, project set | 6 | 7 |
  | right file in the answer (card), project set | 6 | 8 |

  This is a small sample, and half the reworded questions still miss. Wrong wordings do harm: giving the other 36 questions wordings that belong to a different question cut right file first from 29 to 22 (32 to 20 with the project set). Leave `also` out when the query already has the exact name.
- **Tiny static corpora (`<= 1,500 tokens`)**: Under 90% static prompt caching, symbolic framing overhead (~310 tok/card) costs more than cached full-context. Use `auto_expand_if_under_tokens` or plain full-context for tiny immutable docs.
- **High-expand loops (`>= 80–100%` expand rate)**: Line-by-line editing loops that invoke `rsym_expand` on nearly every turn incur extra round-trip latency and narrow the token advantage.
- **Regex constraint extraction boundaries**: `DeterministicExtractor` catches explicit policy/guardrail lines (`CONSTRAINT:`, `SECURITY CONSTRAINT:`, `INVARIANT:`, `NEVER`, `MUST NOT`, etc.) without false positives on quantum `NOT`/`CNOT` prose, while subtle implicit constraints phrased without directive language benefit from `OllamaExtractor` or caller-supplied `constraints`.
