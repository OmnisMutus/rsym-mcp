"""Tests for secret scrubbing (scrub_pii) and its surfacing in rsym-ingest."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rsym_mcp import (  # noqa: E402
    RsymContextRequest,
    RsymEngine,
    SqliteStorageAdapter,
    dispatch_tool_call,
    ingest_path,
    scrub_pii,
)
from rsym_mcp.ingest import format_report  # noqa: E402

FAKE_SK = "sk-" + "Ab3dEf6hIj9lMn2pQr5tUv8x"  # has digits, 24 chars after prefix
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7"
FAKE_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkw" + "." + "SflKxwRJSMeKKF2QT4fwpMeJf36"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAfakefakefake\nZmFrZWtleWRhdGE=\n-----END RSA PRIVATE KEY-----"


class TestSecretPatterns(unittest.TestCase):
    def _gone(self, text: str, secret: str, placeholder: str) -> None:
        out, n = scrub_pii(text)
        self.assertNotIn(secret, out)
        self.assertIn(placeholder, out)
        self.assertGreaterEqual(n, 1)

    def test_pem_block(self) -> None:
        out, n = scrub_pii(f"before\n{PEM}\nafter")
        self.assertNotIn("MIIEow", out)
        self.assertNotIn("BEGIN", out)
        self.assertIn("[PRIVATE_KEY_REDACTED]", out)
        self.assertTrue(out.startswith("before\n") and out.endswith("\nafter"))
        self.assertEqual(n, 1)

    def test_prefixed_keys(self) -> None:
        self._gone(f"key {FAKE_SK} end", FAKE_SK, "[SECRET_REDACTED]")
        for tok in (
            "sk-ant-" + "api03-abcdefghijklmnopqr",
            "sk_live_" + "abcdefghijklmnopqr",
            "rk_live_" + "abcdefghijklmnopqr",
            "pk_test_" + "abcdefghijklmnopqr",
            "sk-proj-" + "abcdefghijklmnopqr",
        ):
            self._gone(f"k={tok}", tok, "[SECRET_REDACTED]")

    def test_github(self) -> None:
        self._gone(f"x {FAKE_GH}", FAKE_GH, "[SECRET_REDACTED]")
        pat = "github_pat_" + "11ABCDEFG0abcdefghijkl_mnop"
        self._gone(f"x {pat}", pat, "[SECRET_REDACTED]")

    def test_slack(self) -> None:
        tok = "xoxb-" + "1234567890-abcdefghij"
        self._gone(f"x {tok}", tok, "[SECRET_REDACTED]")

    def test_google(self) -> None:
        tok = "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"
        self._gone(f"x {tok}", tok, "[SECRET_REDACTED]")

    def test_aws(self) -> None:
        self._gone(f"id {FAKE_AWS}", FAKE_AWS, "[SECRET_REDACTED]")
        self._gone("id ASIA" + "ABCDEFGHIJKLMNOP", "ASIAABCDEFGHIJKLMNOP", "[SECRET_REDACTED]")

    def test_jwt(self) -> None:
        self._gone(f"t {FAKE_JWT}", FAKE_JWT, "[SECRET_REDACTED]")

    def test_bearer(self) -> None:
        tok = "abcdef0123456789ABCDEF.xyz"
        out, _ = scrub_pii(f"Authorization: bearer {tok}")
        self.assertNotIn(tok, out)
        self.assertIn("Bearer [SECRET_REDACTED]", out)

    def test_env_line(self) -> None:
        out, n = scrub_pii("A=1\nAPI_TOKEN=supersecretvalue1234\nDB_PASSWORD: hunter2hunter2\nB=2")
        self.assertNotIn("supersecretvalue1234", out)
        self.assertNotIn("hunter2hunter2", out)
        self.assertIn("API_TOKEN=[SECRET_REDACTED]", out)
        self.assertIn("DB_PASSWORD: [SECRET_REDACTED]", out)
        self.assertIn("A=1\n", out)
        self.assertEqual(n, 2)

    def test_env_line_bare_key_names(self) -> None:
        for key in ("API_KEY", "PASSWORD", "TOKEN", "SECRET", "ACCESS_KEY", "PRIVATE_KEY"):
            out, n = scrub_pii(f"{key}=abcd1234efgh5678")
            self.assertEqual(out, f"{key}=[SECRET_REDACTED]", key)
            self.assertEqual(n, 1, key)

    def test_env_line_leaves_code_paths_and_substitutions(self) -> None:
        for line in (
            'SECRET_FILES = frozenset(',
            'SECRET_EXTS = frozenset({".pem"})',
            'DEFAULT_TOKEN_FILE = r"C:\\Users\\someone\\token.txt"',
            'export AGENTBASE_API_KEY="$(openssl rand -hex 32)"',
            'export RSYM_HTTP_TOKEN="${TOKEN_FROM_VAULT}"',
        ):
            out, n = scrub_pii(line)
            self.assertEqual((out, n), (line, 0), line)

    def test_quoted_assignment(self) -> None:
        out, _ = scrub_pii('password = "hunter2hunter2"')
        self.assertEqual(out, 'password = "[SECRET_REDACTED]"')
        out, _ = scrub_pii('{"client_secret": "abcd1234efgh"}')
        self.assertEqual(out, '{"client_secret": "[SECRET_REDACTED]"}')
        out, _ = scrub_pii("apikey='abcdefgh12345'")
        self.assertEqual(out, "apikey='[SECRET_REDACTED]'")

    def test_more_token_formats(self) -> None:
        for tok in ("hf_" + "aB3" * 11, "npm_" + "aB3" * 12, "glpat-" + "aB3" * 7, "pypi-" + "AgEI" + "x9" * 30):
            self._gone(f"x {tok} y", tok, "[SECRET_REDACTED]")

    def test_password_in_url(self) -> None:
        out, n = scrub_pii("DSN postgres://admin:S3cretPass99@localhost:5432/app")
        self.assertEqual((out, n), ("DSN postgres://admin:[SECRET_REDACTED]@localhost:5432/app", 1))
        self.assertEqual(scrub_pii("redis://:pw12345@cache.example.com")[0], "redis://:[SECRET_REDACTED]@cache.example.com")

    def test_unquoted_yaml_and_ini(self) -> None:
        for line, want in (
            ("password: hunter2hunter2", "password: [SECRET_REDACTED]"),
            ("  db_password = correcthorse99", "  db_password = [SECRET_REDACTED]"),
            ("- api-key: abcd1234efgh  # prod", "- api-key: [SECRET_REDACTED]  # prod"),
        ):
            self.assertEqual(scrub_pii(f"a: 1\n{line}\nb: 2"), (f"a: 1\n{want}\nb: 2", 1), line)

    def test_phone_numbers(self) -> None:
        for text, want in (
            ("call (415) 555-0123 now", "call [PHONE_REDACTED] now"),
            ("415-555-0123", "[PHONE_REDACTED]"),
            ("+1 415.555.0123.", "[PHONE_REDACTED]."),
            ("+14155550123", "[PHONE_REDACTED]"),
            ('"phone_number": "4155550123"', '"phone_number": "[PHONE_REDACTED]"'),
            ("Call us at 4155550123", "Call us at [PHONE_REDACTED]"),
        ):
            self.assertEqual(scrub_pii(text), (want, 1), text)

    def test_idempotent(self) -> None:
        once, _ = scrub_pii(
            f'API_TOKEN=supersecretvalue1234\npassword = "hunter2hunter2"\npassword: hunter2hunter2\n'
            f"postgres://a:S3cretPass99@db.example.com/x\nphone 4155550123\n{PEM}"
        )
        twice, n = scrub_pii(once)
        self.assertEqual(once, twice)
        self.assertEqual(n, 0)


class TestNoFalsePositives(unittest.TestCase):
    def test_survivors(self) -> None:
        samples = [
            "digest " + "0123456789abcdef" * 4,  # 64 hex
            "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
            "id 123e4567-e89b-12d3-a456-426614174000",
            "skip_unchanged_records",
            "pk_lookup_table_value",
            "sk_learn_style_model_name",
            "tokenize_index_terms",
            "token = get_token()",
            "password: str",
            "secret=args.secret",
            "API_KEY=${API_KEY}",
            "API_KEY=os.environ['API_KEY']",
            "Plain prose about tokens, passwords and secrets in the design doc.",
            # Bare digits are timestamps and ids, not phone numbers.
            '{"created": 1700000000, "id": 4155550123}',
            "telemetry: 1700000000",
            "run-1700000000-123-456-7890",
            "100\n200\n3000",
            "value 0.4155550123",
            "git@github.com:owner/repo.git",
            "https://example.com:8080/a@b",
            "postgres://user:${DB_PASSWORD}@localhost/app",
            "max_tokens: 40000000",
            "token = tokens.next2",
            "token = token_12345",
            "secret: string",
            "api_key = config.api_key_2",
        ]
        for text in samples:
            out, n = scrub_pii(text)
            self.assertEqual(out, text, text)
            self.assertEqual(n, 0, text)


class TestIngestRedactions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rsym-secrets-")
        self.tmp = Path(self._tmp.name)
        self.corpus = self.tmp / "corpus"
        self.corpus.mkdir()
        (self.corpus / "notes.md").write_text(
            f"# Notes\nThe deploy uses a vault. Rotation happens weekly.\nkey: {FAKE_SK}\n{PEM}\n", encoding="utf-8"
        )
        (self.corpus / "clean.md").write_text("# Clean\nNothing to hide here at all.\n", encoding="utf-8")
        self.storage = SqliteStorageAdapter(str(self.tmp / "mem.sqlite"))
        self.engine = RsymEngine(storage=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_end_to_end(self) -> None:
        report = ingest_path(self.engine, self.corpus, storage=self.storage)
        self.assertGreater(report.redactions, 0)
        self.assertEqual(report.redacted_files, ["notes.md"])
        text = format_report(report)
        self.assertIn("redacted (secrets, emails, phones):", text)
        self.assertIn("notes.md", text)

        notes = next(r for r in report.records if r.rel_path == "notes.md")
        res = self.engine.expand(notes.source_id)
        self.assertTrue(res.ok)
        self.assertNotIn(FAKE_SK, res.canonical.canonical_text)
        self.assertNotIn("MIIEow", res.canonical.canonical_text)
        self.assertIn("[PRIVATE_KEY_REDACTED]", res.canonical.canonical_text)

        ctx = self.engine.context(RsymContextRequest(query=FAKE_SK))
        # The query is echoed back, so check hits rather than the whole payload.
        self.assertEqual(ctx.matched_count, 0)
        self.assertEqual(ctx.symbol_refs, [])
        out = dispatch_tool_call(self.engine, "rsym_context", {"query": "vault rotation weekly"})
        self.assertNotIn(FAKE_SK, str(out))
        self.assertNotIn("MIIEow", str(out))

    def test_dry_run_reports_redactions(self) -> None:
        report = ingest_path(self.engine, self.corpus, storage=self.storage, dry_run=True)
        self.assertGreater(report.redactions, 0)
        self.assertEqual(report.redacted_files, ["notes.md"])

    def test_clean_corpus_prints_no_redaction_line(self) -> None:
        (self.corpus / "notes.md").unlink()
        report = ingest_path(self.engine, self.corpus, storage=self.storage)
        self.assertEqual(report.redactions, 0)
        self.assertNotIn("redacted (secrets", format_report(report))

    def test_reingest_is_unchanged(self) -> None:
        ingest_path(self.engine, self.corpus, storage=self.storage)
        again = ingest_path(self.engine, self.corpus, storage=self.storage)
        self.assertEqual(again.count("unchanged"), len(again.records))
        self.assertEqual(again.count("stored") + again.count("updated"), 0)
        self.assertGreater(again.redactions, 0)


if __name__ == "__main__":
    unittest.main()
