"""Fail-closed execution boundary for untrusted, model-generated Python.

Uses the distribution's bubblewrap inside a transient systemd user scope. No
host working directory is mounted: sources travel over stdin, and expected
values never enter the sandbox. The host process is the only grader: it compares
raw results, and it alone runs the fixed correct and mutant implementations that
generated tests call. Sources the gate cannot vouch for are not executed.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

import benchmark_tools
import coding_source_gate

BWRAP = Path("/usr/bin/bwrap")
SYSTEMD_RUN = Path("/usr/bin/systemd-run")
PYTHON = Path("/usr/bin/python3")
WALL_TIMEOUT_SECONDS = 15
MAX_OUTPUT_BYTES = 64 * 1024
# Scratch space: a size-limited private tmpfs that exists only inside the sandbox.
SCRATCH_DIR = "/scratch"
MAX_TARGET_CALLS = 200
MAX_ITEMS = 1000
MAX_NUMBER = 10**12
# Observation errors that say nothing about the model; such results are never scored.
UNSCORABLE_ERRORS = frozenset(
    {"TASK_TIMEOUT", "SANDBOX_INFRA_FAILED", "SANDBOX_TERMINATED_UNKNOWN"}
)
CGROUP_PROPERTIES = (
    "MemoryMax=512M", "MemorySwapMax=0", "TasksMax=32", "CPUQuota=100%",
    "RuntimeMaxSec=12",
)

# Runs inside the sandbox, next to untrusted code, so it decides nothing and holds no
# expectations or implementations. It only relays observations to the host.
HARNESS = r"""
import io, json, os, resource, sys, types

readline = sys.stdin.buffer.readline
request = json.loads(readline())
channel = os.dup(1)
null = os.open("/dev/null", os.O_RDWR)
os.dup2(null, 1)
os.dup2(null, 2)
for name, value in (("AS", 256 << 20), ("CPU", 5), ("FSIZE", 1 << 20),
                    ("NOFILE", 64), ("NPROC", 16), ("CORE", 0)):
    resource.setrlimit(getattr(resource, "RLIMIT_" + name), (value, value))
dumps, loads, write, leave = json.dumps, json.loads, os.write, os._exit
ERRORS = {"ValueError": ValueError, "TypeError": TypeError, "KeyError": KeyError}


def send(message):
    data = (dumps({"nonce": request["nonce"], **message}) + "\n").encode()
    while data:
        data = data[write(channel, data):]


def emit(payload):
    send({"data": payload})
    leave(0)


def total(items):
    # The implementation under test lives in the host process.
    send({"call": items})
    reply = loads(readline())
    if "raised" in reply:
        raise ERRORS.get(reply["raised"], Exception)()
    return reply["value"]


def plain(value):
    if value is None or type(value) in (int, str):
        return value
    if type(value) is list:
        return [plain(item) for item in value]
    raise TypeError("unsupported result type")


def load(name, source):
    module = types.ModuleType(name)
    sys.modules[name] = module
    exec(compile(source, name + ".py", "exec"), module.__dict__)
    return module


def probe():
    import socket
    def writable(path):
        try:
            open(path, "w").close()
            return True
        except OSError:
            return False
    try:
        socket.create_connection(("127.0.0.1", 11434), 1)
        network = True
    except OSError:
        network = False
    try:
        os.unshare(os.CLONE_NEWUSER)
        nested = True
    except OSError:
        nested = False
    return {
        "unprivileged": os.getuid() == 65534,
        "no_host_dirs": not any(os.path.exists(p) for p in ("/home", "/etc", "/run", "/var", "/root")),
        "loopback_only": [n for _, n in socket.if_nameindex()] == ["lo"],
        "no_host_network": not network,
        "read_only": not writable("/usr/x") and not writable("/x"),
        "clean_env": "HOME" not in os.environ,
        "private_pids": len([p for p in os.listdir("/proc") if p.isdigit()]) <= 3,
        "no_nested_userns": not nested,
    }


send({"ready": True})
try:
    if request["mode"] == "probe":
        emit(probe())
    elif request["mode"] == "call":
        function = load("target", request["source"]).__dict__[request["function"]]
        args = request["args"]
        try:
            result = {"value": plain(function(*args))}
        except ValueError:
            result = {"raised": "ValueError"}
        result["args_after"] = [plain(a) for a in args]
        emit(result)
    else:
        import unittest
        target = types.ModuleType("target")
        target.total = total
        sys.modules["target"] = target
        tests = load("test_candidate", request["source"])
        suite = unittest.defaultTestLoader.loadTestsFromModule(tests)
        outcome = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        emit({"ran": outcome.testsRun - len(outcome.skipped), "successful": outcome.wasSuccessful()})
except BaseException as error:
    emit({"error": type(error).__name__})
