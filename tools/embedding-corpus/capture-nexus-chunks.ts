// Capture the chunks that Nexus's production indexing path produces for a pinned commit.
//
// The harness drives the real IndexPipeline.readAndChunkFile (legacy Chunker path and
// structured parser path). Every store, embedding provider and coordinator that the
// pipeline holds is replaced with a stub that throws when touched, so the capture
// cannot read or write an index, call an embedding service, or modify the checkout.
//
// Usage (after bundling, see README-style comment in the benchmark docs):
//   node capture.mjs <nexusRepo> <commitSha> <ignorePathsJsonFile> <outDir>
//
// Environment (all required):
//   CAPTURE_REPO_ROOT    <nexusRepo> must resolve inside this directory.
//   CAPTURE_OUTPUT_ROOT  <outDir> must be a NEW directory inside this directory.
//
// Checkout requirements: the Nexus checkout must be clean and its HEAD must equal
// <commitSha> when the capture starts. Every file list and content is then read from that
// commit object, so later HEAD movement does not mix revisions. The recorded
// source_revision is the verified commit, and the capture never writes into the checkout.
// The ignore file must resolve inside the current working directory.

import { createHash } from 'node:crypto';
import { join } from 'node:path';
import { readFileSync } from 'node:fs';
import picomatch from 'picomatch';

import { IndexPipeline } from '__NEXUS__/src/indexer/pipeline.ts';
import { Chunker } from '__NEXUS__/src/indexer/chunker.ts';
import { PluginRegistry } from '__NEXUS__/src/plugins/registry.ts';
import { TypeScriptLanguagePlugin } from '__NEXUS__/src/plugins/languages/typescript.ts';
import { PythonLanguagePlugin } from '__NEXUS__/src/plugins/languages/python.ts';
import { GoLanguagePlugin } from '__NEXUS__/src/plugins/languages/go.ts';
import { CLanguagePlugin } from '__NEXUS__/src/plugins/languages/c.ts';
import { CppLanguagePlugin } from '__NEXUS__/src/plugins/languages/cpp.ts';
import { CSharpLanguagePlugin } from '__NEXUS__/src/plugins/languages/csharp.ts';
import { JavaLanguagePlugin } from '__NEXUS__/src/plugins/languages/java.ts';
import { RustLanguagePlugin } from '__NEXUS__/src/plugins/languages/rust.ts';
import { normalizeIgnorePaths } from '__NEXUS__/src/utils/path-normalization.ts';
import {
  assertCheckoutMatchesPinned,
  assertPinnedSha,
  byCodeUnit,
  createNewOutputDirectory,
  openPinnedGit,
  validateNewOutputTarget,
  resolveInside,
  writeNewFile,
} from './capture-guards.ts';

const MAX_FILE_BYTES = 1_048_576; // Nexus config default (indexing.maxFileBytes)
const MAX_CHUNK_CHARS = 1000; // fixed by the benchmark contract

const [, , repoArg, shaArg, ignoreFileArg, outDirArg] = process.argv;
if (!repoArg || !shaArg || !ignoreFileArg || !outDirArg) {
  console.error('usage: capture-nexus-chunks <nexusRepo> <commitSha> <ignorePathsJsonFile> <outDir>');
  process.exit(2);
}
assertPinnedSha(shaArg);
const repoRootEnv = process.env.CAPTURE_REPO_ROOT;
const outputRootEnv = process.env.CAPTURE_OUTPUT_ROOT;
if (!repoRootEnv || !outputRootEnv) {
  throw new Error('CAPTURE_REPO_ROOT and CAPTURE_OUTPUT_ROOT must be set');
}
const repo = resolveInside(repoRootEnv, repoArg, 'nexusRepo');
const sha = shaArg;
const ignoreFile = resolveInside(process.cwd(), ignoreFileArg, 'ignorePathsJsonFile');
// Validate the output target now (no writes) so a bad outDir fails before the capture runs.
validateNewOutputTarget(outputRootEnv, outDirArg, repo);

const git = openPinnedGit(repo);
const commit = git.headSha();
if (commit !== sha) {
  throw new Error(`checkout HEAD ${commit} does not match pinned ${sha}`);
}
if (!git.isClean()) {
  throw new Error('nexus checkout is not clean; refusing to capture');
}
// From here on every read is bound to this commit object, not to the moving HEAD.
const pinned = commit;
const assertStillPinned = (): void => {
  if (git.headSha() !== pinned || !git.isClean()) {
    throw new Error('nexus checkout changed during capture; refusing to write');
  }
};

const ignorePaths = JSON.parse(readFileSync(ignoreFile, 'utf8')) as string[];
const isIgnored = picomatch(normalizeIgnorePaths(ignorePaths), { windows: true });

const trackedAll = git.listTree(pinned).sort(byCodeUnit);
const tracked = trackedAll.filter((p) => !isIgnored(p));
const excludedByIgnore = trackedAll.filter((p) => isIgnored(p));

