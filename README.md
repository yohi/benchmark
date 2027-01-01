# Benchmark Runner

The root runner registers the fixed LFM3 Tools Suite, a System One Decision
Suite, and an Issue #31 Retrieval Suite. The Retrieval Suite keeps reranking and
embedding independent; absent approvals or a complete common corpus are recorded
as blocked rather than as model measurements. Coding remains unimplemented.

## Commands

```bash
make benchmark-tools
make benchmark-decision
make benchmark-retrieval
make benchmark
make report
make compare BASELINE=<run-id>
```

`make benchmark-decision` evaluates the d1-2B and Clef-2 registry entries
sequentially. `make benchmark-retrieval` runs Reranking and Embedding as
independent units. `make benchmark` runs Tools, Decision, then Retrieval even if
an earlier suite is blocked. A measured model failure is saved and exits 0; blocked, unsupported,
or incomplete execution exits nonzero. `make report` rebuilds the latest run's
Markdown from saved JSON/JSONL without inference or external connections.
`make compare` is also offline; without `BASELINE`, it prints `NO_BASELINE`.
Different suite, dataset, policy, model identity, runtime, backend, host, or run
conditions are reported as reference-only rather than called a regression.
Retrieval runs are comparable only when both complete runs record runtime
measurement provenance, fixed data and policy hashes, stable host and runtime
identity, complete per-model identities, and matching conditions. Missing or
unknown identity fields, fixture measurements, and mixed provenance remain
reference-only. `make report` rebuilds the retrieval measurement-source label
from the saved summary.

## Configuration and safety

`benchmark-tools.json` is the sole source for the approved model, runtime
settings, fixed case prompts/expectations, and policy thresholds. The default
manifest intentionally has no approved model digest (`null`): a run is
BLOCKED until an owner-approved, already-installed LFM3 digest is pinned.
Pin a complete SHA-256 digest (64 hexadecimal characters, optionally prefixed
with `sha256:`); the runner normalizes it against Ollama's `/api/tags` digest
before any chat request. Missing, malformed, or mismatched digests are rejected.
The runner never downloads a model, changes/restarts Ollama, follows redirects,
uses proxies, or connects outside `127.0.0.1:11434`. Tool calls can invoke only
the two in-process fixed mocks (`get_ticket`, `add`); no shell, file, network,
or MCP operation is exposed.

## Retrieval Suite

`benchmark-retrieval.json` is the fixed registry and policy source. Its six
model identities are unapproved and unpinned by default. The runner verifies the
fixed 30-case and capture hashes and never acquires model files or corpus data.
Reranking can be blocked independently when the owner-designated fixed Nexus
checkout is unavailable; Embedding is blocked until a complete, owner-approved
common-corpus manifest exists. A blocked run is saved in the common
`results/<run-id>/` format and does not count as an inference measurement.

This MVP does not mark a model adopted. Issue #29 P3-C, live Nexus/index access,
and corpus construction are out of scope.

## Decision Suite

`benchmark-decision.json` is the registry and policy source. Both models are
unapproved by default and have no pinned revision or SHA-256. The runner saves
`BLOCKED / NOT_EVALUATED` results and does not start a runtime until an owner
has pinned and approved the exact local files and configured an existing
`llama-server` binary. It never uses `-hf`, downloads a model, or updates
llama.cpp. Runtime access is restricted to direct HTTP on `127.0.0.1`; proxy
variables are removed, redirects are rejected, and only the child process
started by the runner is stopped.

The registry targets LiquidAI d1-2B Q8_0 (llama.cpp b13377+) and Cloudflare
Clef-2 Q4_K_M. Clef-2 requires its matching `mmproj-Clef-2-Q8_0.gguf`; upstream
support landed in llama.cpp PR #34533. These are model-card facts, not approval
of any local artifact. The local files' revision and SHA-256 must still be
explicitly approved.

One synthetic warmup is excluded from each phase. Smoke uses three requests
and six decisions; Golden runs only when schema is valid, all six decisions
are correct, and warm p50 is at most 3000 ms. Golden uses the fixed 50-case
dataset and thresholds 0.50, 0.60, 0.70, 0.80, and 0.90. Its `PROMISING` label
is a preliminary result only; it does not establish a 1% production risk bound
or approve production adoption. Confidence is not treated as calibrated
probability. Raw model responses are not persisted.

Results still use `results/<run-id>/{summary.json,details.jsonl,report.md}`.
Decision runs retain phase/request/decision counts and record unrun Golden
cases when a smoke gate stops progression. `make report` and `make compare`
operate only on those saved files; different suites are never compared as the
same metric. The native decision endpoint does not receive a text-generation
temperature or seed override; both are recorded as `NOT_APPLICABLE`.

Check available disk and memory before a run. The runner blocks below 2 GiB
free disk or 8 GiB `MemAvailable`. No model output is repaired or retried.
The single warmup is excluded; its failure is saved with all six cases marked
NOT_RUN. Request and suite deadlines use a monotonic clock, and response bodies
are size-limited. Raw model responses are not persisted.

Runs are written without overwriting to `results/<run-id>/` with `summary.json`,
`details.jsonl`, and `report.md`. `execution_status` describes whether
measurement ran; `evaluation_status` describes the deterministic quality
result. A valid measurement with model failures is `SUCCESS` / `FAIL` and exits
0. A schema-invalid response is unscorable and recorded as `PARTIAL` /
`INCONCLUSIVE`; it does not count as a successful evaluation. A block, timeout,
or incomplete run exits nonzero. Fixture-injected Decision runs are labeled
`measurement_source: fixture` and are excluded from regression comparisons;
Decision runs with missing or unknown provenance are reference-only. Offline
mock tests do not count as runtime measurements:

Offline Tools comparison is judged only when both runs completed all six cases
and their required model, dataset, policy, runtime, stable host, and backend
identities are known and equal. Transient memory readings are not host
identity; an unknown backend or incomplete run is `REFERENCE_ONLY`.

```bash
make test
```
