# Legacy TypeScript server

**Deprecated. Use the Python package instead:** `pip install rsym-mcp` ([README](../README.md)).

This is the original TypeScript server (Node.js 22.5+). It implements the five original tools: `rsym_context`, `rsym_expand`, `rsym_store`, `rsym_update_canonical` and `rsym_reindex`. It lacks `rsym_ingest` and `rsym_index`, source freshness tracking, the usage log, the reminder and the broader secret-scrub patterns.

It gets no new features, only fixes that keep it safe to run against a database the Python package also uses. Its search does not use the Python package's `record_fts` index, but its writes are still indexed there, because SQL triggers keep that index current.

Run these from this folder:

```bash
npm install && npm run build && npm test
node dist/server/cli.js --storage sqlite --db /absolute/path/to/memory.db
```

Its protocol is described in [`SPEC.md`](./SPEC.md). The [license](../LICENSE) is the same as the rest of the repository.
