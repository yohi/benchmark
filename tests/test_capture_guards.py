"""Runs the offline TypeScript checks for the Nexus capture helpers (F-040-01, F-040-04)."""

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "tests" / "capture" / "capture_guards_check.ts"


def _node_runs_typescript_sources():
    """True when node and git exist and node accepts --experimental-strip-types.

    The repository sets no Node minimum version, so an older Node is skipped, not failed.
    """
    if not (shutil.which("node") and shutil.which("git")):
        return False
    probe = subprocess.run(
        ["node", "--experimental-strip-types", "-e", ""],
        capture_output=True, text=True, timeout=60, check=False,
    )
    return probe.returncode == 0


@unittest.skipUnless(
    _node_runs_typescript_sources(),
    "node with --experimental-strip-types and git are required",
)
class CaptureGuardsTests(unittest.TestCase):
    def test_pinned_git_reads_and_output_rules_hold(self):
        result = subprocess.run(
            ["node", "--experimental-strip-types", str(CHECK)],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        # Node may print an experimental warning on stderr; the check result is the exit code.
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("capture_guards_check: OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
