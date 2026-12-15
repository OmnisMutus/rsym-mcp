"""CLI entry point for rsym-mcp (supports stdio and Streamable HTTP transports)."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

from .engine import RsymEngine
from .extractors import DeterministicExtractor, OllamaExtractor
from .http_server import start_rsym_http_server
from .stdio_server import serve_stdio
from .storage_ram import VolatileRamStorageAdapter
from .storage_sqlite import SqliteStorageAdapter
from .types import StorageAdapter


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rsym-mcp",
        description="Model-independent progressive-disclosure MCP memory server (stdio or Streamable HTTP).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.environ.get("RSYM_TRANSPORT", "stdio"),
        help="MCP transport mode (default: stdio).",
    )
    parser.add_argument(
        "--storage",
        choices=("sqlite", "ram"),
        default=os.environ.get("RSYM_STORAGE", "sqlite"),
        help="Primary storage backend (default: sqlite).",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("RSYM_DB_PATH", str(Path.home() / ".rsym" / "memory.db")),
        help="SQLite memory file when --storage sqlite; rsym-ingest and rsym-reminder use the same "
        "default (default: $RSYM_DB_PATH or ~/.rsym/memory.db).",
    )
    parser.add_argument(
        "--extractor",
        choices=("deterministic", "ollama"),
        default=os.environ.get("RSYM_EXTRACTOR", "deterministic"),
        help="Write-time card extractor (default: deterministic).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("RSYM_HTTP_HOST", "127.0.0.1"),
        help="Bind host for --transport http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("RSYM_HTTP_PORT", "3847")),
        help="Bind port for --transport http (default: 3847).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Merge the search indexes and VACUUM the --db file, print its size before and after, and exit. "
        "Other servers' writes wait while it runs (a few seconds on a 200 MB file).",
    )
    args = parser.parse_args(argv)

    if args.compact:
        if args.storage != "sqlite":
            parser.error("--compact needs --storage sqlite")
        if not Path(args.db).is_file():
            parser.error(f"--compact: no database at {args.db}")
        store = SqliteStorageAdapter(str(args.db))
        try:
            before, after = store.compact()
        finally:
            store.close()
        print(f"[rsym-mcp] Compacted {args.db}: {before / 1e6:.1f} MB -> {after / 1e6:.1f} MB")
        return 0

    volatile_ram = VolatileRamStorageAdapter(allows_durable=(args.storage == "ram"))
    primary_storage: StorageAdapter
    if args.storage == "ram":
        primary_storage = volatile_ram
    else:
        db_path = Path(args.db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        primary_storage = SqliteStorageAdapter(str(db_path))

    extractor = OllamaExtractor() if args.extractor == "ollama" else DeterministicExtractor()
    engine = RsymEngine(
        storage=primary_storage,
        volatile_storage=volatile_ram,
        extractor=extractor,
    )

    try:
        if args.transport == "http":
            engine.allow_path_ingest = os.environ.get("RSYM_HTTP_ALLOW_INGEST") == "1"
            handle = start_rsym_http_server(engine, host=args.host, port=args.port)
            sys.stderr.write(
                f"[rsym-mcp] Ready on Streamable HTTP {handle.url} "
                f"(health=http://{handle.host}:{handle.port}/health, storage={primary_storage.kind}, extractor={extractor.name})\n"
            )
            sys.stderr.flush()

            stop_requested = False

            def _handle_sig(_signum: int, _frame: object) -> None:
                nonlocal stop_requested
                stop_requested = True

            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)

            try:
                while not stop_requested:
                    time.sleep(0.2)
            finally:
                handle.close()
            return 0

        sys.stderr.write(
            f"[rsym-mcp] Ready on stdio (storage={primary_storage.kind}, volatile_ram=enabled, extractor={extractor.name})\n"
        )
        sys.stderr.flush()
        serve_stdio(engine)
        return 0
    finally:
        primary_storage.close()
        volatile_ram.close()


if __name__ == "__main__":
    raise SystemExit(main())
