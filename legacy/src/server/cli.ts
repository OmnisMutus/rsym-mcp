#!/usr/bin/env node
import { mkdirSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { RsymEngine } from '../core/engine.js';
import { DeterministicExtractor, OllamaExtractor } from '../core/extractors.js';
import { SqliteStorageAdapter } from '../storage/sqlite.js';
import { VolatileRamStorageAdapter } from '../storage/volatileRam.js';
import { createRsymMcpServer } from './mcpServer.js';

function parseArg(flag: string, fallback?: string): string | undefined {
  const idx = process.argv.indexOf(flag);
  if (idx !== -1 && idx + 1 < process.argv.length) {
    return process.argv[idx + 1];
  }
  return fallback;
}

async function main(): Promise<void> {
  const storageMode = parseArg('--storage', process.env.RSYM_STORAGE ?? 'sqlite');
  const dbPath = parseArg(
    '--db',
    process.env.RSYM_DB_PATH ?? join(homedir(), '.rsym', 'memory.db')
  )!;
  const extractorMode = parseArg('--extractor', process.env.RSYM_EXTRACTOR ?? 'deterministic');

  const volatileRam = new VolatileRamStorageAdapter({ allowsDurable: storageMode === 'ram' });

  let primaryStorage;
  if (storageMode === 'ram') {
    primaryStorage = volatileRam;
  } else {
    mkdirSync(dirname(dbPath), { recursive: true });
    primaryStorage = new SqliteStorageAdapter(dbPath);
  }

  const extractor =
    extractorMode === 'ollama' ? new OllamaExtractor() : new DeterministicExtractor();

  const engine = new RsymEngine({
    storage: primaryStorage,
    volatileStorage: volatileRam,
    extractor,
  });

  const server = createRsymMcpServer(engine);
  const transport = new StdioServerTransport();
  await server.connect(transport);

  process.stderr.write(
    `[rsym-mcp] Ready on stdio (storage=${primaryStorage.kind}${storageMode === 'sqlite' ? ` db=${dbPath}` : ''}, volatile_ram=enabled, extractor=${extractor.name})\n`
  );
  process.stderr.write('[rsym-mcp] This TypeScript server is deprecated; use the Python package (pip install rsym-mcp).\n');
}

main().catch((err) => {
  process.stderr.write(`[rsym-mcp] Fatal startup error: ${String(err)}\n`);
  process.exit(1);
});
