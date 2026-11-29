import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from distill_bundle import pack, NAMES, SOURCE, EXPECTED_COUNTS
from real_search.benchmark import digest


class BundleTests(unittest.TestCase):
    def test_exact_members_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            for name in NAMES:
                (data / name).write_text(name)
            (data / "test.jsonl").write_text("excluded")
            hashes = {s: digest(data / f"{s}.jsonl") for s in ("train", "dev")}
            meta = {"sha256": hashes, "counts": EXPECTED_COUNTS, "source_commit": SOURCE}
            with patch("distill_bundle.EXPECTED_SHA", hashes), patch("distill_bundle.load_dataset", return_value=(meta, {})):
                result = pack(data, root / "data.zip")
                self.assertEqual(result["sha256"], digest(root / "data.zip"))
                with zipfile.ZipFile(root / "data.zip") as z:
                    self.assertEqual(z.namelist(), list(NAMES))
                    self.assertIsNone(z.testzip())
                with self.assertRaises(FileExistsError):
                    pack(data, root / "data.zip")
                with self.assertRaises(ValueError):
                    pack(data, data / "nested.zip")
                (data / "train.jsonl").write_text("changed")
                with self.assertRaises(ValueError):
                    pack(data, root / "bad.zip")
                self.assertFalse((root / "bad.zip").exists())

    def test_fixed_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            for name in NAMES:
                (data / name).write_text(name)
            with patch("distill_bundle.load_dataset", return_value=({"sha256": {}, "counts": {}, "source_commit": SOURCE}, {})):
                with self.assertRaises(ValueError):
                    pack(data, root / "bad.zip")
            self.assertFalse((root / "bad.zip").exists())
