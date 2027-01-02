"""Offline checks for tools/embedding-corpus/run_full_comparison.sh (F-040-04, F-040-05).

Harmless stand-ins replace curl, ollama and python3 on PATH; no real service or model is used.
The isolated network namespace is the only real facility (skipped when unavailable).
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "embedding-corpus" / "run_full_comparison.sh"

CURL_SHIM = "#!/bin/sh\nexit 0\n"
PY_SHIM = """#!/bin/sh
echo $$ > "$FAKE_PID_DIR/python.pid"
if [ "${FAKE_MODE:-normal}" = "hang" ]; then
  exec sleep 1000
fi
# Normal mode: wait until the ollama stand-in has published its PID, so the reap path is
# exercised on a started child rather than racing its start-up.
while [ ! -s "$FAKE_PID_DIR/ollama.pid" ]; do sleep 0.1; done
exit 0
"""
OLLAMA_SHIM = f"""#!{sys.executable} -I
import os, pathlib, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)  # forces the bounded SIGKILL fallback
pathlib.Path(os.environ["FAKE_PID_DIR"], "ollama.pid").write_text(str(os.getpid()))
time.sleep(1000)
"""


def _is_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _namespace_available() -> bool:
    if not (shutil.which("unshare") and shutil.which("ip") and shutil.which("sh")):
        return False
    probe = subprocess.run(
        ["unshare", "-rn", "sh", "-c", "ip link set lo up"],
        capture_output=True, timeout=30, check=False,
    )
    return probe.returncode == 0


@unittest.skipUnless(_namespace_available(), "unshare -rn with ip is required")
class RunFullComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run-full-comparison-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.pids = self.tmp / "pids"
        self.pids.mkdir()
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.registry = self.tmp / "registry.json"
        self.registry.write_text("{}\n")
        self.repo = self.tmp / "nexus"
        self.repo.mkdir()
        self._write_shim("curl", CURL_SHIM)
        self._write_shim("python3", PY_SHIM)
        self._write_shim("ollama", OLLAMA_SHIM)

    def tearDown(self):
        for name in ("ollama.pid", "python.pid"):
            pid = _read_pid(self.pids / name)
            if pid and _is_alive(pid):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_shim(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def _env(self, mode="normal"):
        env = dict(os.environ)
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "MEASURE_STORE": str(self.store),
            "BENCHMARK_RETRIEVAL_CONFIG": str(self.registry),
            "NEXUS_RETRIEVAL_REPO": str(self.repo),
            "FAKE_PID_DIR": str(self.pids),
            "FAKE_MODE": mode,
            "RUN_REAP_SECONDS": "2",
        })
        return env

    def _paths(self, name):
        results = self.tmp / f"results-{name}"
        server_log = self.tmp / f"guard-{name}.log"
        monitor = self.tmp / f"guard-{name}.host-monitor.tsv"
        return results, server_log, monitor

    def test_existing_artifacts_are_refused_and_nothing_starts(self):
        results, server_log, monitor = self._paths("refuse")
        server_log.write_text("previous run log\n")
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.worktree), str(results), str(server_log)],
            env=self._env(), capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertEqual(server_log.read_text(), "previous run log\n")
        self.assertFalse(monitor.exists())
        self.assertIsNone(_read_pid(self.pids / "ollama.pid"))

    def test_relative_arguments_are_resolved_before_cd_and_protected_in_place(self):
        # Invoked from self.tmp with relative paths; the worktree is a different directory.
        (self.tmp / "rel-server.log").write_text("previous run log\n")
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.worktree), "rel-results", "rel-server.log"],
            env=self._env(), cwd=self.tmp, capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertEqual((self.tmp / "rel-server.log").read_text(), "previous run log\n")
        self.assertFalse((self.tmp / "rel-server.host-monitor.tsv").exists())
        self.assertFalse((self.worktree / "rel-server.log").exists())
        self.assertIsNone(_read_pid(self.pids / "ollama.pid"))

    def test_relative_run_writes_logs_next_to_the_invocation_directory(self):
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.worktree), "rel-results", "rel-guard.log"],
            env=self._env(), cwd=self.tmp, capture_output=True, text=True, timeout=180, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.tmp / "rel-guard.log").exists())
        self.assertTrue((self.tmp / "rel-guard.host-monitor.tsv").exists())
        self.assertFalse((self.worktree / "rel-guard.log").exists())

    def test_missing_worktree_is_refused_without_creating_logs(self):
        results, server_log, monitor = self._paths("nowt")
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.tmp / "no-such-worktree"), str(results), str(server_log)],
            env=self._env(), capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(server_log.exists())
        self.assertFalse(monitor.exists())

    def test_normal_run_reaps_its_children(self):
        results, server_log, monitor = self._paths("normal")
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.worktree), str(results), str(server_log)],
            env=self._env(), capture_output=True, text=True, timeout=180, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(monitor.exists())
        ollama_pid = _read_pid(self.pids / "ollama.pid")
        self.assertIsNotNone(ollama_pid)
        self.assertFalse(_is_alive(ollama_pid), "namespace ollama stand-in must be reaped")

    def test_interrupted_run_reaps_its_children_within_a_bounded_time(self):
        results, server_log, monitor = self._paths("interrupt")
        proc = subprocess.Popen(
            ["sh", str(SCRIPT), str(self.worktree), str(results), str(server_log)],
            env=self._env("hang"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if (_read_pid(self.pids / "python.pid") and _read_pid(self.pids / "ollama.pid")):
                    break
                time.sleep(0.2)
            ollama_pid = _read_pid(self.pids / "ollama.pid")
            python_pid = _read_pid(self.pids / "python.pid")
            self.assertTrue(ollama_pid and python_pid, "stand-ins did not start")

            started = time.monotonic()
            proc.terminate()  # SIGTERM to the wrapper only
            proc.communicate(timeout=60)
            elapsed = time.monotonic() - started

            self.assertLess(elapsed, 40, "wrapper must finish within its reap budget")
            self.assertEqual(proc.returncode, 143)
            self.assertFalse(_is_alive(python_pid), "the run's Python child must be reaped")
            self.assertFalse(_is_alive(ollama_pid), "the ignoring Ollama stand-in must be killed")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
