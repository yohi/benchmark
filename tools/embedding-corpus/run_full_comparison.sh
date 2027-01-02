#!/bin/sh
# Full-corpus embedding comparison (Issue #31) inside a loopback-enabled network
# namespace. Starts a measurement-only ollama serve inside the namespace (the
# host-side server is not reachable from it), runs the retrieval suite, then
# stops only the processes this script started.
#
# usage: run_full_comparison.sh <worktree> <results_dir> <server_log>
#
# Safety:
#   - Refuses to start when <results_dir>, <server_log> or the monitor TSV already exists.
#     Existing logs and results are never overwritten.
#   - Every process started here is reaped on normal exit, failure, INT, TERM or HUP:
#     SIGTERM first, then SIGKILL after RUN_REAP_SECONDS (default 20). Only PIDs started
#     by this script are signalled.
#   - SIGKILL sent to this script cannot be handled; leftovers then need manual review.
set -eu

RUN_REAP_SECONDS=${RUN_REAP_SECONDS:-20}
export RUN_REAP_SECONDS

# Bounded termination of one child PID started by this script.
# shellcheck disable=SC2329  # invoked indirectly through the EXIT/signal traps
# reap <pid> [seconds]: the outer wrapper allows the inner wrapper two reap budgets,
# because the inner wrapper reaps its Python child and then the Ollama server.
reap() {
  pid=${1:-}
  budget=${2:-$RUN_REAP_SECONDS}
  [ -n "$pid" ] || return 0
  kill -TERM "$pid" 2>/dev/null || return 0
  waited=0
  while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt "$budget" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  kill -KILL "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}

# Inner mode: runs inside the network namespace started by the outer invocation.
if [ "${1:-}" = "--isolated" ]; then
  trap 'reap "${PY_PID:-}"; reap "${SERVER_PID:-}"' EXIT
  trap 'exit 143' INT TERM HUP
  ip link set lo up
  ollama serve >"$RUN_SERVER_LOG" 2>&1 &
  SERVER_PID=$!
  attempts=0
  until curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/version" >/dev/null 2>&1; do
    attempts=$((attempts + 1))
    if [ "$attempts" -gt 60 ]; then
      echo "isolated ollama did not start" >&2
      exit 3
    fi
    sleep 1
  done
  rc=0
  python3 retrieval_benchmark.py --results "$RUN_RESULTS" &
  PY_PID=$!
  wait "$PY_PID" || rc=$?
  exit "$rc"
fi

if [ "$#" -ne 3 ]; then
  echo "usage: run_full_comparison.sh <worktree> <results_dir> <server_log>" >&2
  exit 2
fi

# All paths are made absolute against the invoking directory BEFORE any cd, so checks and
# writes refer to the same files (relative arguments are never re-based).
absolute() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *) printf '%s/%s\n' "$(pwd)" "$1" ;;
  esac
}
WORKTREE=$(absolute "$1")
RESULTS=$(absolute "$2")
SERVER_LOG=$(absolute "$3")
SELF_DIR=$(cd "$(dirname "$0")" && pwd)
SELF="$SELF_DIR/$(basename "$0")"
MONITOR_LOG="${SERVER_LOG%.log}.host-monitor.tsv"

# Required environment (local paths are never committed):
#   NEXUS_RETRIEVAL_REPO        pinned Nexus checkout
#   BENCHMARK_RETRIEVAL_CONFIG  owner-approved local registry (outside Git)
#   MEASURE_STORE               measurement-only Ollama model store
: "${MEASURE_STORE:?set MEASURE_STORE to the measurement-only Ollama model store}"
: "${BENCHMARK_RETRIEVAL_CONFIG:?set BENCHMARK_RETRIEVAL_CONFIG to the owner-approved local registry}"
: "${NEXUS_RETRIEVAL_REPO:?set NEXUS_RETRIEVAL_REPO to the pinned Nexus checkout}"

# Atomic create-if-absent (noclobber): the check and the creation are one operation, so an
# existing log is refused at the moment it would be written. Only files this run created
# are ever removed again.
claim_new_file() {
  if ! ( set -C; : >"$1" ) 2>/dev/null; then
    echo "refusing to overwrite existing path: $1" >&2
    exit 4
  fi
}
if [ -e "$RESULTS" ]; then
  echo "refusing to overwrite existing path: $RESULTS" >&2
  exit 4
fi

# The approved endpoint is 127.0.0.1:11434 (benchmark_tools.OllamaClient). Inside the
# namespace that port is private, so it does not collide with the host's Ollama.
export PORT=11434
export NEXUS_RETRIEVAL_REPO
export BENCHMARK_RETRIEVAL_CONFIG
export OLLAMA_HOST="127.0.0.1:$PORT"
export OLLAMA_MODELS="$MEASURE_STORE"
export OLLAMA_NUM_PARALLEL=1
export TMPDIR=/dev/shm
export RUN_RESULTS="$RESULTS"
export RUN_SERVER_LOG="$SERVER_LOG"

if ! cd "$WORKTREE" 2>/dev/null; then
  echo "worktree not found: $WORKTREE" >&2
  exit 2
fi

claim_new_file "$SERVER_LOG"
if ! ( set -C; : >"$MONITOR_LOG" ) 2>/dev/null; then
  rm -f "$SERVER_LOG"
  echo "refusing to overwrite existing path: $MONITOR_LOG" >&2
  exit 4
fi

# Host-wide counters every 5 s. This loop is the only extra process started here.
(
  printf 'utc\tmem_available_kb\tswap_free_kb\tpswpout_pages\tloadavg1\n'
  while :; do
    printf '%s\t%s\t%s\t%s\t%s\n' \
      "$(date -u +%FT%TZ)" \
      "$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)" \
      "$(awk '/^SwapFree:/{print $2}' /proc/meminfo)" \
      "$(awk '/^pswpout /{print $2}' /proc/vmstat)" \
      "$(cut -d' ' -f1 /proc/loadavg)"
    sleep 5
  done
) >"$MONITOR_LOG" 2>&1 &
MONITOR_PID=$!
INNER_PID=""

# shellcheck disable=SC2329  # invoked indirectly through the EXIT trap
cleanup() {
  reap "$INNER_PID" $((RUN_REAP_SECONDS * 2 + 5))
  reap "$MONITOR_PID"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

rc=0
unshare -rn sh "$SELF" --isolated &
INNER_PID=$!
wait "$INNER_PID" || rc=$?
exit "$rc"
