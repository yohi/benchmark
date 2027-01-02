// Pure helpers for the Nexus capture harness. No Nexus imports, so they can be tested offline.
//
// Contract:
//   - Every git read is bound to one commit object (the pinned SHA verified as HEAD at start).
//     A later move of HEAD or a different revision never changes what is enumerated or read.
//   - The Nexus checkout is only used to verify identity (HEAD == pinned SHA, clean worktree).
//   - Output goes only to a new, non-existing directory under the approved output root.

import { execFileSync } from 'node:child_process';
import { lstatSync, mkdirSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';

// Fixed absolute git binary: never resolved through the PATH environment variable.
export const GIT_BINARY = '/usr/bin/git';

const SHA_PATTERN = /^[0-9a-f]{40}$/;

/** True when `candidate` is strictly inside `root` (both already resolved). */
export function isInside(root: string, candidate: string): boolean {
  const rel = relative(root, candidate);
  return rel !== '' && rel !== '..' && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

/** Resolve an existing path (symlinks included) and require it to stay inside `base`. */
export function resolveInside(base: string, arg: string, label: string): string {
  const realBase = realpathSync(resolve(base));
  const real = realpathSync(resolve(realBase, arg));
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
  /** Size in bytes of one path's blob at one commit object. */
  blobSize(commit: string, path: string): number;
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
    blobSize(commit: string, path: string): number {
      assertPinnedSha(commit);
      const text = execFileSync(GIT_BINARY, ['cat-file', '-s', `${commit}:${path}`], options).trim();
      if (!/^[0-9]+$/.test(text)) {
        throw new Error(`blob size unavailable for ${path}`);
      }
      return Number(text);
    },
  };
}

/**
 * Create a NEW output directory directly under an existing parent whose real path is inside
 * `root`. Refuses when the parent cannot be verified, or when anything (including a dangling
 * symlink) already occupies the target name. Nothing is written when refused.
 * Residual: a symlink swapped in between this check and mkdir is not covered (no O_NOFOLLOW
 * mkdir in Node); the caller runs with an owner-owned output root.
 */
export function validateNewOutputTarget(root: string, arg: string, forbiddenRoot: string): string {
  const realRoot = realpathSync(resolve(root));
  const realForbidden = realpathSync(resolve(forbiddenRoot));
  const candidate = resolve(realRoot, arg);
  const parent = dirname(candidate);
  let realParent: string;
  try {
    realParent = realpathSync(parent);
  } catch {
    throw new Error(`output parent cannot be verified inside ${realRoot}: ${parent}`);
  }
  if (!(realParent === realRoot || isInside(realRoot, realParent)) || !statSync(realParent).isDirectory()) {
    throw new Error(`output parent must resolve inside ${realRoot}`);
  }
  const target = join(realParent, basename(candidate));
  if (!isInside(realRoot, target)) {
    throw new Error(`outDir must resolve inside ${realRoot}`);
  }
  // The output must never land in the Nexus checkout (it would dirty the pinned worktree).
  if (target === realForbidden || isInside(realForbidden, target)) {
    throw new Error(`outDir must not be inside the Nexus checkout: ${realForbidden}`);
  }
  try {
    lstatSync(target);
    throw new Error(`output directory already exists; refusing to overwrite: ${target}`);
  } catch (err) {
    if ((err as { code?: string }).code !== 'ENOENT') throw err;
  }
  return target;
}

/** Validate (no writes), then create the NEW output directory at the validated target. */
export function createNewOutputDirectory(root: string, arg: string, forbiddenRoot: string): string {
  const target = validateNewOutputTarget(root, arg, forbiddenRoot);
  mkdirSync(target, { recursive: false });
  return target;
}

/**
 * Fail-closed identity of one checkout file with its pinned blob: the file must exist as a
 * regular file and its on-disk size must equal the pinned blob size. The Nexus pipeline decides
 * its size gate from the on-disk stat, so a divergent checkout must stop the capture.
 */
export function assertCheckoutMatchesPinned(repo: string, git: PinnedGit, commit: string, path: string): void {
  const expected = git.blobSize(commit, path);
  const abs = join(repo, path);
  let actual: number;
  try {
    const st = statSync(abs);
    if (!st.isFile()) throw new Error('not a regular file');
    actual = st.size;
  } catch {
    throw new Error(`checkout file missing or not regular: ${path}`);
  }
  if (actual !== expected) {
    throw new Error(`checkout size differs from pinned blob: ${path} (${actual} != ${expected})`);
  }
}

/** Write a new file; fails if it already exists. */
export function writeNewFile(path: string, content: string): void {
  writeFileSync(path, content, { flag: 'wx' });
}
