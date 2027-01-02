#!/bin/sh
# Full-corpus embedding comparison (Issue #31) inside a loopback-enabled network
# namespace. Starts a measurement-only ollama serve inside the namespace (the
# host-side server is not reachable from it), runs the retrieval suite, then
# stops only the processes this script started.
#
# usage: run_full_comparison.sh <worktree> <results_dir> <server_log>
set -eu

WORKTREE=$1
RESULTS=$2
SERVER_LOG=$3
# Required environment (local paths are never committed):
#   NEXUS_RETRIEVAL_REPO        pinned Nexus checkout
#   BENCHMARK_RETRIEVAL_CONFIG  owner-approved local registry (outside Git)
#   MEASURE_STORE               measurement-only Ollama model store
: "${MEASURE_STORE:?set MEASURE_STORE to the measurement-only Ollama model store}"
: "${BENCHMARK_RETRIEVAL_CONFIG:?set BENCHMARK_RETRIEVAL_CONFIG to the owner-approved local registry}"
# The approved endpoint is 127.0.0.1:11434 (benchmark_tools.OllamaClient). Inside the
# namespace that port is private, so it does not collide with the host's Ollama.
export PORT=11434

: "${NEXUS_RETRIEVAL_REPO:?set NEXUS_RETRIEVAL_REPO to the pinned Nexus checkout}"
export NEXUS_RETRIEVAL_REPO
export BENCHMARK_RETRIEVAL_CONFIG
export OLLAMA_HOST="127.0.0.1:$PORT"
export OLLAMA_MODELS="$MEASURE_STORE"
export OLLAMA_NUM_PARALLEL=1
export TMPDIR=/dev/shm
export RUN_RESULTS="$RESULTS"
export RUN_SERVER_LOG="$SERVER_LOG"

cd "$WORKTREE"

# Host-wide counters every 5 s. This loop is the only extra process started here.
MONITOR_LOG="${SERVER_LOG%.log}.host-monitor.tsv"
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
monitor=$!

rc=0
unshare -rn sh -c '
  set -eu
  ip link set lo up
  ollama serve >"$RUN_SERVER_LOG" 2>&1 &
  server=$!
  attempts=0
  until curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/version" >/dev/null 2>&1; do
    attempts=$((attempts + 1))
    if [ "$attempts" -gt 60 ]; then
      kill "$server" 2>/dev/null || true
      echo "isolated ollama did not start" >&2
      exit 3
    fi
    sleep 1
  done
  rc=0
  python3 retrieval_benchmark.py --results "$RUN_RESULTS" || rc=$?
  kill "$server" 2>/dev/null || true
  wait "$server" 2>/dev/null || true
  exit "$rc"
' || rc=$?

kill "$monitor" 2>/dev/null || true
wait "$monitor" 2>/dev/null || true
exit "$rc"
