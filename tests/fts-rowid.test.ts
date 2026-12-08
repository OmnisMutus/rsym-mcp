import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { RsymEngine } from '../src/core/engine.js';
import { FTS_ROWID_KEYED_META, SqliteStorageAdapter } from '../src/storage/sqlite.js';

// symbolic_fts rows keyed by symbolic_records rowid: realignment of old layouts, and writes that
// stay correct when an older build has written misaligned rows. Mirrors rsym-mcp/tests/test_fts_rowid.py.

async function storeCard(engine: RsymEngine, i: number, extra = ''): Promise<string> {
  const res = await engine.store({
    title: `Card ${i}`,
    project: 'FTSKEY',
    sourceId: `docs/card_${i}.md`,
    canonicalText: `Card ${i} covers topic zebra${i}. ${extra}\nCONSTRAINT: Keep card ${i} searchable.`,
  });
  assert.equal(res.ok, true);
  if (!res.ok) throw new Error('store failed');
  return res.canonical.id;
}

function misaligned(db: DatabaseSync): number {
  return Number(
    (
      db
        .prepare(
          `SELECT COUNT(*) AS n FROM symbolic_fts f
           WHERE NOT EXISTS (SELECT 1 FROM symbolic_records s WHERE s.rowid = f.rowid AND s.symbol_id = f.symbol_id)`
        )
        .get() as { n: number }
    ).n
  );
}

function rowsPerSymbol(db: DatabaseSync): number[] {
  return (
    db
      .prepare(
        `SELECT (SELECT COUNT(*) FROM symbolic_fts f WHERE f.symbol_id = s.symbol_id) AS n FROM symbolic_records s`
      )
      .all() as Array<{ n: number }>
  ).map((r) => Number(r.n));
}

const hits = (s: SqliteStorageAdapter, q: string): string[] => s.searchSymbolic(q).map((h) => h.symbolic.sourceId);

test('SQLite FTS rows keyed by rowid: old layout realigned on open; writes stay correct beside an older build', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rsym-ftskey-'));
  try {
    // A) Old layout: FTS5-chosen rowids, no marker. Opening realigns it.
    const oldPath = path.join(tmpDir, 'old.sqlite');
    let s = new SqliteStorageAdapter(oldPath);
    let engine = new RsymEngine({ storage: s });
    const ids: string[] = [];
    for (let i = 0; i < 12; i++) ids.push(await storeCard(engine, i));
    s.close();

    let raw = new DatabaseSync(oldPath);
    raw.exec(`
      CREATE TEMP TABLE keep AS SELECT symbol_id, project, source_id, title, rendered_block, index_terms FROM symbolic_fts;
      DELETE FROM symbolic_fts;
      INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
        SELECT 1000 + ROW_NUMBER() OVER (ORDER BY symbol_id DESC), symbol_id, project, source_id, title, rendered_block, index_terms
        FROM keep;
    `);
    raw.prepare('DELETE FROM rsym_meta WHERE key = ?').run(FTS_ROWID_KEYED_META);
    assert.equal(misaligned(raw), 12);
    raw.close();

    s = new SqliteStorageAdapter(oldPath);
    raw = new DatabaseSync(oldPath);
    try {
      const marker = raw.prepare('SELECT value FROM rsym_meta WHERE key = ?').get(FTS_ROWID_KEYED_META) as {
        value: string;
      };
      assert.equal(marker.value, '1');
      assert.equal(misaligned(raw), 0);
      assert.equal(s.checkIntegrity().ok, true);

      engine = new RsymEngine({ storage: s });
      await storeCard(engine, 3, 'Now also about walrus.');
      assert.equal(s.deleteByCanonicalId(ids[5]!), true);
      await storeCard(engine, 99);
      assert.deepEqual(hits(s, 'walrus'), ['docs/card_3.md']);
      assert.deepEqual(hits(s, 'zebra5'), []);
      assert.deepEqual(hits(s, 'zebra99'), ['docs/card_99.md']);
      assert.equal(misaligned(raw), 0);
      assert.deepEqual(rowsPerSymbol(raw), Array(12).fill(1));
      assert.equal(s.checkIntegrity().ok, true);
    } finally {
      raw.close();
      s.close();
    }

    // B) An older build re-saves card 2 the old way, landing on the rowid the next new card gets.
    const mixedPath = path.join(tmpDir, 'mixed.sqlite');
    s = new SqliteStorageAdapter(mixedPath);
    raw = new DatabaseSync(mixedPath);
    try {
      engine = new RsymEngine({ storage: s });
      const mixedIds: string[] = [];
      for (let i = 0; i < 6; i++) mixedIds.push(await storeCard(engine, i));

      const sym2 = (
        raw.prepare("SELECT symbol_id FROM symbolic_records WHERE source_id = 'docs/card_2.md'").get() as {
          symbol_id: string;
        }
      ).symbol_id;
      const nextRowid =
        Number((raw.prepare('SELECT MAX(rowid) AS m FROM symbolic_records').get() as { m: number }).m) + 1;
      const row = raw
        .prepare('SELECT project, source_id, title, rendered_block, index_terms FROM symbolic_fts WHERE symbol_id = ?')
        .get(sym2) as Record<string, string>;
      raw.prepare('DELETE FROM symbolic_fts WHERE symbol_id = ?').run(sym2);
      raw
        .prepare(
          `INSERT INTO symbolic_fts (rowid, symbol_id, project, source_id, title, rendered_block, index_terms)
           VALUES (?, ?, ?, ?, ?, ?, ?)`
        )
        .run(nextRowid, sym2, row.project!, row.source_id!, row.title!, row.rendered_block!, row.index_terms!);
      assert.equal(misaligned(raw), 1);

      await storeCard(engine, 50); // its rowid is taken by card 2's row
      await storeCard(engine, 2, 'Now also about narwhal.'); // card 2's row is not at its rowid
      assert.equal(s.deleteByCanonicalId(mixedIds[4]!), true);

      assert.deepEqual(rowsPerSymbol(raw), Array(6).fill(1));
      assert.deepEqual(hits(s, 'narwhal'), ['docs/card_2.md']);
      assert.deepEqual(hits(s, 'zebra50'), ['docs/card_50.md']);
      assert.deepEqual(hits(s, 'zebra4'), []);
      assert.equal(s.checkIntegrity().ok, true);

      assert.equal(s.recoverFtsIndex(), 6);
      assert.equal(misaligned(raw), 0);
    } finally {
      raw.close();
      s.close();
    }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