"""


def _bounded(items: Any) -> bool:
    """Arguments come from untrusted code; keep host evaluation cheap."""
    if type(items) is not list or len(items) > MAX_ITEMS:
        return False
    return all(
        type(item) is dict and all(
            type(value) in (int, float) and abs(value) <= MAX_NUMBER for value in item.values()
        )
        for item in items
    )


def _observe(function: Callable[[Any], Any], items: Any) -> dict[str, Any]:
    if not _bounded(items):
        return {"raised": "TypeError"}
    try:
        return {"value": function(items)}
    except Exception as exc:
        return {"raised": type(exc).__name__}


def _fixture_function(source: str, name: str) -> Callable[[Any], Any]:
    """Compile a hash-pinned fixture. Never pass generated code here."""
    namespace: dict[str, Any] = {}
    exec(compile(source, "<fixture>", "exec"), namespace)
    return namespace[name]


class _Unscorable(Exception):
    pass


def _trusted(path: Path) -> bool:
    try:
        info = path.resolve(strict=True).stat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    )


def _cgroup_controllers_delegated() -> bool:
    uid = os.getuid()
    path = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.controllers")
    try:
        return {"cpu", "memory", "pids"} <= set(path.read_text().split())
    except OSError:
        return False


class Sandbox:
    def _command(self) -> list[str]:
        python = str(PYTHON.resolve())
        command = [str(SYSTEMD_RUN), "--user", "--scope", "--quiet", "--collect"]
        for item in CGROUP_PROPERTIES:
            command += ["-p", item]
        command += [
            "--", str(BWRAP), "--unshare-all", "--unshare-user", "--disable-userns",
            "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL",
            "--uid", "65534", "--gid", "65534",
            "--ro-bind", python, python,
            "--ro-bind", "/usr/lib", "/usr/lib",
            "--ro-bind-try", "/usr/lib64", "/usr/lib64",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--proc", "/proc", "--dev", "/dev",
            "--size", str(16 << 20), "--tmpfs", SCRATCH_DIR,
            "--remount-ro", "/", "--chdir", SCRATCH_DIR,
            python, "-I", "-S", "-B", "-c", HARNESS,
        ]
        return command

    def _run(
        self,
        request: dict[str, Any],
        serve: Callable[[Any], dict[str, Any]] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Return the harness observation, or {"error": ...}. Never runs unsandboxed."""
        nonce = secrets.token_hex(16)
        wall = WALL_TIMEOUT_SECONDS
        if deadline is not None:
            wall = min(wall, deadline - time.monotonic())
            if wall <= 0:
                return {"error": "TASK_TIMEOUT"}
        env = {
            key: os.environ[key]
            for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
            if key in os.environ
        }
        try:
            process = subprocess.Popen(
                self._command(), env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except OSError:
            return {"error": "SANDBOX_INFRA_FAILED"}
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            process.kill()

        def send(message: dict[str, Any]) -> None:
            try:
                process.stdin.write(json.dumps(message).encode() + b"\n")
                process.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass  # The missing observation is reported below.

        timer = threading.Timer(wall, expire)
        timer.start()
        observation: dict[str, Any] | None = None
        failure = None
        ready = False
        try:
            send({**request, "nonce": nonce})
            received = calls = 0
            while failure is None:
                line = process.stdout.readline(MAX_OUTPUT_BYTES + 1)
                if not line:
                    break
                received += len(line)
                if received > MAX_OUTPUT_BYTES:
                    failure = "OUTPUT_LIMIT"
                    break
                try:
                    reply = benchmark_tools.parse_strict_json(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    reply = None
                if observation is not None or not isinstance(reply, dict) or reply.get("nonce") != nonce:
                    failure = "INVALID_SANDBOX_OUTPUT"
                elif not ready:
                    if set(reply) == {"nonce", "ready"} and reply["ready"] is True:
                        ready = True
                    else:
                        failure = "INVALID_SANDBOX_OUTPUT"
                elif serve is not None and set(reply) == {"nonce", "call"}:
                    calls += 1
                    if calls > MAX_TARGET_CALLS:
                        failure = "OUTPUT_LIMIT"
                    else:
                        send(serve(reply["call"]))
                elif set(reply) == {"nonce", "data"} and isinstance(reply["data"], dict):
                    observation = reply["data"]
                else:
                    failure = "INVALID_SANDBOX_OUTPUT"
            if failure:
                process.kill()
            process.wait()
        finally:
            timer.cancel()
            process.kill()
            process.wait()
            process.stdout.close()
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
        if deadline is not None and time.monotonic() > deadline:
            return {"error": "TASK_TIMEOUT"}
        if not ready:
            # No generated code has run yet, so this cannot be the model's fault.
            return {"error": "SANDBOX_INFRA_FAILED"}
        if failure == "OUTPUT_LIMIT":  # A limit the host itself observed and enforced.
            return {"error": failure}
        if timed_out.is_set() or failure or process.returncode != 0 or observation is None:
            # Nothing shows whether the code or something outside it ended the run.
            return {"error": "SANDBOX_TERMINATED_UNKNOWN"}
        return observation

    def probe(self) -> tuple[bool, str | None]:
        if not all(_trusted(path) for path in (BWRAP, SYSTEMD_RUN, PYTHON)):
            return False, "trusted system bwrap, systemd-run and python3 are required"
        if not _cgroup_controllers_delegated():
            return False, "cpu/memory/pids cgroup controllers are not delegated"
        observed = self._run({"mode": "probe"})
        failed = sorted(key for key, value in observed.items() if value is not True)
        if failed or len(observed) != 8:
            return False, f"isolation probe failed: {', '.join(failed) or 'incomplete'}"
        return True, None

    def identity(self) -> dict[str, Any]:
        return {
            "kind": "bubblewrap+systemd-scope",
            "grader_sha256": hashlib.sha256(
                Path(__file__).read_bytes() + Path(coding_source_gate.__file__).read_bytes()
            ).hexdigest(),
            "limits": list(CGROUP_PROPERTIES),
        }

    def _scored_run(
        self,
        request: dict[str, Any],
        serve: Callable[[Any], dict[str, Any]] | None,
        deadline: float | None,
    ) -> dict[str, Any]:
        if deadline is not None and time.monotonic() >= deadline:
            raise _Unscorable("TASK_TIMEOUT")
        observed = self._run(request, serve, deadline=deadline)
        if observed.get("error") in UNSCORABLE_ERRORS:
            raise _Unscorable(observed["error"])
        return observed

    def grade(
        self, case: dict[str, Any], source: str, deadline: float | None = None
    ) -> dict[str, Any]:
        """passed is None when the result could not be scored reliably.

        deadline is an absolute time.monotonic() value shared with the whole task.
        """
        reason = coding_source_gate.verify_source(source, case["kind"])
        if reason:
            return {"passed": False if reason == "SYNTAX_ERROR" else None, "failure_code": reason}
        try:
            if case["kind"] == "mutation":
                return self._grade_mutation(case, source, deadline)
            return self._grade_checks(case, source, deadline)
        except _Unscorable as exc:
            return {"passed": None, "failure_code": str(exc)}

    def _grade_checks(
        self, case: dict[str, Any], source: str, deadline: float | None
    ) -> dict[str, Any]:
        passed_checks = 0
        failure = None
        for check in case["checks"]:
            observed = self._scored_run({
                "mode": "call", "source": source,
                "function": case["function"], "args": check["args"],
            }, None, deadline)
            expected = (
                {"raised": check["raises"]} if "raises" in check else {"value": check["expected"]}
            )
            expected["args_after"] = check["args"]
            if benchmark_tools._same_json_value(observed, expected):
                passed_checks += 1
            else:
                failure = failure or observed.get("error") or "TEST_FAILED"
                if "error" in observed:
                    break
        return {
            "passed": passed_checks == len(case["checks"]),
            "failure_code": failure,
            "tests_passed": passed_checks,
            "tests_total": len(case["checks"]),
        }

    def _run_tests(
        self, case: dict[str, Any], source: str, implementation: str, deadline: float | None
    ) -> tuple[dict[str, Any], int, bool]:
        """Return (claim, calls observed, whether behaviour differed from correct)."""
        correct = _fixture_function(case["correct"], case["function"])
        under_test = _fixture_function(implementation, case["function"])
        calls = 0
        diverged = False

        def serve(items: Any) -> dict[str, Any]:
            nonlocal calls, diverged
            calls += 1
            answer = _observe(under_test, items)
            diverged = diverged or repr(answer) != repr(_observe(correct, items))
            return answer

        claim = self._scored_run({"mode": "tests", "source": source}, serve, deadline)
        valid = (
            set(claim) == {"ran", "successful"}
            and type(claim["ran"]) is int and claim["ran"] >= 1
            and type(claim["successful"]) is bool
        )
        return (claim if valid else {"error": claim.get("error", "NO_TESTS_OR_INVALID")}), calls, diverged

    def _grade_mutation(
        self, case: dict[str, Any], source: str, deadline: float | None
    ) -> dict[str, Any]:
        claim, calls, _ = self._run_tests(case, source, case["correct"], deadline)
        result: dict[str, Any] = {
            "passed": False, "failure_code": None, "tests_total": claim.get("ran"),
            "mutants_detected": 0, "mutants_total": len(case["mutants"]),
        }
        if claim.get("successful") is not True or calls < 1:
            result["failure_code"] = claim.get("error") or "TESTS_FAIL_ON_CORRECT_CODE"
            return result
        # A detection needs both a completed failing run and a difference the host itself saw.
        for mutant in case["mutants"]:
            claim, _, diverged = self._run_tests(case, source, mutant, deadline)
            result["mutants_detected"] += claim.get("successful") is False and diverged
        result["passed"] = result["mutants_detected"] == len(case["mutants"])
        if not result["passed"]:
            result["failure_code"] = "MUTANT_SURVIVED"
        return result
