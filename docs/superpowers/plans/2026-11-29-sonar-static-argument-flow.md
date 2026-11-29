# Sonar Static Argument-Flow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove CLI-derived values from subprocess argument vectors so SonarCloud no longer reports the two `pythonsecurity:S8705` findings.

**Architecture:** Keep strict input validation and preserve existing behavior, but send autotuner worker configuration as JSON on stdin to a fixed child argv. Resolve Git revisions through `git cat-file --batch-check` using stdin, and use `cwd=repo` instead of placing the repository path in argv; subsequent Git operations receive only validated object IDs produced by Git.

**Tech Stack:** Python standard library (`argparse`, `json`, `subprocess`, `unittest`), Git.

**Spec:** `docs/superpowers/specs/2026-11-29-sonar-security-gate-design.md`

## Global Constraints

- Limit changes to the two flagged subprocess paths and relevant tests.
- Do not alter benchmark behavior for valid arguments.
- Do not disable or suppress the Sonar rule.
- Do not place CLI-derived paths, task values, numeric settings, or revision strings in subprocess argv.
- Verify with focused tests and the existing offline suite; Sonar's final result can only be confirmed after a new PR analysis.

## Review Focus

- Worker argv contains only the fixed Python executable, resolved script, and internal mode flag; all worker values are delivered and parsed as JSON stdin.
- JSON worker input rejects malformed types, missing fields, invalid task choices, and nonpositive numeric settings.
- Git revision input is sent through stdin, not argv; `cwd` selects the validated repository.
- Git tree/blob operations still accept only validated Git-generated object IDs and preserve their existing output.
- Valid refs, including `_feature`, `feature+urgent`, and `feature@urgent`, still resolve; malformed/control-character and option-like inputs fail before spawning Git.

---

### Task 1: Move autotuner worker configuration to stdin

**Files:**
- Modify: `fine-tuning/autotune.py`
- Test: `fine-tuning/tests/test_autotune.py`

**Interfaces:**
- Preserve the public autotune CLI for ordinary runs.
- Add a fixed internal-worker mode that receives a JSON object from stdin with exactly `model`, `dataset`, `task`, `max_length`, `iterations`, `warmup`, `worker_threads`, and `worker_batch`.
- Keep worker executable/script selection fixed; no configuration value may appear in its argv.

- [ ] **Step 1: Write failing tests**

Add a test that asserts the worker invocation argv is exactly the fixed executable, script, and internal-mode flag, while the JSON stdin payload carries paths with spaces and the selected task/numeric settings. Add malformed-payload tests for missing/extra fields, invalid task, and nonpositive/non-integer values.

- [ ] **Step 2: Run the focused tests and verify the expected failure**

Run from `fine-tuning/`:
`python3 -m unittest tests.test_autotune -v`

Expected: the invocation/payload tests fail because the current worker command puts values in argv and has no stdin protocol.

- [ ] **Step 3: Implement the fixed-argv stdin protocol**

Build the worker argv as `[sys.executable, resolved_autotune_script, "--internal-worker"]`. Serialize validated configuration as JSON for `subprocess.run(input=..., shell=False)`. In internal-worker mode, parse and validate the JSON before calling `worker()`. Make model/dataset parser requirements conditional on ordinary mode.

- [ ] **Step 4: Run the focused autotuner tests**

Run: `python3 -m unittest tests.test_autotune -v`

Expected: PASS; worker configuration is absent from argv and valid inputs still construct the same worker configuration.

### Task 2: Resolve Git revisions via stdin

**Files:**
- Modify: `fine-tuning/dataset_generator/extractor.py`
- Test: `fine-tuning/tests/test_local_paths.py`

**Interfaces:**
- Preserve `collect(repo, revision, prefixes, max_files, max_chars)` and its return value.
- Keep the three fixed Git operations `resolve`, `tree`, and `blob`.
- Use `cwd=repo`; do not put the repository path or revision in Git argv.

- [ ] **Step 1: Write failing tests**

Add a mocked subprocess test asserting `git(repo, "resolve", "feature+urgent")` invokes only fixed `git cat-file --batch-check` argv, sets `cwd` to the repository, and sends `feature+urgent^{commit}\n` as stdin. Assert a returned `<sha> commit` resolves to the SHA bytes. Retain tests for unsupported operations, malformed revisions, and valid unusual refs.

- [ ] **Step 2: Run the focused test and verify the expected failure**

Run from `fine-tuning/`:
`python3 -m unittest tests.test_local_paths -v`

Expected: the new test fails because the current implementation sends the revision and `-C` repository path in argv.

- [ ] **Step 3: Implement stdin-based revision resolution**

For `resolve`, validate the revision, run `git cat-file --batch-check=%(objectname) %(objecttype)` with the revision-plus-`^{commit}` line on stdin and `cwd=repo`, then require exactly a valid SHA and `commit` type. For `tree` and `blob`, retain their fixed command forms and validate the Git-produced object IDs before invocation.

- [ ] **Step 4: Run the focused extractor/path tests**

Run: `python3 -m unittest tests.test_local_paths -v`

Expected: PASS; invalid revisions are rejected before spawning and valid refs still read the same tracked blobs.

### Task 3: Verify all fine-tuning tests

**Files:**
- No additional files; verify Tasks 1–2.

- [ ] **Step 1: Run the complete fine-tuning test suite**

Run from `fine-tuning/`:
`python3 -m unittest discover -s tests -v`

Expected: PASS with no regressions.

- [ ] **Step 2: Inspect the final diff**

Confirm no CLI-derived value is included in subprocess argv for either flagged path, no unrelated files are changed, and no issue suppression was added.

- [ ] **Step 3: Report Sonar follow-up**

Report local test results and state that the Quality Gate can only be confirmed after a new Sonar analysis on the pushed PR head.