const blocked = (name: string) => () => {
  throw new Error(`capture harness blocks ${name}`);
};
const blockedStore = new Proxy({}, {
  get: (_t, prop) => (typeof prop === 'string' && prop !== 'then' ? blocked(`metadataStore.${prop}`) : undefined),
});
const blockedVectorStore = new Proxy({}, {
  get: (_t, prop) => (typeof prop === 'string' && prop !== 'then' ? blocked(`vectorStore.${prop}`) : undefined),
});
const blockedProvider = {
  dimensions: 768,
  embed: blocked('embeddingProvider.embed'),
  embedBatch: blocked('embeddingProvider.embedBatch'),
};

const registry = new PluginRegistry();
registry.registerLanguage(new TypeScriptLanguagePlugin());
registry.registerLanguage(new PythonLanguagePlugin());
registry.registerLanguage(new GoLanguagePlugin());
registry.registerLanguage(new CLanguagePlugin());
registry.registerLanguage(new CppLanguagePlugin());
registry.registerLanguage(new CSharpLanguagePlugin());
registry.registerLanguage(new JavaLanguagePlugin());
registry.registerLanguage(new RustLanguagePlugin());

const pipeline = new IndexPipeline({
  metadataStore: blockedStore as never,
  vectorStore: blockedVectorStore as never,
  chunker: new Chunker(registry, { maxChunkChars: MAX_CHUNK_CHARS }),
  embeddingProvider: blockedProvider as never,
  pluginRegistry: registry,
  // A non-undefined coordinator enables the structured path; it is never called on the read path.
  structuredIndexCoordinator: {} as never,
  maxFileBytes: MAX_FILE_BYTES,
});

const readAndChunk = (pipeline as unknown as {
  readAndChunkFile: (event: unknown, loadContent: (p: string) => Promise<string>) => Promise<any>;
}).readAndChunkFile.bind(pipeline);

const sha256 = (text: string) => createHash('sha256').update(text, 'utf8').digest('hex');

const records: Record<string, unknown>[] = [];
const files: Record<string, unknown>[] = [];
let legacyTotal = 0;
let structuredTotal = 0;

for (const rel of tracked) {
  // The pipeline's size gate reads the on-disk file; it must match the pinned blob.
  assertCheckoutMatchesPinned(repo, git, pinned, rel);
  const absPath = join(repo, rel);
  const loadContent = (p: string): Promise<string> => {
    if (p !== absPath) return Promise.reject(new Error(`unexpected content request: ${p}`));
    return Promise.resolve(git.showFile(pinned, rel));
  };
  const event = { type: 'added', filePath: absPath, detectedAt: new Date(0).toISOString() };
  const work = await readAndChunk(event, loadContent);
  const fileRecord: Record<string, unknown> = {
    path: rel,
    skipped: work.skipped,
    skipReason: work.skipReason ?? null,
    legacyChunks: work.chunks.length,
    structuredChunks: work.structured?.chunks?.length ?? 0,
    structuredParseFailed: work.structuredParseFailed,
    structuredRetirement: work.structuredRetirement,
  };
  files.push(fileRecord);
  for (const [i, c] of work.chunks.entries()) {
    records.push({ kind: 'legacy', path: rel, order: i, ...c });
    legacyTotal += 1;
  }
  for (const [i, c] of (work.structured?.chunks ?? []).entries()) {
    records.push({ kind: 'structured', path: rel, order: i, ...c });
    structuredTotal += 1;
  }
}

// The checkout must still be the pinned, clean commit before anything is written.
assertStillPinned();
// The output directory must be new and verified under the approved root (no symlink escape).
const outDir = createNewOutputDirectory(outputRootEnv, outDirArg, repo);
const chunkLines = records.map((r) => JSON.stringify(r, (_k, v) => (typeof v === 'bigint' ? v.toString() : v)));
writeNewFile(join(outDir, 'chunks.jsonl'), chunkLines.join('\n') + '\n');
writeNewFile(join(outDir, 'files.jsonl'), files.map((f) => JSON.stringify(f)).join('\n') + '\n');

const summary = {
  source_revision: pinned,
  tracked_files: trackedAll.length,
  targeted_files: tracked.length,
  excluded_by_ignore_rules: excludedByIgnore,
  files_skipped: files.filter((f) => f.skipped).map((f) => ({ path: f.path, reason: f.skipReason })),
  files_zero_chunks: files.filter((f) => !f.skipped && f.legacyChunks + f.structuredChunks === 0).map((f) => f.path),
  structured_parse_failed: files.filter((f) => f.structuredParseFailed).map((f) => f.path),
  legacy_chunks: legacyTotal,
  structured_chunks: structuredTotal,
  total_chunks: legacyTotal + structuredTotal,
  chunks_jsonl_sha256: sha256(chunkLines.join('\n') + '\n'),
  max_chunk_chars: MAX_CHUNK_CHARS,
  max_file_bytes: MAX_FILE_BYTES,
};
writeNewFile(join(outDir, 'capture-summary.json'), JSON.stringify(summary, null, 2) + '\n');
console.log(JSON.stringify({ ...summary, files_skipped: summary.files_skipped.length }, null, 2));
