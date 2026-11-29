"""Local CLI path contract; explicit operator-selected roots are trusted.

Not an authorization sandbox: the operator must approve CLI selectors and control
the filesystem. Reject unsafe derived paths and special files; never overwrite a
prior output. Concurrent hostile filesystem mutation is outside this contract.
"""
import os
from pathlib import Path, PurePosixPath
import stat


def existing_file(value):
    path = Path(value).resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("regular input file required")
    return path


def existing_directory(value):
    path = Path(value).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("input directory required")
    return path


def new_output(value):
    # Resolve the selected parent, not the final component: a dangling symlink
    # at the destination is an existing entry and must not be followed.
    raw = Path(value)
    if raw.name in {"", ".", ".."}:
        raise ValueError("named output required")
    path = raw.parent.resolve() / raw.name
    if os.path.lexists(path):
        raise FileExistsError(path)
    return path


def relative_source_path(value):
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or ".." in path.parts
            or str(path) != value or "\x00" in value):
        raise ValueError("invalid repository-relative path")
    return value


def model_directory(value):
    root = existing_directory(value)
    # A model can be selected through an explicit root alias. Inside the selected
    # model, reject symlinks/special files rather than following artifact paths
    # outside it. Use materialized snapshot_download(local_dir=...) artifacts.
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            entry = Path(directory) / name
            mode = entry.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"non-regular model entry: {entry.relative_to(root)}")
    return root


def write_new_text(path, content):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(content)
