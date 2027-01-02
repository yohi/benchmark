// Offline regression checks for tools/embedding-corpus/capture-guards.ts.
// Run: node --experimental-strip-types tests/capture/capture_guards_check.ts
// Uses only private scratch directories and a temporary git repository; exits non-zero on the
// first failed check.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = fileURLToPath(new URL('.', import.meta.url));
const guards = await import(resolve(here, '../../tools/embedding-corpus/capture-guards.ts'));

const {
  assertCheckoutMatchesPinned, assertPinnedSha, byCodeUnit, createNewOutputDirectory,
  openPinnedGit, resolveInside, validateNewOutputTarget, writeNewFile,
} = guards;

// Private scratch space under the user's cache directory (not a shared temp directory).
const cacheRoot = join(homedir(), '.cache', 'benchmark-capture-tests');
mkdirSync(cacheRoot, { recursive: true, mode: 0o700 });
const scratch = mkdtempSync(join(cacheRoot, 'run-'));
const git = (cwd: string, args: string[]) =>
  execFileSync('/usr/bin/git', [
    '-c', 'user.name=check', '-c', 'user.email=check@example.invalid', '-c', 'commit.gpgsign=false',
    ...args,
  ], { cwd, encoding: 'utf8' }).trim();

function expectThrow(fn: () => unknown, pattern: RegExp): void {
  assert.throws(fn, pattern);
}

try {
  // --- F-040-01: reads stay bound to the pinned commit after HEAD moves -----------------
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
  assert.notEqual(pinned.headSha(), pinnedA, 'capture must refuse when HEAD != pinned SHA');
  assert.deepEqual(pinned.listTree(pinnedA), ['a.txt'], 'listing is from the pinned commit only');
  assert.equal(pinned.showFile(pinnedA, 'a.txt'), 'revision A\n', 'content is from the pinned commit');
  assert.equal(pinned.blobSize(pinnedA, 'a.txt'), 11);
  assert.deepEqual(pinned.listTree(headB), ['a.txt', 'b.txt']);

  // Dirty worktree is reported so the capture refuses to start.
  writeFileSync(join(repo, 'a.txt'), 'dirty\n');
  assert.equal(pinned.isClean(), false);
  git(repo, ['checkout', '--', 'a.txt']);
  assert.equal(pinned.isClean(), true);

  // Invalid commit identifiers never reach git.
  expectThrow(() => pinned.listTree('--output=/tmp/x'), /40-character/);
  expectThrow(() => pinned.showFile('HEAD', 'a.txt'), /40-character/);
  expectThrow(() => assertPinnedSha('ABCDEF'), /40-character/);

  // --- F-040-01-R1: checkout file must match the pinned blob (size gate is on-disk) -------
  assertCheckoutMatchesPinned(repo, pinned, pinnedA, 'a.txt');
  writeFileSync(join(repo, 'a.txt'), 'revision A, modified on disk\n');
  expectThrow(() => assertCheckoutMatchesPinned(repo, pinned, pinnedA, 'a.txt'), /size differs/);
  git(repo, ['checkout', '--', 'a.txt']);
  assertCheckoutMatchesPinned(repo, pinned, pinnedA, 'a.txt');
  execFileSync('/bin/rm', [join(repo, 'a.txt')]);
  expectThrow(() => assertCheckoutMatchesPinned(repo, pinned, pinnedA, 'a.txt'), /missing or not regular/);
  git(repo, ['checkout', '--', 'a.txt']);

  // A checkout that moved away from the pinned commit is detected at the final recheck.
  assert.notEqual(pinned.headSha(), pinnedA);

  // --- F-040-04-R1: output directory must be new and its real parent inside the root -------
  const root = join(scratch, 'out-root');
  mkdirSync(root);
  const outside = join(scratch, 'outside');
  mkdirSync(outside);

  const target = validateNewOutputTarget(root, 'capture-1', repo);
  assert.equal(target, join(resolve(root), 'capture-1'));
  assert.equal(existsSync(target), false, 'validation must not write');
  assert.equal(createNewOutputDirectory(root, 'capture-1', repo), target);
  writeNewFile(join(target, 'chunks.jsonl'), 'first\n');
  expectThrow(() => createNewOutputDirectory(root, 'capture-1', repo), /already exists/);
  expectThrow(() => writeNewFile(join(target, 'chunks.jsonl'), 'second\n'), /EEXIST/);
  assert.equal(readFileSync(join(target, 'chunks.jsonl'), 'utf8'), 'first\n', 'existing artifact untouched');

  expectThrow(() => validateNewOutputTarget(root, '../escape', repo), /must resolve inside/);
  expectThrow(() => validateNewOutputTarget(root, join(scratch, 'elsewhere'), repo), /must resolve inside/);
  expectThrow(() => validateNewOutputTarget(root, 'missing-parent/capture', repo), /cannot be verified/);

  // A symlink parent that points outside the root must not be followed.
  symlinkSync(outside, join(root, 'link-out'));
  expectThrow(() => validateNewOutputTarget(root, 'link-out/capture', repo), /must resolve inside/);
  expectThrow(() => createNewOutputDirectory(root, 'link-out/capture', repo), /must resolve inside/);
  assert.equal(existsSync(join(outside, 'capture')), false, 'nothing written through the symlink');

  // The output must never be inside the Nexus checkout, whether at start or at creation.
  const insideRepo = join(repo, 'captures');
  mkdirSync(insideRepo);
  expectThrow(() => validateNewOutputTarget(insideRepo, 'capture-x', repo), /must not be inside/);
  const rootInsideRepo = join(repo, 'out-in-repo');
  mkdirSync(rootInsideRepo);
  expectThrow(() => createNewOutputDirectory(rootInsideRepo, 'capture-y', repo), /must not be inside/);
  assert.equal(existsSync(join(rootInsideRepo, 'capture-y')), false, 'nothing written inside the checkout');

  // A dangling symlink occupying the target name counts as existing.
  symlinkSync(join(scratch, 'nowhere'), join(root, 'dangling'));
  expectThrow(() => createNewOutputDirectory(root, 'dangling', repo), /already exists/);

  // resolveInside stays a strict containment check for existing paths.
  assert.equal(resolveInside(root, 'capture-1', 'outDir'), join(resolve(root), 'capture-1'));
  expectThrow(() => resolveInside(root, scratch, 'outDir'), /must resolve inside/);

  // --- Explicit code-unit order equals the default string sort ---------------------------
  const sample = ['b.ts', 'B.ts', 'a_b', 'a-b', 'a/b', 'ä.txt', 'a', 'aa', 'Z', '0'];
  const expected = ['0', 'B.ts', 'Z', 'a', 'a-b', 'a/b', 'a_b', 'aa', 'b.ts', 'ä.txt'];
  assert.deepEqual([...sample].sort(byCodeUnit), expected);

  console.log('capture_guards_check: OK');
} finally {
  rmSync(scratch, { recursive: true, force: true });
}
