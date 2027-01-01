# Sonar Decision Runner Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the PR #35 Sonar Reliability and Security Quality Gate failures by validating local-file trust boundaries and making fixed policy checks exact.

**Architecture:** Add shared canonical-path validation for model, mmproj, and runtime files; require a pinned runtime digest; bound health polling independently of its deadline; constrain CLI results to the checkout-owned results directory; and compare the 0.85 policy as a decimal value. Keep direct Python test APIs able to use isolated temporary roots.

**Tech Stack:** Python standard library (`pathlib`, `hashlib`, `decimal`, `time`), `unittest`, existing SonarCloud PR analysis.

**Spec:** `docs/superpowers/specs/2027-01-01-sonar-decision-runner-hardening-design.md`

## Global Constraints

- Do not download models, update Runtime, install dependencies, or run inference.
- Do not dismiss or bulk-change Sonar issues as false positives.
- Keep model approval, exact model SHA, loopback-only transport, and shell-free subprocess execution.
- Do not modify Issue #30, merge PR #35, or start another task.
- Preserve all other worktrees, local model artifacts, and untracked ZIPs.
- Do not commit or push without separate explicit authorization.

## Review Focus

- A model or mmproj symlink resolves outside the configured model root — reject it in Task 1 tests.
- A Runtime binary is outside its allowed root or differs from its configured SHA — reject it in Task 1 tests.
- A configured local path contains `..` or escapes through a symlink — reject it in Task 1 tests.
- A large/invalid health deadline cannot create an unbounded polling loop — cap and test in Task 2.
- A CLI `--results` path targets a sibling or external directory — reject it in Task 3 tests.

---

### Task 1: Canonical local artifact and Runtime identity

**Files:**
- Modify: `benchmark-decision.json`
- Modify: `decision_benchmark.py`
- Test: `tests/test_decision_benchmark.py`

**Interfaces:**
- Add `_resolve_under_roots(path: Path, roots: tuple[Path, ...], *, expected_name: str) -> Path`.
- Add `_sha256(path: Path) -> str` use only after root validation.
- Add optional runtime config field `server_binary_sha256`; when an approved model is evaluated, require a valid SHA-256 and compare it before invoking the binary.
- Defaults: model root `$HOME/.local/share/benchmark/models`; Runtime roots `$HOME/.local/bin` and `/usr/local/bin`. Support explicit `SYSTEMONE_MODEL_ROOT` and `SYSTEMONE_RUNTIME_ROOTS` overrides.

- [x] **Step 1: Add failing path-containment tests** for accepted files under an allowed root, traversal, a symlink escaping the root, and wrong basename.
- [x] **Step 2: Run the focused path tests** and verify the new rejection cases fail before implementation.
- [x] **Step 3: Implement canonical root validation** in `decision_benchmark.py`; require the model, optional mmproj, and Runtime paths to resolve under their respective roots before file metadata or contents are accessed.
- [x] **Step 4: Add failing Runtime-digest tests** for missing, malformed, and mismatched SHA-256 values.
- [x] **Step 5: Run the focused Runtime-digest tests** and verify they fail before implementation.
- [x] **Step 6: Require and verify `server_binary_sha256`** before the existing shell-free `--version` probe; leave the checked-in registry unapproved and without local paths or hashes.
- [x] **Step 7: Run all Decision Suite tests** and verify approved fixture execution and default unapproved blocking remain unchanged.

### Task 2: Bounded health polling

**Files:**
- Modify: `decision_benchmark.py`
- Test: `tests/test_decision_benchmark.py`

**Interfaces:**
- Define a fixed maximum health-poll attempt count consistent with the 900-second model-load deadline and 100 ms poll cadence.
- `_wait_health(url, process, deadline)` must stop at either the deadline or the fixed attempt limit.

- [x] **Step 1: Add a failing test** that supplies a far-future deadline and a permanently unhealthy mock endpoint, then asserts polling stops at the fixed maximum.
- [x] **Step 2: Run the focused polling test** and verify it fails before implementation.
- [x] **Step 3: Add a fixed iteration cap** while retaining the monotonic deadline and existing memory/swap safety stops.
- [x] **Step 4: Run the focused polling and resource-stop tests** and verify they pass.

### Task 3: Safe CLI output root and exact decimal policy

**Files:**
- Modify: `decision_benchmark.py`
- Modify: `benchmark_tools.py` only if common CLI dispatch requires the same validation
- Modify: `Makefile` only if its `RESULTS` forwarding must change
- Test: `tests/test_decision_benchmark.py`
- Test: `tests/test_benchmark_tools.py` if common dispatch changes

**Interfaces:**
- Keep direct Python runner APIs able to write to caller-provided temporary directories for offline tests.
- The production CLI accepts output only when its canonical path is beneath the checkout's `results/` root.
- Compare the fixed coverage policy with `Decimal(str(value))` against `Decimal("0.85")`.

- [x] **Step 1: Add failing CLI tests** for a valid child path under `results/`, an external path, and a symlink escape.
- [x] **Step 2: Add failing config tests** accepting exactly 0.85 and rejecting nearby decimal values.
- [x] **Step 3: Run the focused tests** and verify the external path and float-policy behavior fail before implementation.
- [x] **Step 4: Validate CLI output paths** by canonical containment before creating directories; preserve the direct Python test API.
- [x] **Step 5: Replace direct float equality** with exact decimal comparison without widening the accepted policy.
- [x] **Step 6: Run the Decision and common CLI tests** and verify existing Tools behavior is unchanged.

### Task 4: Full offline verification and Sonar result

**Files:**
- No production file changes unless a prior task's test requires a focused correction.

- [x] **Step 1: Run `make test`** and verify zero failures.
- [x] **Step 2: Run `python3 -m py_compile`** on all changed Python modules and tests.
- [x] **Step 3: Run `git diff --check`** and verify no whitespace errors.
- [x] **Step 4: Inspect the staged/unstaged paths** and confirm no model, ZIP, other-worktree, or unrelated changes were included.
- [ ] **Step 5: Re-run SonarCloud only after an authorized PR update**; verify PR head and analysis head match before attributing the result. (Blocked: commit/push authorization not granted.)
