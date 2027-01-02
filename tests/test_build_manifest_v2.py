import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "embedding-corpus" / "build_manifest_v2.py"
REVISION = "cb8d613eecee3986e9c07c02221ad994de2614e4"
ROOT = "/fixed/nexus-checkout"


def _capture_bytes():
    rows = [
        {"kind": "legacy", "path": "src/a.ts", "order": 0, "startLine": 1,
         "endLine": 3, "id": f"{ROOT}/src/a.ts:1-3:x", "content": "alpha anchor"},
        {"kind": "structured", "path": "src/a.ts", "order": 1, "startLine": 4,
         "endLine": 6, "id": f"{ROOT}/src/a.ts:4-6:y", "content": "beta anchor"},
    ]
    return ("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n").encode("utf-8")


class BuildManifestV2GuardTests(unittest.TestCase):
    """The build script must enforce its checks even when run with python -O."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.base = Path(self.tmp.name)
        self.capture_dir = self.base / "capture"
        self.capture_dir.mkdir()
        self.raw = _capture_bytes()
        (self.capture_dir / "chunks.jsonl").write_bytes(self.raw)
        self.sha = hashlib.sha256(self.raw).hexdigest()

    def tearDown(self):
        self.tmp.cleanup()

    def write_summary(self, **overrides):
        summary = {
            "source_revision": REVISION,
            "chunks_jsonl_sha256": self.sha,
            "total_chunks": 2,
        }
        summary.update(overrides)
        (self.capture_dir / "capture-summary.json").write_text(
            json.dumps(summary), encoding="utf-8",
        )

    def run_script(self, out_name, *, optimize):
        out = self.base / out_name
        cmd = [sys.executable]
        if optimize:
            cmd.append("-O")
        cmd += [str(SCRIPT), str(REPO), str(self.capture_dir), ROOT, str(out)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return result, out

    def test_consistent_capture_is_written_under_optimize(self):
        self.write_summary()
        result, out = self.run_script("ok.json", optimize=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(out.exists())
        manifest = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(manifest["chunk_count"], 2)

    def test_mismatches_are_rejected_under_optimize(self):
        cases = {
            "capture revision differs": {"source_revision": "0" * 40},
            "capture summary hash differs": {"chunks_jsonl_sha256": "0" * 64},
            "capture row count differs": {"total_chunks": 3},
        }
        for message, overrides in cases.items():
            with self.subTest(message=message):
                self.write_summary(**overrides)
                out_name = f"bad-{len(message)}.json"
                result, out = self.run_script(out_name, optimize=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(out.exists(), "no manifest may be written on failure")

    def test_mismatch_is_rejected_without_optimize(self):
        self.write_summary(source_revision="0" * 40)
        result, out = self.run_script("plain.json", optimize=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("capture revision differs", result.stderr)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
