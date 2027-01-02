// Pure helpers for the Nexus capture harness. No Nexus imports, so they can be tested offline.
//
// Contract:
//   - Every git read is bound to one commit object (the pinned SHA verified as HEAD at start).
//     A later move of HEAD or a different revision never changes what is enumerated or read.
//   - The Nexus checkout is only used to verify identity (HEAD == pinned SHA, clean worktree).
//   - Output goes only to a new, non-existing directory under the approved output root.

import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, realpathSync, writeFileSync } from 'node:fs';
import { isAbsolute, relative, resolve, sep } from 'node:path';

// Fixed absolute git binary: never resolved through the PATH environment variable.
export const GIT_BINARY = '/usr/bin/git';

const SHA_PATTERN = /^[0-9a-f]{40}$/;

/** True when `candidate` is strictly inside `root` (both already resolved). */
export function isInside(root: string, candidate: string): boolean {
  const rel = relative(root, candidate);
  return rel !== '' && rel !== '..' && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

/** Resolve `arg` against `base`; the real path must stay inside `base`. */
export function resolveInside(base: string, arg: string, label: string): string {
  const realBase = realpathSync(resolve(base));
  const candidate = resolve(realBase, arg);
  const real = existsSync(candidate) ? realpathSync(candidate) : candidate;
  if (!isInside(realBase, real)) {
    throw new Error(`${label} must resolve inside ${realBase}`);
  }
  return real;
}

/** Explicit code-unit order; identical to Array.prototype.sort() on strings. */
export function byCodeUnit(a: string, b: string): number {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

export function assertPinnedSha(sha: string): void {
  if (!SHA_PATTERN.test(sha)) {
    throw new Error('commitSha must be a full 40-character lowercase hex SHA');
  }
}

export interface PinnedGit {
  /** The commit currently checked out as HEAD. */
  headSha(): string;
  /** True when the worktree has no changes. */
  isClean(): boolean;
  /** Tracked paths of one commit object, sorted in code-unit order. */
  listTree(commit: string): string[];
  /** Content of one path at one commit object. */
  showFile(commit: string, path: string): string;
}

/** Git access bound to one repository; commit-bound reads never follow HEAD. */
export function openPinnedGit(repo: string): PinnedGit {
  const options = { encoding: 'utf8', maxBuffer: 1 << 30, cwd: repo } as const;
  return {
    headSha(): string {
      return execFileSync(GIT_BINARY, ['rev-parse', 'HEAD'], options).trim();
    },
    isClean(): boolean {
      return execFileSync(GIT_BINARY, ['status', '--porcelain'], options).trim() === '';
    },
    listTree(commit: string): string[] {
      assertPinnedSha(commit);
      return execFileSync(GIT_BINARY, ['ls-tree', '-r', '--name-only', '-z', commit], options)
        .split('\0')
        .filter(Boolean)
        .sort(byCodeUnit);
    },
    showFile(commit: string, path: string): string {
      assertPinnedSha(commit);
      return execFileSync(GIT_BINARY, ['show', `${commit}:${path}`], options);
    },
  };
}

/** Create a new directory; refuses to reuse an existing one (never overwrite artifacts). */
export function createNewDirectory(dir: string): void {
  if (existsSync(dir)) {
    throw new Error(`output directory already exists; refusing to overwrite: ${dir}`);
  }
  mkdirSync(dir, { recursive: false });
}

/** Write a new file; fails if it already exists. */
export function writeNewFile(path: string, content: string): void {
  writeFileSync(path, content, { flag: 'wx' });
}
