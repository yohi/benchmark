# Benchmark Runner

The root runner currently registers only the fixed LFM3 Tools Suite. It does
not mark Decision, Retrieval, or Coding suites as run or passed. Existing
`ollama-systemone/` and `fine-tuning/` workflows remain independent.

## Commands

```bash
make benchmark-tools
make benchmark
make report
make compare BASELINE=<run-id>
```

`make benchmark` runs the implemented Tools Suite only. `make report` rebuilds
the latest run's Markdown from saved JSON/JSONL without contacting Ollama.
`make compare` is also offline; without `BASELINE`, it prints `NO_BASELINE`.
Different dataset, policy, model identity, runtime, backend, host, or run
conditions are reported as reference-only rather than called a regression.

## Configuration and safety

`benchmark-tools.json` is the sole source for the approved model, runtime
settings, fixed case prompts/expectations, and policy thresholds. The default
manifest intentionally has no approved model digest (`null`): a run is
BLOCKED until an owner-approved, already-installed LFM3 digest is pinned.
The runner never downloads a model, changes/restarts Ollama, follows redirects,
uses proxies, or connects outside `127.0.0.1:11434`. Tool calls can invoke only
the two in-process fixed mocks (`get_ticket`, `add`); no shell, file, network,
or MCP operation is exposed.

Check available disk and memory before a run. The runner blocks below 2 GiB
free disk or 8 GiB `MemAvailable`. No model output is repaired or retried.
The single warmup is excluded. Raw model responses are not persisted.

Runs are written without overwriting to `results/<run-id>/` with `summary.json`,
`details.jsonl`, and `report.md`. `execution_status` describes whether
measurement ran; `evaluation_status` describes the deterministic quality
result. A valid measurement with model failures is `SUCCESS` / `FAIL` and exits
0. A block, timeout, or incomplete run exits nonzero. Mock tests are offline
and do not count as LFM3 measurements:

```bash
make test
```
