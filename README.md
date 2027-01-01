# Benchmark Runner

The root runner registers the fixed LFM3 Tools Suite, a System One Decision
Suite, an Issue #31 Retrieval Suite, and an Issue #33 Coding Suite. The Retrieval Suite keeps reranking and
embedding independent; absent approvals or a complete common corpus are recorded
as blocked rather than as model measurements.

## Commands

```bash
make benchmark-tools
make benchmark-decision
make benchmark-retrieval
make benchmark-coding
make benchmark
make report
make compare BASELINE=<run-id>
```

`make benchmark-decision` evaluates the d1-2B and Clef-2 registry entries
sequentially. `make benchmark-retrieval` runs Reranking and Embedding as
independent units. `make benchmark` runs Tools, Decision, Retrieval, then Coding
even if an earlier suite is blocked. A measured model failure is saved and exits 0; blocked, unsupported,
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

## Coding Suite

`benchmark-coding.json` holds the two-model registry, fixed inference
conditions, policy, and the six cases (C01-C03, R01-R03). Prompts, hidden tests,
mutants, and expectations are pinned by hash in `coding_benchmark.py`; only the
prompts are sent to a model. `make benchmark-coding` writes one run covering both
models, sequentially.

Approvals (all off by default, set only by the owner):

- Per model: `approved: true`, `revision`, and the full 64-hex Ollama manifest
  `digest` of an already-installed tag (also set `quantization`). A matching tag
  alone never runs.
- `code_execution.owner_approved: true` to execute generated code for C01-C03.
  Without it those cases are `BLOCKED` and R01-R03 still run; the result is then
  `PARTIAL / INCONCLUSIVE`, never `PROMISING`.

Preflight blocks when any model is already loaded in Ollama (so existing service
use is not evicted), `MemAvailable` is under 8 GiB or would drop below it after
loading, the model is cloud-backed, or the digest differs. Only the model loaded
by the run is unloaded. MemAvailable breach, two consecutive swap growths, an OOM
kill, or another model appearing aborts the request and stops the whole suite.
The model list is read about every 5 s during a request and once after it, also
when the request failed; a list that is missing, malformed, or unreadable stops
the suite too (at preflight it blocks that model). A model loaded only between
two reads is not detected.
Requests send `num_gpu: 0`; the backend is `CPU` only when `/api/ps` reports
`size_vram: 0`, otherwise `UNKNOWN`.

Smoke runs per model at 8K, then 16K only if 8K completed: cold (1K), one
warmup (excluded), warm 1K and warm 4K. A second, excluded warmup reloads 8K
before the cases. A context's cold load is measured only after `/api/ps` confirms
the run's own model is unloaded and the list is empty. If only the own model
remains, that context is `NOT_RUN / UNLOAD_UNCONFIRMED` and skipped; if another
model is listed or the list cannot be read, the suite stops without touching it. If the case warmup fails, none of that model's cases
(including R01-R03) run (`CASE_WARMUP_FAILED`). Token counts are whatever Ollama reports (prompt caching can
affect warm input rates); TTFT is not measured (non-streaming) and reasoning
tokens are unavailable. Peak RAM is system-wide, not per process. DFlash use is
not verified. Reasoning settings differ per model (`think: true` on/off for
Cascade-3, `"low"` for Muse Glimmer), so cross-model results are not measured
under identical reasoning conditions. As of implementation, no official
`nemotron-cascade-3` page exists on ollama.com; set the tag to the
owner-approved local build.

Generated code runs only under `coding_sandbox.py`: `/usr/bin/bwrap` inside a
transient `systemd-run --user --scope` with no network, no host home/`/etc`,
private PIDs, non-root user, read-only filesystem, a 16 MiB tmpfs, and CPU,
memory, process, time, and output limits. An isolation probe must pass first;
otherwise code cases are `BLOCKED`. There is no unsandboxed fallback. Expected
values stay on the host.

Grading integrity: the host process is the only grader. For C03 the correct and
mutant implementations run only in the host; generated tests reach them through
a call relay, and a mutant counts as detected only if the run reports a failure
**and** the host saw that mutant behave differently from the correct code. A
correct-code run with no call, no executed test, or any missing, extra, or
malformed output never passes. C01/C02 return types and input mutation, and
unittest outcomes, can only be observed inside the interpreter running the
generated code, so `coding_source_gate.py` admits only a small allowlisted Python
subset that cannot reach the harness. Anything else is not executed and is
reported as `BLOCKED / UNVERIFIABLE_SOURCE`, which makes the model
`PARTIAL / INCONCLUSIVE`; a correct but unusual solution is therefore unscored.
`unittest.main` may only be called directly, with no argument other than an
integer literal `verbosity`.

Limits: this is not a proof against arbitrary adversarial code. The gate relies
on the reviewed allowlist and CPython behaving as modelled, and the kernel is
shared. The reported test count is the test process's own claim.

The 5-minute case limit and the suite limit are one absolute deadline shared by
generation and grading. `generation_ms` is the model request; `elapsed_ms` is the
whole task and is what the time gate and the sync/async judgment use. A case past
its deadline is `ERROR / TASK_TIMEOUT` and unscored. A sandbox that fails before
the harness reports ready is `ERROR / SANDBOX_INFRA_FAILED`, also unscored, so
neither counts as a model failure or enters a regression comparison. After
ready, wrong values, reported exceptions, failing tests, and output or call limits
enforced by the host are failures. An abnormal exit, missing or malformed
observation, or unexplained timeout is `ERROR / SANDBOX_TERMINATED_UNKNOWN` and
unscored, also for a whole C03 case if any of its runs ends that way. Generated
code that loops until the CPU limit kills it looks like an external kill, so it
is unscored (`INCONCLUSIVE`), not failed.

Judgment: at least 5 of 6 cases including C01-C03, each successful task within
300 s, and no sustained swap growth. `SYNC_WORKER_CANDIDATE` additionally needs
every passing task within 30 s; otherwise `ASYNC_WORKER_CANDIDATE`. Code replies
may be raw source or a single whole-reply Markdown fence; JSON replies must be
bare JSON. Model output is not persisted (only a SHA-256).

Exit code 0 means both models were fully measured and scored (`PASS` or `FAIL`);
blocked, unsupported, partial, or safety-stopped runs exit nonzero. Comparison is
`COMPARABLE` only for clean-checkout runtime runs of both models with CPU backend
and identical identity and conditions; otherwise `REFERENCE_ONLY`.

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

Evaluation contract `decision-typed-v2` (recorded as `evaluation_contract_version`;
results without it are the earlier contract and are never compared as the same
metric). `choice` and `score` keep the native `confidence` requirement, range,
threshold, coverage, and accepted-error rules unchanged. `noul` has no official
confidence: its `noul` value is the probability p that the answer is true. It
must be a finite number from 0 to 1 (missing, null, string, boolean, NaN, and
infinite values are rejected). The answer is True when p >= 0.5, so p = 0.5
selects True. The selected-answer probability is p for True and 1 - p for False
and is stored as `decision_probability` with provenance `DERIVED_DECISION_PROBABILITY`.
It is a derivation, not a model-returned confidence, and it is never written into
the raw response. Thresholds, coverage, and accepted errors are reported per
provenance and per question type; the two provenances are not merged. Golden
contains only `choice` questions, so its gate is unchanged.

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
