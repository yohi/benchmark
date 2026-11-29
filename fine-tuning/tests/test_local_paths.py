import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from local_paths import existing_directory, existing_file, model_directory, new_output, relative_source_path, write_new_text
from dataset_generator.extractor import collect
from real_search.benchmark import source_reader


class LocalPathTests(unittest.TestCase):
    def test_explicit_absolute_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            f = root / "input.jsonl"
            f.write_text("source")
            self.assertEqual(existing_file(f), f.resolve())
            self.assertEqual(existing_directory(root), root.resolve())
            self.assertEqual(new_output(root / "new"), root.resolve() / "new")
            self.assertEqual(new_output(root / "missing" / "nested"), root.resolve() / "missing" / "nested")
            with self.assertRaises(ValueError):
                existing_file(root)
            if hasattr(os, "mkfifo"):
                fifo = root / "fifo"
                os.mkfifo(fifo)
                with self.assertRaises(ValueError):
                    existing_file(fifo)

    def test_no_overwrite_or_dangling_output_link(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "original"
            write_new_text(target, "original")
            for p in (target, root / "link"):
                if p != target:
                    p.symlink_to(root / "absent")
                with self.assertRaises(FileExistsError):
                    new_output(p)
                with self.assertRaises(FileExistsError):
                    write_new_text(p, "replacement")
            self.assertEqual(target.read_text(), "original")
            self.assertFalse((root / "absent").exists())

    def test_model_descendant_link_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            model = root / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            self.assertEqual(model_directory(model), model.resolve())
            outside = root / "outside"
            outside.write_text("private")
            (model / "tokenizer.json").symlink_to(outside)
            with self.assertRaises(ValueError):
                model_directory(model)

    def test_relative_source_paths(self):
        for p in ("../outside", "/absolute", "src/../x", "", "a//b", "x\x00y"):
            with self.subTest(p=p), self.assertRaises(ValueError):
                relative_source_path(p)
        self.assertEqual(relative_source_path("src/a.ts"), "src/a.ts")


class GitInputTests(unittest.TestCase):
    def test_literal_blob_and_revision_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            def git(*args):
                return subprocess.run(["git", "-C", d, *args], capture_output=True, check=True, text=True).stdout
            git("init", "-q")
            (root / "a.py").write_text("def hello():\n    return 123\n")
            (root / "b.py").write_text("def world():\n    return 456\n")
            (root / "alias.py").symlink_to("a.py")
            git("add", "--", "a.py", "b.py", "alias.py")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
            revision = git("rev-parse", "HEAD").strip()
            read = source_reader(root, revision)
            self.assertIn("return 123", read("a.py"))
            for path in ("*.py", ":(glob)a.py", "alias.py", "../a.py"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    read(path)
            with self.assertRaises(ValueError):
                source_reader(root, "--help")
            with self.assertRaises(ValueError):
                collect(root, "--help", ["a.py"], 10, 1000)
            self.assertEqual(collect(root, "HEAD", ["a.py"], 10, 1000)[0], revision)
