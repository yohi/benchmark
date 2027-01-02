"""Build and verify the corpus manifest v2 from a native capture (outside Git).

usage: python3 build_manifest_v2.py <worktree> <capture_dir> <nexus_root> <out_manifest>

Writes the manifest only after regenerating it twice from the capture and
checking that both builds are identical and that the validator accepts them.
"""

import json
import sys
from pathlib import Path

worktree, capture_dir, nexus_root, out_path = (Path(value) for value in sys.argv[1:5])
sys.path.insert(0, str(worktree))

import corpus_manifest  # noqa: E402

REVISION = "cb8d613eecee3986e9c07c02221ad994de2614e4"


def require(condition, message):
    # Explicit check instead of assert: asserts are stripped under python -O / PYTHONOPTIMIZE.
    if not condition:
        raise ValueError(message)

CHUNKER = {
    "id": "nexus-native-pipeline",
    "config": {
        "source": "IndexPipeline.readAndChunkFile",
        "legacy_chunker": "Chunker",
        "structured_parser": "plugin createStructuredParser",
        "maxChunkChars": 1000,
        "maxFileBytes": 1048576,
    },
}

chunks_path = capture_dir / "chunks.jsonl"
rows, chunks_sha = corpus_manifest.load_chunk_rows(chunks_path, nexus_root=str(nexus_root))
summary = json.loads((capture_dir / "capture-summary.json").read_text(encoding="utf-8"))
require(summary["source_revision"] == REVISION, "capture revision differs")
require(summary["chunks_jsonl_sha256"] == chunks_sha, "capture summary hash differs")
require(summary["total_chunks"] == len(rows), "capture row count differs")

first = corpus_manifest.build_corpus_manifest_v2(
    rows, source_revision=REVISION, chunk_source_sha256=chunks_sha,
    chunker=CHUNKER, owner_approved_complete=True,
)
second = corpus_manifest.build_corpus_manifest_v2(
    rows, source_revision=REVISION, chunk_source_sha256=chunks_sha,
    chunker=CHUNKER, owner_approved_complete=True,
)
require(first == second, "regeneration is not deterministic")
verified = corpus_manifest.validate_corpus_manifest_v2(
    first, source_revision=REVISION, rows=rows, chunk_source_sha256=chunks_sha,
    expected_manifest_sha256=first["manifest_sha256"],
)
require(len(verified["chunks"]) == len(rows) == first["chunk_count"], "chunk count differs")
ids = [chunk["id"] for chunk in first["chunks"]]
require(len(ids) == len(set(ids)), "derived ids are not unique")
native_ids = {chunk["native_id"] for chunk in first["chunks"]}
require(not any(value.startswith("/") for value in native_ids), "absolute path leaked")

out_path.parent.mkdir(parents=True, exist_ok=True)
with out_path.open("x", encoding="utf-8") as handle:
    json.dump(first, handle, ensure_ascii=False, indent=1)
    handle.write("\n")
print(json.dumps({
    "manifest_sha256": first["manifest_sha256"],
    "chunks_sha256": chunks_sha,
    "chunk_count": first["chunk_count"],
    "unique_ids": len(set(ids)),
    "native_id_duplicates": len(rows) - len(native_ids),
}, indent=2))
