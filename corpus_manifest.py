"""Corpus manifest v2 for the Nexus embedding comparison (Issue #31).

Native Nexus chunks are not guaranteed to have unique ids, unique spans, or
content that can be rebuilt from line ranges. The v2 manifest therefore keeps
the native id (with the checkout root normalised to ``<nexus>``) and derives a
deterministic unique id for every chunk from its order, path, span, kind and
body hash. Chunk bodies stay in the capture file outside Git; the manifest
pins that file by SHA-256 and is verified by regenerating it from the capture.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = 2
NATIVE_ROOT_TOKEN = "<nexus>"
_MANIFEST_KEYS = {
    "schema_version", "source_revision", "owner_approved_complete", "chunker",
    "chunk_source", "chunk_count", "chunks", "manifest_sha256",
}
_CHUNK_KEYS = {
    "id", "native_id", "kind", "path", "index", "order", "start_line", "end_line", "content_sha256",
}


def _canonical_hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def normalize_native_id(native_id: str, nexus_root: str) -> str:
    root = nexus_root.rstrip("/") + "/"
    if native_id.startswith(root):
        return NATIVE_ROOT_TOKEN + "/" + native_id[len(root):]
    return native_id


def derive_chunk_id(
    *,
    native_id: str,
    kind: str,
    path: str,
    index: int,
    order: int,
    start_line: int,
    end_line: int,
    content_hash: str,
) -> str:
    """Deterministic unique id; the native id is kept as a field, not as the key."""
    return _canonical_hash([
        native_id, kind, path, index, order, start_line, end_line, content_hash,
    ])[:32]


def load_chunk_rows(path: Path, *, nexus_root: str) -> tuple[list[dict[str, Any]], str]:
    """Read the capture JSONL. Returns (rows with bodies, SHA-256 of the file bytes)."""
    raw = path.read_bytes()
    rows: list[dict[str, Any]] = []
    # Split on LF bytes only: str.splitlines() also breaks on U+2028, U+2029 and U+0085,
    # which JSON permits unescaped inside string values.
    for index, raw_line in enumerate(raw.split(b"\n")):
        line = raw_line.decode("utf-8")
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("capture row is not an object")
        for key in ("kind", "path", "order", "startLine", "endLine", "id", "content"):
            if key not in row:
                raise ValueError(f"capture row is missing {key}")
        if type(row["order"]) is not int or row["order"] < 0:
            raise ValueError("capture file order must be a non-negative integer")
        rows.append({
            "native_id": normalize_native_id(row["id"], nexus_root),
            "kind": row["kind"],
            "path": row["path"],
            "index": len(rows),
            "order": row["order"],
            "start_line": row["startLine"],
            "end_line": row["endLine"],
            "content": row["content"],
        })
    return rows, hashlib.sha256(raw).hexdigest()


def build_corpus_manifest_v2(
    rows: list[dict[str, Any]],
    *,
    source_revision: str,
    chunk_source_sha256: str,
    chunker: dict[str, Any],
    owner_approved_complete: bool,
) -> dict[str, Any]:
    chunks = []
    for row in rows:
        path = row["path"]
        if not isinstance(path, str) or not path or Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError("capture path must be relative and traversal-free")
        body_hash = content_sha256(row["content"])
        chunks.append({
            "id": derive_chunk_id(
                native_id=row["native_id"],
                kind=row["kind"],
                path=path,
                index=row["index"],
                order=row["order"],
                start_line=row["start_line"],
                end_line=row["end_line"],
                content_hash=body_hash,
            ),
            "native_id": row["native_id"],
            "kind": row["kind"],
            "path": path,
            "index": row["index"],
            "order": row["order"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "content_sha256": body_hash,
        })
    body = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_revision": source_revision,
        "owner_approved_complete": owner_approved_complete,
        "chunker": chunker,
        "chunk_source": {"chunks_sha256": chunk_source_sha256},
        "chunk_count": len(chunks),
        "chunks": chunks,
    }
    return {**body, "manifest_sha256": _canonical_hash(body)}


def validate_corpus_manifest_v2(
    manifest: Any,
    *,
    source_revision: str,
    rows: list[dict[str, Any]],
    chunk_source_sha256: str,
    expected_manifest_sha256: str,
) -> dict[str, Any]:
    """Accept the manifest only if regenerating it from the capture yields the same bytes."""
    if not isinstance(manifest, dict) or manifest.keys() != _MANIFEST_KEYS:
        raise ValueError("corpus manifest v2 fields are invalid")
    if manifest["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise ValueError("corpus manifest schema version is not 2")
    if manifest["source_revision"] != source_revision:
        raise ValueError("corpus manifest source revision differs from the fixed checkout")
    if manifest["owner_approved_complete"] is not True:
        raise ValueError("corpus manifest is not owner-approved")
    chunker = manifest["chunker"]
    if (
        not isinstance(chunker, dict) or set(chunker) != {"id", "config"}
        or not isinstance(chunker["id"], str) or not chunker["id"].strip()
        or not isinstance(chunker["config"], dict) or not chunker["config"]
    ):
        raise ValueError("corpus manifest chunker identity is invalid")
    if manifest["chunk_source"] != {"chunks_sha256": chunk_source_sha256}:
        raise ValueError("corpus chunk source hash mismatch")
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    if _canonical_hash(body) != manifest["manifest_sha256"]:
        raise ValueError("corpus manifest hash mismatch")
    if manifest["manifest_sha256"] != expected_manifest_sha256:
        raise ValueError("registered corpus manifest identity mismatch")
    rebuilt = build_corpus_manifest_v2(
        rows,
        source_revision=source_revision,
        chunk_source_sha256=chunk_source_sha256,
        chunker=chunker,
        owner_approved_complete=True,
    )
    if rebuilt != manifest:
        raise ValueError("corpus manifest does not match regeneration from the capture")
    seen: set[str] = set()
    verified = []
    for entry in manifest["chunks"]:
        if not isinstance(entry, dict) or entry.keys() != _CHUNK_KEYS:
            raise ValueError("corpus chunk fields are invalid")
        if entry["id"] in seen:
            raise ValueError("corpus chunk ids must be unique")
        seen.add(entry["id"])
        if not re.fullmatch(r"[0-9a-f]{64}", entry["content_sha256"]):
            raise ValueError("corpus chunk content hash is invalid")
    for entry, row in zip(manifest["chunks"], rows, strict=True):
        verified.append({
            "id": entry["id"],
            "native_id": entry["native_id"],
            "kind": entry["kind"],
            "file": entry["path"],
            "path": entry["path"],
            "index": entry["index"],
            "order": entry["order"],
            "start_line": entry["start_line"],
            "end_line": entry["end_line"],
            "content": row["content"],
        })
    return {
        **manifest,
        "chunks": verified,
        "manifest_sha256": manifest["manifest_sha256"],
    }
