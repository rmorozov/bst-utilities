"""Regular-file CAS traversal and complete atomic path-index storage."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from . import adapter


def directory_reader(cas_dir: str):
    """A function that reads the Directory record of a hash."""
    objects = os.path.join(cas_dir, "objects")
    Directory = adapter.directory_message()

    def read(h):
        message = Directory()
        with open(f"{objects}/{h[:2]}/{h[2:]}", "rb") as f:
            message.ParseFromString(f.read())
        return message

    return read


def iter_cas_file_digests(cas_dir: str, digest):
    """
    Yield (path, blob hash, size) for every regular file of a CAS tree.

    Reads Directory records directly, in the order of BuildStream's own
    listing (sorted files, then sorted subdirectories, depth first); symlinks
    are not files. Memory is bounded by tree depth times directory width.
    """
    read = directory_reader(cas_dir)

    def listing(prefix, message):
        files = sorted((n.name, n.digest.hash, n.digest.size_bytes) for n in message.files)
        dirs = sorted((n.name, n.digest.hash) for n in message.directories)
        return [(f"{prefix}{name}", h, size) for name, h, size in files], [
            (f"{prefix}{name}/", h) for name, h in reversed(dirs)
        ]

    # Explicit stack instead of nested generators: one frame per directory.
    files, stack = listing("", read(digest.hash))
    yield from files
    while stack:
        prefix, h = stack.pop()
        files, dirs = listing(prefix, read(h))
        yield from files
        stack.extend(dirs)


def iter_cas_files(cas_dir: str, digest):
    """Yield the regular-file paths of a CAS tree, in the same order."""
    return (path for path, _, _ in iter_cas_file_digests(cas_dir, digest))


class CasTreeReader:
    """Read single files and directory states of a tree from CAS Directory records."""

    def __init__(self, cas_dir, digest):
        self.cas_dir = cas_dir
        self.read_directory = directory_reader(cas_dir)
        self.digest = digest
        self.dirs = {}

    def _directory(self, rel):
        if rel in self.dirs:
            return self.dirs[rel]
        if not rel:
            message = self.read_directory(self.digest.hash)
        else:
            parent_rel, _, name = rel.rpartition("/")
            parent = self._directory(parent_rel)
            message = None
            if parent is not None:
                for node in parent.directories:
                    if node.name == name:
                        message = self.read_directory(node.digest.hash)
                        break
        self.dirs[rel] = message
        return message

    def read_file(self, rel):
        parent_rel, _, name = rel.rpartition("/")
        parent = self._directory(parent_rel)
        if parent is None:
            return None
        for node in parent.files:
            if node.name == name:
                h = node.digest.hash
                path = f"{self.cas_dir}/objects/{h[:2]}/{h[2:]}"
                try:
                    with open(path, "rb") as f:
                        return f.read()
                except FileNotFoundError:
                    # casd does not store the empty blob.
                    if node.digest.size_bytes == 0:
                        return b""
                    raise
        return None

    def dir_state(self, rel):
        message = self._directory(rel)
        if message is None:
            return "missing"
        if not (message.files or message.directories or message.symlinks):
            return "empty"
        return "present"


def iter_path_cache_file(cache_file: Path):
    with open(cache_file, "r", encoding="utf-8") as f:
        for line in f:
            path = json.loads(line)
            if not isinstance(path, str):
                raise ValueError("invalid path-index record")
            yield path


def iter_directory_and_cache(paths, cache_file: Path):
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    # Each writer owns its temporary file; readers see only completed indexes.
    tmp_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=cache_file.parent,
            prefix=cache_file.name + ".",
            suffix=".tmp",
            delete=False,
        ) as out:
            tmp_file = Path(out.name)
            for path in paths:
                out.write(json.dumps(path) + "\n")
                yield path
        os.replace(tmp_file, cache_file)
    finally:
        if tmp_file is not None:
            tmp_file.unlink(missing_ok=True)


def iter_checked_paths(iterator, tree, ledger):
    """Count only iterator failures as traversal errors; emission happens outside."""
    try:
        while True:
            try:
                path = next(iterator)
            except StopIteration:
                return
            except Exception as exc:
                ledger.fail(
                    "traversal_errors",
                    f"ERROR: CAS traversal failed for tree {tree.digest}: {exc}",
                    exc,
                    entries=tree.elements,
                )
                return
            yield path
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
