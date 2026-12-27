#!/usr/bin/env node
import { readdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { basename, extname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { estimateBpeTokens } from '../core/dsl.js';
import { RsymEngine } from '../core/engine.js';
import { VolatileRamStorageAdapter } from '../storage/volatileRam.js';

const SKIP_DIRS = new Set([
  '.git',
  'node_modules',
  'dist',
  'build',
  '.next',
  '.cache',
  'coverage',
  '.venv',
  'venv',
  '__pycache__',
  '.idea',
  '.vscode',
  '.rsym',
]);

const SKIP_FILES = new Set([
  '.ds_store',
  'thumbs.db',
  'package-lock.json',
  'pnpm-lock.yaml',
  'yarn.lock',
  'bun.lockb',
  'cargo.lock',
]);

const BINARY_EXTS = new Set([
  '.png',
  '.jpg',
  '.jpeg',
  '.gif',
  '.webp',
  '.ico',
  '.bmp',
  '.pdf',
  '.zip',
  '.tar',
  '.gz',
  '.7z',
  '.rar',
  '.woff',
  '.woff2',
  '.ttf',
  '.otf',
  '.eot',
  '.mp3',
  '.mp4',
  '.mov',
  '.avi',
  '.wav',
  '.webm',
  '.exe',
  '.dll',
  '.so',
  '.dylib',
  '.wasm',
  '.db',
  '.sqlite',
  '.sqlite3',
  '.bin',
  '.pyc',
]);

const MAX_READABLE_FILES = 400;
const MAX_FILE_BYTES = 2 * 1024 * 1024;

export interface PackOptions {
  maxClusters?: number;
}

export interface PackClusterSummary {
  symbolId: string;
  sourceId: string;
  title: string;
  rawTokens: number;
  sha256: string;
}

export interface PackResult {
  sourceLabel: string;
  markdown: string;
  filesProcessed: number;
  filesSkipped: number;
  clustersCreated: number;
  rawTokens: number;
  packTokens: number;
  reductionPct: number;
  clusters: PackClusterSummary[];
}

interface CollectedFile {
  relPath: string;
  content: string;
}

interface ClusterDraft {
  title: string;
  project: string;
  sourceId: string;
  scope: string;
  canonicalText: string;
}

export function shouldSkipPackPath(relPath: string): boolean {
  const normalized = relPath.replace(/\\/g, '/').replace(/^\/+/, '');
  const parts = normalized.split('/').filter(Boolean);
  for (const part of parts.slice(0, -1)) {
    if (SKIP_DIRS.has(part.toLowerCase())) return true;
  }
  const fileName = (parts[parts.length - 1] ?? '').toLowerCase();
  if (!fileName || SKIP_DIRS.has(fileName) || SKIP_FILES.has(fileName)) return true;
  const ext = extname(fileName).toLowerCase();
  if (ext && BINARY_EXTS.has(ext)) return true;
  return false;
}

function slugifyId(input: string, maxLen = 36): string {
  const clean = input
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, maxLen);
  return clean || 'corpus_part';
}

function deriveProjectCode(title: string): string {
  const words = title
    .replace(/[^a-zA-Z0-9\s]+/g, ' ')
    .trim()
    .split(/\s+/)
    .filter((w) => w.length >= 2);
  if (words.length === 0) return 'CORPUS';
  if (words.length === 1) return words[0].toUpperCase().slice(0, 10);
  return `${words[0].slice(0, 4)}_${words[1].slice(0, 4)}`.toUpperCase();
}

function collectFilesFromDirectory(
  rootDir: string,
  currentDir: string,
  acc: CollectedFile[],
  counters: { skipped: number }
): void {
  const entries = readdirSync(currentDir, { withFileTypes: true }).sort((a, b) =>
    a.name.localeCompare(b.name)
  );

  for (const entry of entries) {
    const fullPath = join(currentDir, entry.name);
    const relPath = relative(rootDir, fullPath).replace(/\\/g, '/');

    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name.toLowerCase())) {
        counters.skipped += 1;
        continue;
      }
      collectFilesFromDirectory(rootDir, fullPath, acc, counters);
      continue;
    }

    if (!entry.isFile()) continue;

    if (shouldSkipPackPath(relPath)) {
      counters.skipped += 1;
      continue;
    }

    if (acc.length >= MAX_READABLE_FILES) {
      counters.skipped += 1;
      continue;
    }

    try {
      const st = statSync(fullPath);
      if (st.size === 0 || st.size > MAX_FILE_BYTES) {
        counters.skipped += 1;
        continue;
      }
      const rawBuf = readFileSync(fullPath);
      // Skip binary buffers containing NUL bytes
      if (rawBuf.includes(0)) {
        counters.skipped += 1;
        continue;
      }
      const content = rawBuf.toString('utf8').trim();
      if (content.length < 16) {
        counters.skipped += 1;
        continue;
      }
      acc.push({ relPath, content });
    } catch {
      counters.skipped += 1;
    }
  }
}

