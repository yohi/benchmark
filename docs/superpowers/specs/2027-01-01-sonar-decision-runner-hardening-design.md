# Sonar Decision Runner Hardening Design

## Intent

Resolve the SonarCloud Quality Gate failure on PR #35 without dismissing
security findings as false positives. Preserve the Decision Suite's owner-only
local model workflow and its offline testability.

## Current Findings

- Reliability Gate: one `python:S1244` finding from exact comparison of the
  configured `0.85` float.
- Security Gate: ten findings. The scanner treats registry paths and runtime
  settings as tainted file content, and flags model-file access, executable
  verification, health polling, and the CLI-selected results directory.
- The runtime version probe uses an argv list and does not enable a shell, but
  it currently accepts any configured executable that reports a suitable
  llama.cpp build. This is not a sufficient runtime identity check.

## Approaches

1. **Harden execution boundaries (selected).** Canonicalize and constrain model
   files and the runtime binary to portable local roots; require a pinned
   runtime SHA-256; constrain CLI output to the repository-owned results root;
   cap health polling independently of elapsed time; and use exact decimal
   validation for the fixed coverage policy. This removes implicit trust in
   arbitrary local paths and executables.
2. **Preserve arbitrary local paths and triage Sonar findings.** This keeps
   current path flexibility but requires changing Sonar issue dispositions and
   leaves the distinction between owner configuration and agent-controlled
   inputs dependent on process assumptions. Not selected.

## Proposed Design

- Model artifacts default to `$HOME/.local/share/benchmark/models`; the
  Runtime binary defaults to `$HOME/.local/bin` or `/usr/local/bin`.
- Explicit environment variables may replace those roots. Resolve configured
  targets canonically, require them to remain under an allowed root, reject
  symlink escapes, then verify exact filenames and SHA-256 values.
- Require the configured Runtime binary SHA-256 in addition to its minimum
  llama.cpp build. Do not download or install Runtime/model files.
- Keep CLI results under the checkout's `results/` root. Continue allowing
  direct Python test APIs to use isolated temporary directories.
- Bound health polling by both its existing monotonic deadline and a fixed
  maximum number of attempts.
- Parse and compare the fixed decimal policy value using `Decimal`, preserving
  exact rejection of any value other than 0.85.

## Constraints and Non-Goals

- Do not download models, update Runtime, install dependencies, run inference,
  change Issue #30, merge PR #35, or alter unrelated quality findings.
- Keep the no-shell subprocess invocation and existing approved-model gate.
- Do not suppress or bulk-dismiss Sonar issues.

## Acceptance

- Tests prove rejection of path traversal, symlink escapes, unpinned or
  mismatched Runtime binaries, and CLI output paths outside the results root.
- Health polling has a deterministic upper bound even if its deadline input is
  invalid or excessive.
- Fixed decimal policy accepts exactly 0.85 and rejects nearby values.
- `make test`, Python compilation, and `git diff --check` pass.
- SonarCloud analysis on the resulting PR head has no new Reliability or
  Security Quality Gate failures.
