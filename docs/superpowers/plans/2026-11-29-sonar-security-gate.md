# Sonar Security Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clear PR #26's two new `pythonsecurity:S8705` findings by enforcing safe subprocess argument boundaries, without suppressing the Sonar rule.

**Architecture:** Keep the existing benchmark and extractor workflows. Make the autotuner's child-process arguments explicitly validated and fixed-shape; constrain the extractor's Git wrapper to the Git argument forms its callers actually need, retaining `--end-of-options` for revisions. Add focused regression tests for hostile argument inputs and valid existing use.

**Tech Stack:** Python standard library (`argparse`, `subprocess`, `unittest`), SonarCloud.

**Spec:** `docs/superpowers/specs/2026-11-29-sonar-security-gate-design.md`

## Global Constraints

- Limit changes to the two flagged subprocess paths and relevant tests.
- Do not alter benchmark behavior for valid arguments.
- Do not disable or suppress the Sonar rule.
- Verify with focused tests and the existing offline suite; Sonar's final result can only be confirmed after a new PR analysis.

## Review Focus

- Option-like or malformed paths must be rejected before spawning the autotuner worker.
- Autotuner worker parameters must remain separate argv elements and use the fixed Python executable/script, never shell parsing.
- Git revision strings must not be interpreted as Git options; invalid revisions must fail before the Git subprocess.
- The extractor Git wrapper must reject unsupported command/argument shapes rather than forwarding arbitrary caller-provided argv.
- Existing valid refs and source-blob retrieval must continue to work.

---

### Task 1: Constrain the autotuner worker subprocess

**Files:**
- Modify: `fine-tuning/autotune.py`
- Test: `fine-tuning/tests/test_autotune.py`

**Interfaces:**
- Keep `main()` CLI behavior unchanged for valid inputs.
- Add a small helper for validating/building the internal worker argv so it can be tested without launching a process.

- [ ] **Step 1: Write failing tests**

Add tests that confirm the worker command has a fixed executable and script, uses individual argv elements (including paths with spaces), carries only validated choices/numeric values, and rejects malformed/control-character path inputs before subprocess invocation.

- [ ] **Step 2: Run the focused tests and confirm they fail**

Run from `fine-tuning/`:
`python -m unittest tests.test_autotune -v`

Expected: new helper/tests fail because no validated command builder exists.

- [ ] **Step 3: Implement the minimal validation and command builder**

Keep the executable as `sys.executable`, the script as the resolved `autotune.py`, and `shell=False`. Require model/dataset paths to be absolute, normalized existing paths; preserve the existing allowed task choices and positive integer worker parameters. Have `main()` use the helper to build the child argv.

- [ ] **Step 4: Run the focused autotuner tests**

Run: `python -m unittest tests.test_autotune -v`

Expected: PASS, including the new invalid-input cases.

### Task 2: Constrain the extractor Git subprocess

**Files:**
- Modify: `fine-tuning/dataset_generator/extractor.py`
- Test: `fine-tuning/tests/test_local_paths.py`

**Interfaces:**
- Preserve `collect(repo, revision, prefixes, max_files, max_chars)` and its valid return value.
- Keep Git subprocess calls argument-vector based; do not invoke a shell.

- [ ] **Step 1: Write failing tests**

Test that invalid option-like/control-character revisions fail before subprocess execution, and that the Git helper accepts only the fixed operation/argument forms used by `collect()`. Retain coverage that a valid revision reads its tracked blob.

- [ ] **Step 2: Run the focused tests and confirm they fail**

Run from `fine-tuning/`:
`python -m unittest tests.test_local_paths -v`

Expected: new rejection tests fail against the unrestricted variadic Git wrapper.

- [ ] **Step 3: Implement the minimal Git argument constraints**

Replace unrestricted forwarding with explicit supported Git operations/argument shapes for `rev-parse`, `ls-tree`, and `cat-file`. Retain the current revision validation and `--end-of-options` placement, and validate object IDs before `cat-file`.

- [ ] **Step 4: Run the focused extractor/path tests**

Run: `python -m unittest tests.test_local_paths -v`

Expected: PASS; valid commit/blob behavior is unchanged and malformed input is rejected.

### Task 3: Verify the complete offline suite

**Files:**
- No additional files; verify the files changed in Tasks 1–2.

- [ ] **Step 1: Run the complete fine-tuning test suite**

Run from `fine-tuning/`:
`python -m unittest discover -s tests -v`

Expected: PASS with no regressions.

- [ ] **Step 2: Inspect the final diff**

Confirm the diff is limited to the approved scope and contains no Sonar suppression or unrelated refactor.

- [ ] **Step 3: Report verification and Sonar follow-up**

Report local test results. State that the Quality Gate can only be confirmed after Sonar analyzes the updated PR head.
