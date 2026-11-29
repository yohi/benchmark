import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from autotune import failure_record, publish_record

class AutotuneFailureTests(unittest.TestCase):
    def test_timeout_bytes(self):
        err = subprocess.TimeoutExpired(["worker"], 1, stderr=b"bad\xff")
        r = failure_record(1, 1, err)
        self.assertEqual(r["stderr"], "bad\ufffd")
        self.assertEqual(json.loads(json.dumps(r)), r)

    def test_text_and_missing_stderr(self):
        self.assertEqual(failure_record(2, 8, subprocess.CalledProcessError(1, ["x"], stderr="x"*2000))["stderr"], "x"*1000)
        self.assertEqual(failure_record(2, 8, ValueError())["stderr"], "")

    def test_publish_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"result.json"
            publish_record(p, {"ok": True})
            with self.assertRaises(FileExistsError):
                publish_record(p, {"ok": False})
            self.assertEqual(json.loads(p.read_text()), {"ok": True})
            q = Path(d)/"invalid.json"
            with self.assertRaises(ValueError):
                publish_record(q, {"bad": float("nan")})
            self.assertFalse(q.exists())
            self.assertEqual(list(Path(d).iterdir()), [p])
