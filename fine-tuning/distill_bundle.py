"""Package the fixed P2 dataset locally; no transfer or overwrite."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import zipfile

from distill_contract import load_dataset
from local_paths import existing_directory, existing_file, new_output
from real_search.benchmark import digest

EXPECTED_SHA = {"train": "5157c485f659f6547e8f7b91d81b8bbdedb5cd91a47216187f58d6fc0c6a133e", "dev": "ca802ad8eb439bed92d3af01a8bf093e0ec884ae5fad508ef10bfb07dbad478a"}
EXPECTED_COUNTS = {"train": 1940, "dev": 600}
SOURCE = "cb8d613eecee3986e9c07c02221ad994de2614e4"
NAMES = ("train.jsonl", "dev.jsonl", "distillation-manifest.json")
MAX_BYTES = 200 * 1024**2


def pack(data, output):
    data = existing_directory(data)
    out = new_output(output)
    if out == data or data in out.parents:
        raise ValueError("archive must be outside dataset")
    paths = {name: existing_file(data / name) for name in NAMES}
    if any(path.parent != data for path in paths.values()):
        raise ValueError("dataset files must be inside selected root")
    if sum(p.stat().st_size for p in paths.values()) > MAX_BYTES:
        raise ValueError("dataset size limit")
    manifest, _ = load_dataset(data)
    if (manifest["sha256"] != EXPECTED_SHA or manifest["counts"] != EXPECTED_COUNTS
            or manifest["source_commit"] != SOURCE):
        raise ValueError("fixed P2 dataset identity mismatch")
    identity = {name: digest(path) for name, path in paths.items()}
    if any(identity[s+".jsonl"] != EXPECTED_SHA[s] for s in EXPECTED_SHA):
        raise ValueError("split hash changed")
    fd, temp = tempfile.mkstemp(prefix=".distill-", dir=out.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, path in paths.items():
                z.write(path, name)
        with zipfile.ZipFile(temp) as z:
            if z.namelist() != list(NAMES) or z.testzip() is not None:
                raise ValueError("invalid archive")
            import hashlib
            for name in NAMES:
                with z.open(name) as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != identity[name]:
                        raise ValueError("archive member identity mismatch")
        if any(digest(path) != identity[name] for name, path in paths.items()):
            raise ValueError("source changed during packaging")
        os.link(temp, out)
    finally:
        os.unlink(temp)
    return {"status": "PACKAGED_LOCAL_NOT_TRANSFERRED", "path": str(out),
            "bytes": out.stat().st_size, "sha256": digest(out), "members": identity}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True)
    p.add_argument("--output", required=True)
    a = p.parse_args()
    print(json.dumps(pack(a.data, a.output), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
