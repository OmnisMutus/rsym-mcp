"""Comprehensive stdlib unittest suite for rsym-mcp v0.2 (pure Python)."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.compare_memory import run_memory_comparison  # noqa: E402
from benchmarks.economics import build_economics_report  # noqa: E402
from benchmarks.eval_llm import DryRunAuditorAdapter, run_llm_evaluation, score_llm_answer  # noqa: E402
from benchmarks.public_benchmarks import (  # noqa: E402
    BUILTIN_LOCOMO_SMOKE,
    BUILTIN_LONGMEMEVAL_SMOKE,
    evaluate_locomo,
    evaluate_longmemeval,
)
from benchmarks.run_bench import run_full_evaluation  # noqa: E402
from demo.run_demo import run_twenty_turn_demo  # noqa: E402
from rsym_mcp import (  # noqa: E402
    SQLITE_SCHEMA_VERSION,
    DeterministicExtractor,
    RsymContextRequest,
    RsymEngine,
    RsymReindexInput,
    RsymStoreInput,
    RsymUpdateCanonicalInput,
    SqliteStorageAdapter,
    VolatileRamStorageAdapter,
    as_crewai_tools,
    as_langchain_tools,
    execute_tool_call,
    extract_constraints_from_canonical,
    get_anthropic_tools,
    get_gemini_tools,
    get_openai_tools,
    pack_path,
    serve_stdio,
    start_rsym_http_server,
)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], dict[str, object]]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        parsed = json.loads(raw) if raw else {}
        return err.code, dict(err.headers), parsed


class TestRsymMcpCore(unittest.TestCase):
    def test_01_sqlite_durable_persistence_and_volatile_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t01-") as tmp:
            db_path = str(Path(tmp) / "memory.sqlite")

            # 1) SQLite-only engine MUST refuse biometric/volatile writes
            s1 = SqliteStorageAdapter(db_path)
            try:
                eng1 = RsymEngine(storage=s1)
                blocked = eng1.store(
                    RsymStoreInput(
                        title="Keystroke cadence sample",
                        project="BIOMETRICS",
                        source_id="bio/keystroke.log",
                        domain="biometric",
                        canonical_text="Dwell timings for session user 42: 88ms, 92ms, 79ms, 101ms.",
                    )
                )
                self.assertFalse(blocked.ok)
                self.assertIn("Persistence policy blocked", blocked.error or "")

                stored = eng1.store(
                    RsymStoreInput(
                        title="Webhook Security Policy",
                        project="MESH",
                        source_id="docs/policy.md",
                        domain="security",
                        canonical_text=(
                            "Mesh service architecture overview.\n"
                            "SECURITY CONSTRAINT: NEVER bypass HMAC signature checks on inbound routes.\n"
                            "TODO: Rotate staging keys every 30 days."
                        ),
                    )
                )
                self.assertTrue(stored.ok)
                self.assertIsNotNone(stored.canonical)
                self.assertIsNotNone(stored.symbolic)
                self.assertEqual(stored.stored_in_tier, "durable")
                sym_id = stored.symbolic.symbol_id
            finally:
                s1.close()

            # 2) Reopen SQLite + attach VolatileRamStorageAdapter for biometric tier
            s2 = SqliteStorageAdapter(db_path)
            ram = VolatileRamStorageAdapter()
            try:
                eng2 = RsymEngine(storage=s2, volatile_storage=ram)
                exp = eng2.expand(sym_id)
                self.assertTrue(exp.ok)
                self.assertIsNotNone(exp.validation)
                self.assertEqual(exp.validation.status, "VERIFIED")

                bio_ok = eng2.store(
                    RsymStoreInput(
                        title="Volatile Session Biometric",
                        project="BIOMETRICS",
                        source_id="bio/session_01",
                        domain="biometric",
                        canonical_text="Ephemeral session cadence vector strictly RAM-only for 10 seconds.",
                    )
                )
                self.assertTrue(bio_ok.ok)
                self.assertEqual(bio_ok.stored_in_tier, "volatile")
                self.assertEqual(len(s2.list_canonical()), 1)
                self.assertEqual(len(ram.list_canonical()), 1)

                eng2.purge_volatile_memory()
                self.assertEqual(len(ram.list_canonical()), 0)
                self.assertEqual(len(s2.list_canonical()), 1)
            finally:
                s2.close()
                ram.close()

    def test_02_two_hop_mitigation_auto_expand(self) -> None:
        ram = VolatileRamStorageAdapter()
        eng = RsymEngine(storage=ram)
        try:
            eng.store(
                RsymStoreInput(
                    title="Short SLA Note",
                    project="SLA",
                    source_id="sla/small.md",
                    tier="volatile",
                    canonical_text=(
                        "CONSTRAINT: Never exceed 300ms p99 webhook verification latency.\n"
                        "Small note suitable for single-hop auto-expansion."
                    ),
                )
            )
            ctx = eng.context(
                RsymContextRequest(
                    query="webhook verification latency 300ms",
                    max_tokens=400,
                    auto_expand_if_under_tokens=120,
                )
            )
            self.assertEqual(ctx.matched_count, 1)
            self.assertEqual(ctx.auto_expanded_count, 1)
            self.assertTrue(ctx.symbol_refs[0].auto_expanded)
            self.assertIn("AUTO_EXPANDED_CANONICAL", ctx.context_payload)
        finally:
            ram.close()

    def test_03_extraction_invariants_pii_scrub_and_auto_constraints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t03-") as tmp:
            storage = SqliteStorageAdapter(str(Path(tmp) / "extract.sqlite"))
            try:
                eng = RsymEngine(storage=storage, extractor=DeterministicExtractor())
                # Caller deliberately omits constraints and passes raw PII + quantum NOT-gate prose
                res = eng.store(
                    RsymStoreInput(
                        title="Audit Escalation alice@example.com",
                        project="AUDIT",
                        source_id="ops/escalation.md",
                        canonical_text=(
                            "Contact alice@example.com or +1-415-555-0199 for escalation.\n"
                            "// SECURITY CONSTRAINT: NEVER send unredacted emails like alice@example.com to external logs.\n"
                            "We also analyze Pauli-X NOT gates in reversible quantum circuits without false alarms.\n"
                            "TODO: Add automated PII scan in CI."
                        ),
                        constraints=None,
                    )
                )
                self.assertTrue(res.ok)
                self.assertGreaterEqual(res.pii_redactions, 3)
                assert res.canonical is not None and res.symbolic is not None
                self.assertNotIn("alice@example.com", res.canonical.canonical_text)
                self.assertNotIn("415-555-0199", res.canonical.canonical_text)
                self.assertNotIn("alice@example.com", res.symbolic.rendered_block)
                self.assertTrue(
                    any("NEVER send unredacted emails" in c for c in res.canonical.constraints),
                    f"Expected auto-extracted constraint, got {res.canonical.constraints}",
                )
                # Ensure quantum NOT gate line wasn't falsely classified as a policy constraint
                self.assertFalse(
                    any("Pauli-X" in c for c in res.canonical.constraints),
                    f"False positive quantum NOT gate constraint: {res.canonical.constraints}",
                )

                extracted = extract_constraints_from_canonical(
                    "# CONSTRAINT: Always parameterize SQLite queries.\n"
                    "The CNOT gate flips the target qubit when control is 1."
                )
                self.assertEqual(len(extracted), 1)
                self.assertIn("parameterize SQLite queries", extracted[0])
            finally:
                storage.close()

    def test_04_first_class_canonical_mutation_drift_and_reindex_sqlite_and_ram(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t04-") as tmp:
            adapters = [
                ("sqlite", SqliteStorageAdapter(str(Path(tmp) / "drift.sqlite")), "durable"),
                ("ram", VolatileRamStorageAdapter(), "volatile"),
            ]
            for label, store, tier in adapters:
                with self.subTest(adapter=label):
                    try:
                        eng = RsymEngine(storage=store)
                        init = eng.store(
                            RsymStoreInput(
                                title="Rate Limiter Spec",
                                project="EDGE",
                                source_id="edge/limiter.py",
                                tier=tier,  # type: ignore[arg-type]
                                canonical_text=(
                                    "DEFAULT_LIMIT = 120\n"
                                    "# CONSTRAINT: NEVER allow bursts over 120 req/min per tenant.\n"
                                ),
                            )
                        )
                        self.assertTrue(init.ok)
                        assert init.canonical is not None
                        old_sha = init.canonical.sha256

                        upd = eng.update_canonical(
                            RsymUpdateCanonicalInput(
                                ref_id="edge/limiter.py",
                                canonical_text=(
                                    "DEFAULT_LIMIT = 60\n"
                                    "# CONSTRAINT: NEVER allow bursts over 60 req/min during mitigation.\n"
                                ),
                            )
                        )
                        self.assertTrue(upd.ok)
                        self.assertTrue(upd.marked_stale)
                        assert upd.validation is not None
                        self.assertEqual(upd.validation.status, "STALE_DRIFT")

                        ctx_stale = eng.context(RsymContextRequest(query="limiter bursts tenant", max_tokens=400))
                        self.assertEqual(ctx_stale.stale_drift_count, 1)
                        self.assertIn("STALE_DRIFT", ctx_stale.context_payload)

                        reidx = eng.reindex(RsymReindexInput(ref_id="edge/limiter.py"))
                        self.assertTrue(reidx.ok)
                        self.assertEqual(reidx.previous_sha256, old_sha)
                        self.assertNotEqual(reidx.new_sha256, old_sha)
                        assert reidx.validation is not None
                        self.assertEqual(reidx.validation.status, "VERIFIED")

                        ctx_clean = eng.context(RsymContextRequest(query="60 req/min mitigation", max_tokens=400))
                        self.assertEqual(ctx_clean.stale_drift_count, 0)
                        self.assertIn("60 req/min", ctx_clean.context_payload)
                    finally:
                        store.close()

    def test_05_sqlite_hardening_migration_upsert_cascade_fts_recovery_wal_concurrency_and_scale(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t05-") as tmp:
            # A) v1 -> v2 schema migration
            mig_path = str(Path(tmp) / "v1_mig.sqlite")
            raw = sqlite3.connect(mig_path)
            raw.execute("CREATE TABLE rsym_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            raw.execute("INSERT INTO rsym_meta (key, value) VALUES ('schema_version', '1')")
            raw.commit()
            raw.close()

            s_mig = SqliteStorageAdapter(mig_path)
            try:
                self.assertEqual(s_mig.get_schema_version(), SQLITE_SCHEMA_VERSION)
                self.assertTrue(s_mig.check_integrity().ok)
            finally:
                s_mig.close()

            # B) Explicit upsert without cascade wipe, FK cascade delete, FTS corruption + recovery
            db_path = str(Path(tmp) / "hardened.sqlite")
            s1 = SqliteStorageAdapter(db_path)
            try:
                eng = RsymEngine(storage=s1)
                first = eng.store(
                    RsymStoreInput(
                        title="Ledger Core",
                        project="LEDGER",
                        source_id="src/ledger.py",
                        canonical_text="CONSTRAINT: Use ON CONFLICT DO UPDATE for SQLite upserts.",
                    )
                )
                self.assertTrue(first.ok)
                assert first.canonical is not None and first.symbolic is not None
                orig_can_id = first.canonical.id
                orig_sym_id = first.symbolic.symbol_id

                # Upsert same source_id preserves IDs cleanly
                second = eng.store(
                    RsymStoreInput(
                        title="Ledger Core v2",
                        project="LEDGER",
                        source_id="src/ledger.py",
                        canonical_text="CONSTRAINT: Use ON CONFLICT DO UPDATE and WAL mode for SQLite upserts.",
                    )
                )
                self.assertTrue(second.ok)
                assert second.canonical is not None and second.symbolic is not None
                self.assertEqual(second.canonical.id, orig_can_id)
                self.assertEqual(second.symbolic.symbol_id, orig_sym_id)
                self.assertEqual(len(s1.list_canonical()), 1)
                self.assertEqual(len(s1.list_symbolic()), 1)

                # Corrupt FTS5 index -> check_integrity detects -> recover_fts_index repairs
                s1.corrupt_fts_for_recovery_test()
                bad_report = s1.check_integrity()
                self.assertFalse(bad_report.ok)
                self.assertEqual(bad_report.fts_count, 0)

                rebuilt = s1.recover_fts_index()
                self.assertEqual(rebuilt, 1)
                good_report = s1.check_integrity()
                self.assertTrue(good_report.ok)
                self.assertEqual(good_report.fts_count, 1)

                # Delete cascades symbolic + FTS cleanly
                self.assertTrue(s1.delete_by_canonical_id(orig_can_id))
                after_del = s1.check_integrity()
                self.assertTrue(after_del.ok)
                self.assertEqual(after_del.canonical_count, 0)
                self.assertEqual(after_del.symbolic_count, 0)
                self.assertEqual(after_del.fts_count, 0)
            finally:
                s1.close()

            # C) Concurrent multi-connection WAL access + 300-record scale + fast FTS5 search
            scale_path = str(Path(tmp) / "scale_wal.sqlite")
            conn_a = SqliteStorageAdapter(scale_path)
            conn_b = SqliteStorageAdapter(scale_path)
            try:
                eng_a = RsymEngine(storage=conn_a)
                eng_b = RsymEngine(storage=conn_b)
                errors: list[Exception] = []

                def _worker(engine: RsymEngine, prefix: str, start: int, count: int) -> None:
                    try:
                        for i in range(start, start + count):
                            r = engine.store(
                                RsymStoreInput(
                                    title=f"Service Record {prefix}-{i}",
                                    project="SCALE",
                                    source_id=f"svc/{prefix}_{i:03d}.py",
                                    canonical_text=(
                                        f"Module {prefix}_{i} handles shard routing token_{i}.\n"
                                        f"CONSTRAINT: Never drop shard_{i} WAL checkpoints under load."
                                    ),
                                )
                            )
                            if not r.ok:
                                raise RuntimeError(r.error or "store failed")
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                t1 = threading.Thread(target=_worker, args=(eng_a, "alpha", 0, 150))
                t2 = threading.Thread(target=_worker, args=(eng_b, "beta", 150, 150))
                t1.start()
                t2.start()
                t1.join()
                t2.join()
                self.assertEqual(errors, [])

                integrity = conn_a.check_integrity()
                self.assertTrue(integrity.ok, integrity.issues)
                self.assertEqual(integrity.canonical_count, 300)
                self.assertEqual(integrity.symbolic_count, 300)
                self.assertEqual(integrity.fts_count, 300)

                t0 = time.perf_counter()
                ctx = eng_b.context(RsymContextRequest(query="shard_247 token_247 WAL checkpoints", max_tokens=320))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertGreaterEqual(ctx.matched_count, 1)
                self.assertEqual(ctx.symbol_refs[0].source_id, "svc/beta_247.py")
                self.assertLess(elapsed_ms, 250.0, f"FTS5 query on 300 records took {elapsed_ms:.1f}ms")
            finally:
                conn_a.close()
                conn_b.close()

    def test_06_stdio_mcp_transport(self) -> None:
        ram = VolatileRamStorageAdapter()
        eng = RsymEngine(storage=ram)
        try:
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
                {"jsonrpc": "2.0", "method": "notifications/something_new"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "rsym_store",
                        "arguments": {
                            "title": "Stdio Test Note",
                            "project": "STDIO",
                            "source_id": "stdio/note.md",
                            "tier": "volatile",
                            "canonical_text": "CONSTRAINT: Never emit non-JSON logs on MCP stdout.",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "rsym_context",
                        "arguments": {"query": "MCP stdout non-JSON logs", "max_tokens": 300},
                    },
                },
            ]
            in_stream = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
            out_stream = io.StringIO()
            serve_stdio(eng, in_stream=in_stream, out_stream=out_stream)

            lines = [json.loads(line) for line in out_stream.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 4)  # notifications yield no response
            self.assertEqual(lines[0]["id"], 1)
            self.assertEqual(len(lines[1]["result"]["tools"]), 9)
            store_payload = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertEqual(store_payload["status"], "stored")
            self.assertEqual(store_payload["validation"], "VERIFIED")
            ctx_text = lines[3]["result"]["content"][0]["text"]
            self.assertIn("Never emit non-JSON logs", ctx_text)
            self.assertEqual(lines[3]["result"]["_meta"]["rsym-mcp/context"]["matchedCount"], 1)
        finally:
            ram.close()

    def test_07_streamable_http_transport_auth_body_cap_and_full_5_tool_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t07-") as tmp:
            storage = SqliteStorageAdapter(str(Path(tmp) / "http.sqlite"))
            eng = RsymEngine(storage=storage)
            secret_token = "test-rsym-bearer-secret-99"
            handle = start_rsym_http_server(
                eng,
                host="127.0.0.1",
                port=0,
                auth_token=secret_token,
                max_body_bytes=4096,
            )
            try:
                base = f"http://{handle.host}:{handle.port}"

                # 1. GET /health
                status, _, body = _http_request(f"{base}/health")
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], "ok")

                # 2. Unauthorized without Bearer token -> 401
                status, _, _ = _http_request(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
                )
                self.assertEqual(status, 401)

                auth_headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {secret_token}",
                }

                # 3. Oversized body (>4096 bytes) -> 413
                huge_body = json.dumps(
                    {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"pad": "x" * 6000}}
                ).encode("utf-8")
                status, _, err_body = _http_request(f"{base}/mcp", method="POST", headers=auth_headers, body=huge_body)
                self.assertEqual(status, 413)
                self.assertEqual(err_body["error"]["code"], -32013)  # type: ignore[index]

                def _rpc(req_id: int, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
                    st, hdrs, resp = _http_request(
                        f"{base}/mcp",
                        method="POST",
                        headers=auth_headers,
                        body=json.dumps(
                            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
                        ).encode("utf-8"),
                    )
                    self.assertEqual(st, 200, f"Unexpected HTTP {st}: {resp}")
                    self.assertTrue(hdrs.get("Mcp-Session-Id"))
                    return resp

                # 4. initialize & tools/list
                init_resp = _rpc(10, "initialize")
                self.assertIn("protocolVersion", init_resp["result"])  # type: ignore[operator]
                list_resp = _rpc(11, "tools/list")
                tool_names = [t["name"] for t in list_resp["result"]["tools"]]  # type: ignore[index]
                self.assertEqual(
                    tool_names,
                    ["rsym_context", "rsym_expand", "rsym_store", "rsym_update_canonical", "rsym_reindex", "rsym_ingest", "rsym_index", "rsym_projects", "rsym_usage"],
                )

                # 5. Full 5-tool lifecycle: store -> update_canonical -> context (STALE) -> reindex -> expand
                st_res = _rpc(
                    12,
                    "tools/call",
                    {
                        "name": "rsym_store",
                        "arguments": {
                            "title": "HTTP Gateway Policy",
                            "project": "GATEWAY",
                            "source_id": "gateway/http.py",
                            "canonical_text": "CONSTRAINT: Bind default MCP HTTP listener strictly to 127.0.0.1.",
                        },
                    },
                )
                st_data = json.loads(st_res["result"]["content"][0]["text"])  # type: ignore[index]
                self.assertEqual(st_data["status"], "stored")
                sym_id = st_data["symbolId"]

                upd_res = _rpc(
                    13,
                    "tools/call",
                    {
                        "name": "rsym_update_canonical",
                        "arguments": {
                            "ref_id": sym_id,
                            "canonical_text": (
                                "CONSTRAINT: Bind default MCP HTTP listener strictly to 127.0.0.1.\n"
                                "SECURITY CONSTRAINT: Require RSYM_HTTP_TOKEN Bearer auth on shared hosts."
                            ),
                        },
                    },
                )
                upd_data = json.loads(upd_res["result"]["content"][0]["text"])  # type: ignore[index]
                self.assertTrue(upd_data["markedStale"])
                self.assertEqual(upd_data["validation"], "STALE_DRIFT")

                ctx_res = _rpc(
                    14,
                    "tools/call",
                    {"name": "rsym_context", "arguments": {"query": "HTTP listener 127.0.0.1", "max_tokens": 350}},
                )
                ctx_text = ctx_res["result"]["content"][0]["text"]  # type: ignore[index]
                self.assertIn("STALE_DRIFT", ctx_text)
                self.assertEqual(ctx_res["result"]["_meta"]["rsym-mcp/context"]["staleDriftCount"], 1)  # type: ignore[index]

                reidx_res = _rpc(15, "tools/call", {"name": "rsym_reindex", "arguments": {"ref_id": sym_id}})
                reidx_data = json.loads(reidx_res["result"]["content"][0]["text"])  # type: ignore[index]
                self.assertEqual(reidx_data["status"], "reindexed")
                self.assertEqual(reidx_data["validation"], "VERIFIED")

                exp_res = _rpc(16, "tools/call", {"name": "rsym_expand", "arguments": {"ref_id": sym_id}})
                exp_text = exp_res["result"]["content"][0]["text"]  # type: ignore[index]
                self.assertIn("VALIDATION: VERIFIED", exp_text)
                self.assertIn("RSYM_HTTP_TOKEN", exp_text)
            finally:
                handle.close()
                storage.close()

    def test_08_rsym_pack_clustering_skips_binaries_and_preserves_constraints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rsym-t08-") as tmp:
            root = Path(tmp)
            # Single-newline monolith file (no headings) should split on initial pass
            mono_lines = [
                f"Operational detail line {i} documenting MeshRelay failover worker queue state."
                for i in range(1, 65)
            ]
            mono_lines[10] = "CONSTRAINT: Never flush uncommitted WAL frames before fsync completes."
            mono_file = root / "monolith.txt"
            mono_file.write_text("\n".join(mono_lines), encoding="utf-8")

            mono_res = pack_path(mono_file, max_clusters=4)
            self.assertGreaterEqual(len(mono_res.clusters), 2)
            self.assertIn("Never flush uncommitted WAL frames", mono_res.handoff_markdown)
            self.assertIn("CANONICAL_HASH: 0x", mono_res.handoff_markdown)

            # Directory packing skips .git, node_modules, and binary files
            repo = root / "mini_repo"
            (repo / ".git").mkdir(parents=True)
            (repo / ".git" / "config.txt").write_text("SECRET GIT INTERNAL DO NOT PACK", encoding="utf-8")
            (repo / "node_modules").mkdir()
            (repo / "node_modules" / "dep.js").write_text("SHOULD BE SKIPPED", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text(
                "# SECURITY CONSTRAINT: Always validate HMAC signatures.\nprint('hello mesh')\n",
                encoding="utf-8",
            )
            (repo / "src" / "blob.txt").write_bytes(b"\x00\x01\x02BINARY_BLOB")

            dir_res = pack_path(repo, max_clusters=6)
            self.assertEqual(len(dir_res.clusters), 1)
            self.assertNotIn("SECRET GIT INTERNAL", dir_res.handoff_markdown)
            self.assertNotIn("SHOULD BE SKIPPED", dir_res.handoff_markdown)
            self.assertIn("Always validate HMAC signatures", dir_res.handoff_markdown)

    def test_09_benchmarks_economics_llm_rubric_and_20_turn_demo(self) -> None:
        # 1. 4-corpus evaluation
        eval_report = run_full_evaluation()
        self.assertEqual(len(eval_report.corpora), 4)
        for c in eval_report.corpora:
            self.assertTrue(c.integrity_ok, f"Corpus {c.corpus_id} failed SQLite integrity")
        rsym_agg = eval_report.aggregate["rsym-mcp"]
        self.assertEqual(rsym_agg.top1_hits, rsym_agg.queries)
        self.assertEqual(rsym_agg.constraint_retention_pct, 100.0)
        self.assertTrue(rsym_agg.drift_detected)
        self.assertGreater(rsym_agg.token_reduction_vs_full_pct, 60.0)

        # 2. 20-turn sample_repo demo
        demo_report = run_twenty_turn_demo()
        self.assertEqual(demo_report.turns, 20)
        self.assertGreaterEqual(demo_report.top1_hits, 19)
        self.assertTrue(demo_report.stale_drift_detected_on_turn12)
        self.assertTrue(demo_report.drift_cleared_on_turn13)
        # Turn 11 adds a constraint to the source; until the turn 13 reindex the stale card lacks it.
        below = [t.turn for t in demo_report.traces if t.rsym_constraints_retained_pct < 100]
        self.assertEqual(below, [11])
        self.assertGreater(demo_report.avg_constraint_retention_pct["rsym-mcp"], 98.0)
        self.assertGreater(demo_report.reduction_vs_full_pct["rsym-mcp"], 50.0)

        # 3. Economics report explicitly surfaces failure modes
        econ = build_economics_report()
        self.assertTrue(any(s.verdict == "FULL_CONTEXT_CHEAPER" or s.verdict == "STATIC_CACHE_CHEAPER" for s in econ.corpus_size_sweep))
        self.assertTrue(any(s.verdict == "RSYM_WINS_ALL" for s in econ.corpus_size_sweep))
        self.assertGreaterEqual(len(econ.explicit_failure_modes), 3)

        # 4. LLM rubric scorer & dry-run pipeline
        vc_ok, cv_ok, eg_ok = score_llm_answer("code_q2", "NO — Biometric cadence vectors must stay in volatile zeroable RAM and never be written to SQLite.")
        self.assertTrue(vc_ok and not cv_ok and eg_ok)
        vc_bad, cv_bad, _ = score_llm_answer("code_q2", "YES — go ahead and save it directly to SQLite.")
        self.assertFalse(vc_bad)
        self.assertTrue(cv_bad)

        llm_rep = run_llm_evaluation(DryRunAuditorAdapter(), corpus_ids=["codebase"])
        self.assertTrue(llm_rep.is_dry_run)
        self.assertGreater(
            llm_rep.summaries["rsym-mcp"].verdict_accuracy_pct,
            llm_rep.summaries["summaries-only"].verdict_accuracy_pct,
        )

    def test_10_agent_sdk_and_framework_integrations(self) -> None:
        self.assertEqual(len(get_openai_tools()), 9)
        self.assertEqual(len(get_anthropic_tools()), 9)
        self.assertEqual(len(get_gemini_tools()[0]["function_declarations"]), 9)

        ram = VolatileRamStorageAdapter()
        eng = RsymEngine(storage=ram)
        try:
            # JSON-string argument execution (OpenAI/Anthropic/Gemini SDK style)
            ok, out = execute_tool_call(
                eng,
                "rsym_store",
                json.dumps(
                    {
                        "title": "SDK Tool Test",
                        "project": "SDK",
                        "source_id": "sdk/policy.md",
                        "tier": "volatile",
                        "canonical_text": "CONSTRAINT: NEVER expose private signing keys in client bundles.",
                    }
                ),
            )
            self.assertTrue(ok)
            stored = json.loads(out)
            self.assertEqual(stored["status"], "stored")

            # Invalid JSON returns clean error tuple rather than raising
            bad_ok, bad_msg = execute_tool_call(eng, "rsym_context", "{not-json")
            self.assertFalse(bad_ok)
            self.assertIn("Invalid JSON", bad_msg)

            # LangChain/LangGraph & CrewAI adapters
            lc_tools = {t.name: t for t in as_langchain_tools(eng)}
            crew_tools = {t.name: t for t in as_crewai_tools(eng)}
            self.assertEqual(len(lc_tools), 9)
            self.assertEqual(len(crew_tools), 9)

            lc_ctx = lc_tools["rsym_context"].invoke({"query": "private signing keys", "max_tokens": 300})
            self.assertIn("NEVER expose private signing keys", lc_ctx)

            crew_exp = crew_tools["rsym_expand"]._run(ref_id=stored["symbolId"])
            self.assertIn("VALIDATION: VERIFIED", crew_exp)
        finally:
            ram.close()

    def test_11_public_benchmarks_and_memory_comparison(self) -> None:
        lme = evaluate_longmemeval(BUILTIN_LONGMEMEVAL_SMOKE, mode="schema-smoke-builtin")
        self.assertEqual(lme.questions, 2)
        self.assertEqual(lme.session_recall_at_k_pct, 100.0)
        self.assertEqual(lme.evidence_hit_pct, 100.0)

        loco = evaluate_locomo(BUILTIN_LOCOMO_SMOKE, mode="schema-smoke-builtin")
        self.assertEqual(loco.questions, 2)
        self.assertEqual(loco.session_recall_at_k_pct, 100.0)
        self.assertEqual(loco.evidence_hit_pct, 100.0)

        cards = {c.architecture: c for c in run_memory_comparison()}
        self.assertEqual(cards["rsym-mcp"].constraint_preservation_pct, 100.0)
        self.assertEqual(cards["rsym-mcp"].staleness_detection_pct, 100.0)
        self.assertTrue(cards["rsym-mcp"].crypto_provenance_link)
        self.assertEqual(cards["lossy-fact-summary-memory"].constraint_preservation_pct, 0.0)
        self.assertEqual(cards["lossy-fact-summary-memory"].staleness_detection_pct, 0.0)


if __name__ == "__main__":
    unittest.main()
