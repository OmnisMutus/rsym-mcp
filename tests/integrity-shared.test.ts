import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { RsymEngine } from '../src/core/engine.js';
import { SqliteStorageAdapter } from '../src/storage/sqlite.js';

async function store(storage: SqliteStorageAdapter, name: string, text: string): Promise<string> {
  const res = await new RsymEngine({ storage }).store({
    title: name,
    project: 'SHARED',
    sourceId: `${name}.md`,
    canonicalText: `Notes: ${text}`,
  });
  assert.equal(res.ok, true, res.error);
  return res.canonical!.id;
}

function tempDb(): { dir: string; file: string } {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsym-shared-'));
  return { dir, file: path.join(dir, 'm.sqlite') };
}

test('checkIntegrity: other programs writing to the file is not reported as damage', async () => {
  const { dir, file } = tempDb();
  const server = new SqliteStorageAdapter(file);
  try {
    await store(server, 'one', 'walrus habitat on the coast');
    assert.equal(server.checkIntegrity().ok, true);
    for (let round = 0; round < 3; round++) {
      const other = new SqliteStorageAdapter(file);
      await store(other, 'one', `narwhal habitat round ${round}`);
      const gone = await store(other, 'two', 'penguin colony on the ice');
      other.deleteByCanonicalId(gone);
      other.close();
      const report = server.checkIntegrity();
      assert.equal(report.sqliteIntegrity, 'ok', report.issues.join('; '));
      assert.equal(report.ok, true, report.issues.join('; '));
    }
  } finally {
    server.close();
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* Windows may hold the file briefly */ }
  }
});

test('checkIntegrity: real index damage is still reported', async () => {
  const { dir, file } = tempDb();
  const server = new SqliteStorageAdapter(file);
  try {
    await store(server, 'one', 'walrus habitat on the coast');
    const raw = new DatabaseSync(file, { defensive: false } as never);
    // Drop the index's stored segments (ids 1 and 10 are its bookkeeping rows).
    const res = raw.prepare('DELETE FROM symbolic_fts_data WHERE id > 10').run();
    raw.close();
    assert.ok(Number(res.changes) > 0);
    const report = server.checkIntegrity();
    assert.equal(report.ok, false);
    assert.match(report.issues.join(' '), /integrity_check reported/);
  } finally {
    server.close();
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* Windows may hold the file briefly */ }
  }
});

test('checkIntegrity: an in-memory database can be checked', async () => {
  const storage = new SqliteStorageAdapter(':memory:');
  try {
    await store(storage, 'one', 'walrus habitat on the coast');
    const report = storage.checkIntegrity();
    assert.equal(report.ok, true, report.issues.join('; '));
  } finally {
    storage.close();
  }
});
