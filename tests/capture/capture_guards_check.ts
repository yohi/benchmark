// Offline regression checks for tools/embedding-corpus/capture-guards.ts.
// Run: node --experimental-strip-types tests/capture/capture_guards_check.ts
// Uses only a temporary git repository; exits non-zero on the first failed check.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = fileURLToPath(new URL('.', import.meta.url));
const guards = await import(resolve(here, '../../tools/embedding-corpus/capture-guards.ts'));

const { assertPinnedSha, byCodeUnit, createNewDirectory, openPinnedGit, resolveInside, writeNewFile } = guards;

// Private scratch space under the user's cache directory (not a shared temp directory).
const cacheRoot = join(homedir(), '.cache', 'benchmark-capture-tests');
mkdirSync(cacheRoot, { recursive: true, mode: 0o700 });
const scratch = mkdtempSync(join(cacheRoot, 'run-'));
const git = (cwd: string, args: string[]) =>
  execFileSync('/usr/bin/git', [
    '-c', 'user.name=check', '-c', 'user.email=check@example.invalid', '-c', 'commit.gpgsign=false',
    ...args,
  ], { cwd, encoding: 'utf8' }).trim();

try {
  // --- F-040-01: reads stay bound to the pinned commit after HEAD moves -------------------
  const repo = join(scratch, 'repo');
  mkdirSync(repo);
  git(repo, ['init', '-q']);
  writeFileSync(join(repo, 'a.txt'), 'revision A\n');
  git(repo, ['add', 'a.txt']);
  git(repo, ['commit', '-q', '-m', 'A']);
  const pinnedA = git(repo, ['rev-parse', 'HEAD']);
  writeFileSync(join(repo, 'a.txt'), 'revision B\n');
  writeFileSync(join(repo, 'b.txt'), 'only in B\n');
  git(repo, ['add', 'a.txt', 'b.txt']);
  git(repo, ['commit', '-q', '-m', 'B']);
  const headB = git(repo, ['rev-parse', 'HEAD']);

  const pinned = openPinnedGit(repo);
  assert.equal(pinned.headSha(), headB, 'HEAD is the moved commit');
  assert.notEqual(pinned.headSha(), pinnedA, 'the capture must refuse when HEAD != pinned SHA');
  assert.deepEqual(pinned.listTree(pinnedA), ['a.txt'], 'listing is from the pinned commit only');
  assert.equal(pinned.showFile(pinnedA, 'a.txt'), 'revision A\n', 'content is from the pinned commit');
  assert.deepEqual(pinned.listTree(headB), ['a.txt', 'b.txt']);
  assert.equal(pinned.isClean(), true);

  // Dirty worktree is reported so the capture refuses to start.
  writeFileSync(join(repo, 'a.txt'), 'dirty\n');
  assert.equal(pinned.isClean(), false);
  git(repo, ['checkout', '--', 'a.txt']);

  // Invalid commit identifiers never reach git.
  assert.throws(() => pinned.listTree('--output=/tmp/x'), /40-character/);
  assert.throws(() => pinned.showFile('HEAD', 'a.txt'), /40-character/);
  assert.throws(() => assertPinnedSha('ABCDEF'), /40-character/);
  assertPinnedSha(pinnedA);

  // --- F-040-04: output goes only to a new directory inside the approved root ---------------
  const outputRoot = join(scratch, 'out-root');
  mkdirSync(outputRoot);
  const fresh = resolveInside(outputRoot, 'capture-1', 'outDir');
  assert.equal(fresh, join(outputRoot, 'capture-1'));
  createNewDirectory(fresh);
  writeNewFile(join(fresh, 'chunks.jsonl'), 'first\n');
  assert.throws(() => createNewDirectory(fresh), /already exists/);
  assert.throws(() => writeNewFile(join(fresh, 'chunks.jsonl'), 'second\n'), /EEXIST/);
  assert.equal(readFileSync(join(fresh, 'chunks.jsonl'), 'utf8'), 'first\n', 'existing artifact is untouched');

  assert.throws(() => resolveInside(outputRoot, '../escape', 'outDir'), /must resolve inside/);
  assert.throws(() => resolveInside(outputRoot, scratch, 'outDir'), /must resolve inside/);
  const existingCapture = resolve(outputRoot, 'capture-1');
  assert.equal(existsSync(existingCapture), true);

  // --- Explicit code-unit order equals the default string sort ---------------------------
  const sample = ['b.ts', 'B.ts', 'a_b', 'a-b', 'a/b', 'ä.txt', 'a', 'aa', 'Z', '0'];
  const expected = ['0', 'B.ts', 'Z', 'a', 'a-b', 'a/b', 'a_b', 'aa', 'b.ts', 'ä.txt'];
  assert.deepEqual([...sample].sort(byCodeUnit), expected);

  console.log('capture_guards_check: OK');
} finally {
  rmSync(scratch, { recursive: true, force: true });
}