function splitTextByCharBudget(text: string, targetChars: number, maxParts: number): string[] {
  const clean = text.trim();
  if (!clean || maxParts <= 1 || clean.length <= targetChars) {
    return clean ? [clean] : [];
  }

  const splitByWords = (segment: string, limit: number): string[] => {
    const out: string[] = [];
    let cursor = 0;
    while (cursor < segment.length) {
      if (segment.length - cursor <= limit) {
        out.push(segment.slice(cursor).trim());
        break;
      }
      let cut = segment.lastIndexOf(' ', cursor + limit);
      if (cut <= cursor + Math.floor(limit * 0.45)) {
        cut = cursor + limit;
      }
      const piece = segment.slice(cursor, cut).trim();
      if (piece) out.push(piece);
      cursor = cut;
      while (cursor < segment.length && segment[cursor] === ' ') cursor += 1;
    }
    return out;
  };

  const splitLongLine = (line: string, limit: number): string[] => {
    const sentences = line.split(/(?<=[.!?])\s+/).filter((s) => s.trim().length > 0);
    if (sentences.length > 1) {
      const out: string[] = [];
      for (const s of sentences) {
        if (s.length <= limit) out.push(s);
        else out.push(...splitByWords(s, limit));
      }
      return out;
    }
    return splitByWords(line, limit);
  };

  const expandUnit = (unit: string): string[] => {
    const trimmed = unit.trim();
    if (!trimmed) return [];
    if (trimmed.length <= targetChars) return [trimmed];

    const lines = trimmed.split('\n').filter((l) => l.trim().length > 0);
    if (lines.length > 1) {
      const out: string[] = [];
      for (const line of lines) {
        if (line.length <= targetChars) out.push(line);
        else out.push(...splitLongLine(line, targetChars));
      }
      return out;
    }
    return splitLongLine(trimmed, targetChars);
  };

  const units: string[] = [];
  for (const para of clean.split(/\n{2,}/)) {
    units.push(...expandUnit(para));
  }
  if (units.length <= 1) return [clean];

  const chunks: string[] = [];
  let current = '';
  for (const unit of units) {
    if (
      current.length > 0 &&
      current.length + unit.length + 2 > targetChars &&
      chunks.length < maxParts - 1
    ) {
      chunks.push(current.trim());
      current = unit;
    } else {
      current = current ? `${current}\n${unit}` : unit;
    }
  }
  if (current.trim().length > 0) {
    chunks.push(current.trim());
  }
  return chunks;
}

function matchPlainTextHeading(trimmed: string): string | null {
  if (!trimmed || trimmed.length > 80) return null;
  if (/[,;(]$/.test(trimmed)) return null;

  const eqMatch = trimmed.match(/^={3,}\s*([^=]{3,72}?)\s*={3,}$/);
  if (eqMatch) return eqMatch[1].trim();

  const namedMatch = trimmed.match(
    /^(?:Chapter|CHAPTER|Section|SECTION|Part|PART|Appendix|APPENDIX|Module|MODULE|Phase|PHASE|Batch|BATCH|Act|ACT)\s+(?:\d+(?:\.\d+)*|[IVXLCDM]+|[A-Z](?:\.\d+)?)(?:\s*[:.\-–—]\s*(.+)|\s*)$/
  );
  if (!namedMatch) return null;

  const tail = (namedMatch[1] ?? '').trim();
  if (tail.length > 56 || /\b(?:let|for a|we have|is a|are the|if and only if)\b/i.test(tail)) {
    return null;
  }
  return trimmed;
}

function splitSingleFileIntoClusters(
  fileName: string,
  content: string,
  maxClusters: number
): ClusterDraft[] {
  const normalized = content.replace(/\r\n/g, '\n').trim();
  const lines = normalized.split('\n');
  const defaultTitle = basename(fileName, extname(fileName)) || fileName;

  const mdSections: Array<{ heading: string; body: string[] }> = [];
  const plainSections: Array<{ heading: string; body: string[] }> = [];

  let curMd: { heading: string; body: string[] } = { heading: defaultTitle, body: [] };
  let curPlain: { heading: string; body: string[] } = { heading: defaultTitle, body: [] };

  for (const line of lines) {
    const trimmed = line.trim();
    const mdMatch = trimmed.match(/^#{1,3}\s+(.+?)\s*$/);
    if (mdMatch) {
      if (curMd.body.join('\n').trim().length >= 32) {
        mdSections.push(curMd);
      }
      curMd = { heading: mdMatch[1].replace(/[`*]/g, '').trim(), body: [line] };
    } else {
      curMd.body.push(line);
    }

    const plainTitle = matchPlainTextHeading(trimmed);
    if (plainTitle) {
      if (curPlain.body.join('\n').trim().length >= 32) {
        plainSections.push(curPlain);
      }
      curPlain = { heading: plainTitle, body: [line] };
    } else {
      curPlain.body.push(line);
    }
  }
  if (curMd.body.join('\n').trim().length >= 16) mdSections.push(curMd);
  if (curPlain.body.join('\n').trim().length >= 16) plainSections.push(curPlain);

  let rawBuckets: Array<{ heading: string; count: number; text: string }> = [];

  const chosen =
    mdSections.length >= 2
      ? mdSections
      : plainSections.length >= 2
        ? plainSections
        : mdSections;

  if (chosen.length >= 2) {
    rawBuckets = chosen.map((s) => ({
      heading: s.heading,
      count: 1,
      text: s.body.join('\n').trim(),
    }));
  } else if (normalized.length > 2400 && maxClusters > 1) {
    const desiredParts = Math.min(maxClusters, Math.max(2, Math.ceil(normalized.length / 2800)));
    const targetChars = Math.max(1800, Math.ceil(normalized.length / desiredParts));
    const pieces = splitTextByCharBudget(normalized, targetChars, desiredParts);
    rawBuckets = pieces.map((piece, idx) => ({
      heading: pieces.length === 1 ? defaultTitle : `${fileName} — Part ${idx + 1}`,
      count: 1,
      text: piece,
    }));
  } else {
    rawBuckets = [{ heading: defaultTitle, count: 1, text: normalized }];
  }

  // Sub-split any oversized section when spare cluster slots remain
  if (rawBuckets.length < maxClusters && normalized.length > 3600) {
    const expanded: Array<{ heading: string; count: number; text: string }> = [];
    const targetParts = Math.min(maxClusters, Math.max(2, Math.ceil(normalized.length / 3200)));
    const maxSecChars = Math.max(2400, Math.ceil((normalized.length / targetParts) * 1.35));

    for (let i = 0; i < rawBuckets.length; i += 1) {
      const bucket = rawBuckets[i];
      const remainingOriginals = rawBuckets.length - i - 1;
      const spareSlots = Math.max(1, maxClusters - expanded.length - remainingOriginals);

      if (bucket.text.length > maxSecChars && spareSlots > 1) {
        const neededParts = Math.min(spareSlots, Math.max(2, Math.ceil(bucket.text.length / maxSecChars)));
        const subTargetChars = Math.max(1600, Math.ceil(bucket.text.length / neededParts));
        const pieces = splitTextByCharBudget(bucket.text, subTargetChars, neededParts);
        if (pieces.length >= 2) {
          pieces.forEach((piece, pIdx) => {
            expanded.push({
              heading: `${bucket.heading} (${pIdx + 1})`,
              count: 1,
              text: piece,
            });
          });
          continue;
        }
      }
      expanded.push(bucket);
    }
    rawBuckets = expanded;
  }

  // Merge excess sections evenly into <= maxClusters buckets (clean count label, no stacked "(merged)")
  const merged: Array<{ baseHeading: string; heading: string; count: number; text: string }> = [];
  if (rawBuckets.length <= maxClusters) {
    for (const b of rawBuckets) {
      merged.push({ baseHeading: b.heading, heading: b.heading, count: b.count, text: b.text });
    }
  } else {
    const perBucket = Math.ceil(rawBuckets.length / maxClusters);
    for (let i = 0; i < rawBuckets.length; i += perBucket) {
      const slice = rawBuckets.slice(i, i + perBucket);
      const base = slice[0].heading;
      const label = slice.length > 1 ? `${base} (+${slice.length - 1} sections)` : base;
      merged.push({
        baseHeading: base,
        heading: label,
        count: slice.length,
        text: slice.map((s) => s.text).join('\n\n'),
      });
    }
  }

  return merged.map((bucket, idx) => {
    const idxPad = String(idx + 1).padStart(2, '0');
    return {
      title: bucket.heading,
      project: deriveProjectCode(bucket.baseHeading),
      sourceId: `${slugifyId(bucket.baseHeading, 30)}_${idxPad}`,
      scope:
        bucket.count === 1
          ? `Section ${idx + 1} of ${fileName}`
          : `${bucket.count} sections in ${fileName}`,
      canonicalText: bucket.text,
    };
  });
}

function groupFilesIntoClusters(
  folderName: string,
  files: CollectedFile[],
  maxClusters: number
): ClusterDraft[] {
  // Small file set: 1 file per cluster, auto-splitting any oversized file when spare slots exist
  if (files.length <= maxClusters) {
    const spareSlots = maxClusters - files.length;
    const oversized = files
      .map((f, idx) => ({ idx, len: f.content.length }))
      .filter((item) => item.len > 10000)
      .sort((a, b) => b.len - a.len);

    const extraAllocation = new Map<number, number>();
    let remaining = spareSlots;
    for (const item of oversized) {
      if (remaining <= 0) break;
      const share = Math.min(remaining, Math.max(1, Math.floor(item.len / 8000)));
      extraAllocation.set(item.idx, share);
      remaining -= share;
    }

    const drafts: ClusterDraft[] = [];
    for (let idx = 0; idx < files.length; idx += 1) {
      const file = files[idx];
      const extra = extraAllocation.get(idx) ?? 0;
      if (extra > 0) {
        drafts.push(...splitSingleFileIntoClusters(file.relPath, file.content, extra + 1));
        continue;
      }
      const idxPad = String(drafts.length + 1).padStart(2, '0');
      drafts.push({
        title: `${folderName}/${file.relPath}`,
        project: deriveProjectCode(basename(file.relPath, extname(file.relPath)) || folderName),
        sourceId: `${slugifyId(file.relPath, 30)}_${idxPad}`,
        scope: `1 file (${file.relPath})`,
        canonicalText: `=== FILE: ${file.relPath} ===\n${file.content}`,
      });
    }
    return drafts;
  }

  const byGroup = new Map<string, CollectedFile[]>();
  for (const file of files) {
    const parts = file.relPath.split('/');
    const groupKey = parts.length > 1 ? parts[0] : 'root';
    const list = byGroup.get(groupKey) ?? [];
    list.push(file);
    byGroup.set(groupKey, list);
  }

  const rawGroups = Array.from(byGroup.entries()).sort((a, b) => a[0].localeCompare(b[0]));

  // Flat folder fallback: distribute files across up to maxClusters balanced buckets instead of 1 giant 'root'
  const finalGroups: Array<{ label: string; files: CollectedFile[] }> = [];
  if (rawGroups.length === 1 && rawGroups[0][1].length > 1 && maxClusters > 1) {
    const [baseLabel, flatFiles] = rawGroups[0];
    const targetBuckets = Math.min(maxClusters, flatFiles.length);
    const totalChars = flatFiles.reduce((acc, f) => acc + f.content.length, 0);
    const targetBucketChars = Math.max(1, Math.ceil(totalChars / targetBuckets));

    let curFiles: CollectedFile[] = [];
    let curChars = 0;
    for (let i = 0; i < flatFiles.length; i += 1) {
      const f = flatFiles[i];
      const remainingFiles = flatFiles.length - i;
      const remainingBuckets = targetBuckets - finalGroups.length;
      if (
        curFiles.length > 0 &&
        (curChars + f.content.length > targetBucketChars || remainingFiles === remainingBuckets - 1) &&
        finalGroups.length < targetBuckets - 1
      ) {
        finalGroups.push({
          label: `${baseLabel}-batch-${finalGroups.length + 1}`,
          files: curFiles,
        });
        curFiles = [];
        curChars = 0;
      }
      curFiles.push(f);
      curChars += f.content.length;
    }
    if (curFiles.length > 0) {
      finalGroups.push({
        label: `${baseLabel}-batch-${finalGroups.length + 1}`,
        files: curFiles,
      });
    }
  } else if (rawGroups.length <= maxClusters) {
    for (const [label, groupFiles] of rawGroups) {
      finalGroups.push({ label, files: groupFiles });
    }
  } else {
    const perBucket = Math.ceil(rawGroups.length / maxClusters);
    for (let i = 0; i < rawGroups.length; i += perBucket) {
      const slice = rawGroups.slice(i, i + perBucket);
      const label = slice.map(([k]) => k).join(' + ');
      finalGroups.push({
        label,
        files: slice.flatMap(([, list]) => list),
      });
    }
  }

  return finalGroups.map((group, idx) => {
    const idxPad = String(idx + 1).padStart(2, '0');
    const canonicalText = group.files
      .map((f) => `=== FILE: ${f.relPath} ===\n${f.content}`)
      .join('\n\n');
    return {
      title: `${folderName}/${group.label}`,
      project: deriveProjectCode(group.label.startsWith('root') ? folderName : group.label),
      sourceId: `${slugifyId(group.label, 30)}_${idxPad}`,
      scope: `${group.files.length} file${group.files.length === 1 ? '' : 's'} under ${group.label}/`,
      canonicalText,
    };
  });
}

export async function packPathToHandoffMarkdown(
  targetPath: string,
  options: PackOptions = {}
): Promise<PackResult> {
  const resolvedPath = resolve(targetPath);
  const st = statSync(resolvedPath);
  const maxClusters = Math.max(1, Math.min(24, Math.floor(options.maxClusters ?? 8)));

  let sourceLabel = basename(resolvedPath);
  let filesProcessed = 0;
  let filesSkipped = 0;
  let drafts: ClusterDraft[] = [];

  if (st.isFile()) {
    const rawBuf = readFileSync(resolvedPath);
    if (rawBuf.includes(0)) {
      throw new Error(`File "${resolvedPath}" appears to be binary; rsym-pack expects UTF-8 text.`);
    }
    const content = rawBuf.toString('utf8').trim();
    if (content.length < 16) {
      throw new Error(`File "${resolvedPath}" is too short (< 16 chars) to index.`);
    }
    filesProcessed = 1;
    drafts = splitSingleFileIntoClusters(sourceLabel, content, maxClusters);
  } else if (st.isDirectory()) {
    const collected: CollectedFile[] = [];
    const counters = { skipped: 0 };
    collectFilesFromDirectory(resolvedPath, resolvedPath, collected, counters);
    filesProcessed = collected.length;
    filesSkipped = counters.skipped;
    sourceLabel = `${basename(resolvedPath)}/`;
    if (collected.length === 0) {
      throw new Error(`No readable UTF-8 text files found under "${resolvedPath}".`);
    }
    drafts = groupFilesIntoClusters(basename(resolvedPath), collected, maxClusters);
  } else {
    throw new Error(`Unsupported path type: "${resolvedPath}".`);
  }

  const ram = new VolatileRamStorageAdapter();
  const engine = new RsymEngine({ storage: ram });

  const clusters: PackClusterSummary[] = [];
  const cardSections: string[] = [];
  let rawTokensTotal = 0;

  for (const draft of drafts) {
    const rawTok = estimateBpeTokens(draft.canonicalText);
    rawTokensTotal += rawTok.tokens;

    const stored = await engine.store({
      title: draft.title,
      project: draft.project,
      sourceId: draft.sourceId,
      domain: 'corpus',
      tier: 'volatile',
      metadata: {
        SCOPE: draft.scope,
        RAW_SIZE: `${rawTok.tokens} tok (${rawTok.words} words)`,
      },
      canonicalText: draft.canonicalText,
    });

    if (!stored.ok) {
      continue;
    }

    clusters.push({
      symbolId: stored.symbolic.symbolId,
      sourceId: stored.canonical.sourceId,
      title: stored.canonical.title,
      rawTokens: rawTok.tokens,
      sha256: stored.canonical.sha256,
    });

    cardSections.push(
      [
        `## [${stored.symbolic.symbolId}] ${stored.canonical.title}`,
        stored.symbolic.renderedBlock,
        `CANONICAL_SHA256: ${stored.canonical.sha256}`,
      ].join('\n')
    );
  }

  const bodyText = cardSections.join('\n\n');
  const draftHeader = (packTok: number, pct: number): string =>
    [
      '# RSYM_LLM_HANDOFF_PACK (Full Corpus Symbolic Index)',
      `SOURCE: ${sourceLabel}`,
      `FILES: ${filesProcessed} indexed (${filesSkipped} skipped)`,
      `CLUSTERS: ${clusters.length} SHA-256 verified records (Volatile RAM)`,
      `TOKEN_ESTIMATE: ~${packTok.toLocaleString('en-US')} tok vs ${rawTokensTotal.toLocaleString('en-US')} raw tok (-${pct.toFixed(2)}%)`,
      'PROTOCOL: This is a compact, hash-verified symbolic index generated locally by rsym-pack. Preserve every CONSTRAINT verbatim. Whenever you need exact code or full canonical text for a cluster, ask the user to run `rsym_expand <SYMBOL_REF>`.',
      '',
    ].join('\n');

  // Two-pass estimate so the header's own token count is included accurately
  const approxPackTokens = estimateBpeTokens(draftHeader(0, 0) + bodyText).tokens;
  const approxPct =
    rawTokensTotal > 0
      ? Math.max(0, ((rawTokensTotal - approxPackTokens) / rawTokensTotal) * 100)
      : 0;
  const markdown = `${draftHeader(approxPackTokens, approxPct)}\n${bodyText}\n`;
  const finalPackTokens = estimateBpeTokens(markdown).tokens;
  const finalPct =
    rawTokensTotal > 0
      ? Number((Math.max(0, ((rawTokensTotal - finalPackTokens) / rawTokensTotal) * 100)).toFixed(2))
      : 0;

  return {
    sourceLabel,
    markdown,
    filesProcessed,
    filesSkipped,
    clustersCreated: clusters.length,
    rawTokens: rawTokensTotal,
    packTokens: finalPackTokens,
    reductionPct: finalPct,
    clusters,
  };
}

export interface PackCliArgs {
  targetPath: string | null;
  outPath: string | null;
  maxClusters: number;
  help: boolean;
}

export function parsePackCliArgs(argv: string[]): PackCliArgs {
  let targetPath: string | null = null;
  let outPath: string | null = null;
  let maxClusters = 8;
  let help = false;

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '-h' || arg === '--help') {
      help = true;
    } else if ((arg === '--out' || arg === '-o') && argv[i + 1]) {
      outPath = argv[i + 1];
      i += 1;
    } else if (arg === '--max-clusters' && argv[i + 1]) {
      const parsed = Number.parseInt(argv[i + 1], 10);
      if (Number.isFinite(parsed) && parsed > 0) {
        maxClusters = parsed;
      }
      i += 1;
    } else if (!arg.startsWith('-') && !targetPath) {
      targetPath = arg;
    }
  }

  return { targetPath, outPath, maxClusters, help };
}

async function runCli(): Promise<void> {
  const args = parsePackCliArgs(process.argv.slice(2));
  if (args.help || !args.targetPath) {
    console.error(
      [
        'Usage: rsym-pack <file-or-folder> [--out <output.md>] [--max-clusters <N>]',
        '',
        'Compresses a local text/Markdown file or repository folder into a SHA-256 verified',
        'RSYM_LLM_HANDOFF_PACK (auto-skipping .git, node_modules, lockfiles, and binaries).',
      ].join('\n')
    );
    process.exit(args.help ? 0 : 1);
    return;
  }

  const result = await packPathToHandoffMarkdown(args.targetPath, {
    maxClusters: args.maxClusters,
  });

  if (args.outPath) {
    writeFileSync(resolve(args.outPath), result.markdown, 'utf8');
    console.error(
      `[rsym-pack] Wrote ${args.outPath} (${result.clustersCreated} clusters, ${result.filesProcessed} files indexed, ${result.filesSkipped} skipped, ~${result.packTokens} tok vs ${result.rawTokens} raw tok, -${result.reductionPct.toFixed(2)}%)`
    );
  } else {
    process.stdout.write(result.markdown);
  }
}

const isEntryPoint = (() => {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(fileURLToPath(import.meta.url)) === realpathSync(resolve(process.argv[1]));
  } catch {
    return fileURLToPath(import.meta.url) === resolve(process.argv[1]);
  }
})();

if (isEntryPoint) {
  runCli().catch((err) => {
    console.error('[rsym-pack] Error:', err instanceof Error ? err.message : String(err));
    process.exit(1);
  });
}
