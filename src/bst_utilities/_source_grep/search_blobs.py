"""Search file contents straight from CAS blobs, each distinct blob once.

A source tree in CAS is a catalogue: Directory records name every file and
point at a content-addressed blob. Instead of mounting each tree with
buildbox-fuse and letting rg walk it, read the catalogue directly, apply the
--glob/--exclude rules to the logical paths here, and run rg over the blobs
those paths name. A blob shared by several files or trees (another version,
another --all-options set, another junction instance) is searched once.

rg treats files named on its command line differently from files it finds
while walking a directory (it searches binary files it was given instead of
skipping them), so blobs are exposed to it as a directory of symlinks that it
walks with --follow, keeping the FUSE backend's binary-file behavior.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time

from . import cas, matching, origins, processes, ripgrep
from .ledger import Failure

GROUP_BLOBS = 20000
"""New blobs gathered from consecutive trees before one rg run searches them."""

GROUP_FILES = 200000
"""Bound on the logical paths held for a group of trees awaiting emission."""


def farm_base():
    """Prefer a memory-backed directory: creating many symlinks on disk is slow."""
    shm = "/dev/shm"
    if os.path.isdir(shm) and os.access(shm, os.W_OK | os.X_OK):
        return shm
    return None


def rg_blob_command(args, mmap=False):
    cmd = ["rg", "--follow", "--hidden", "--no-ignore", "--threads", str(args.jobs)]
    if args.files_with_matches:
        cmd.extend(["--files-with-matches", "--null"])
    else:
        cmd.append("--json")
    if args.ignore_case:
        cmd.append("--ignore-case")
    if args.fixed_string:
        cmd.append("--fixed-strings")
    if args.binary_files == "text":
        cmd.append("--text")
    if mmap:
        cmd.append("--mmap")
    cmd.extend(["--", args.pattern, "."])
    return cmd


def make_farm(root, objects_dir, hashes):
    farm = tempfile.mkdtemp(prefix="group-", dir=root)
    shards = set()
    for h in hashes:
        shard = h[:2]
        if shard not in shards:
            os.mkdir(os.path.join(farm, shard))
            shards.add(shard)
        os.symlink(os.path.join(objects_dir, shard, h[2:]), os.path.join(farm, shard, h))
    return farm


def blob_hash(rg_path):
    return rg_path.rsplit("/", 1)[-1]


class BlobHits:
    """
    Which searched blobs matched. Match records are streamed into a spool
    file one line each, and replayed from it line by line, so neither a blob
    with many matches nor a blob reused at many paths is held in memory.
    """

    def __init__(self, files_mode):
        self.files_mode = files_mode
        self.searched = set()
        self.hits = {}
        self.spool = None if files_mode else tempfile.TemporaryFile(mode="w+b")

    def close(self):
        if self.spool is not None:
            self.spool.close()

    def record_files(self, lines):
        for path in lines:
            self.hits[blob_hash(path.removeprefix("./"))] = True

    def record_matches(self, lines):
        spool = self.spool
        spool.seek(0, os.SEEK_END)
        position = spool.tell()
        current = None
        start = position

        def finish():
            if current is not None and position > start:
                self.hits[current] = (start, position)

        # rg --json writes each file's records contiguously: begin, matches, end.
        for line in lines:
            try:
                event = json.loads(line)
                kind = event.get("type")
                if kind == "begin":
                    finish()
                    current = blob_hash(ripgrep.rg_json_text(event["data"]["path"]))
                    start = position
                elif kind == "match":
                    data = event["data"]
                    text = ripgrep.rg_json_text(data["lines"]).removesuffix("\n")
                    record = [data.get("line_number"), text.removesuffix("\r")]
                    encoded = (json.dumps(record) + "\n").encode("utf-8")
                    spool.write(encoded)
                    position += len(encoded)
            except (ValueError, KeyError, TypeError) as exc:
                raise processes.SearchError(f"invalid rg JSON: {exc}") from exc
        finish()

    def matched(self, h):
        return h in self.hits

    def iter_matches(self, h):
        """(line number, text) records of blob h, read back one at a time."""
        start, end = self.hits[h]
        spool = self.spool
        position = start
        while position < end:
            # Other readers may move the file position between records.
            spool.seek(position)
            line = spool.readline()
            position += len(line)
            line_number, text = json.loads(line.decode("utf-8"))
            yield line_number, text


def tree_entries(tree, cas_dir, matcher, ledger, large):
    """
    The (path, blob) pairs of a tree that pass the filters; None if unreadable.

    Adds the blobs that rg cannot read in one chunk to the set `large`.
    """
    entries = []
    try:
        for path, h, size in cas.iter_cas_file_digests(cas_dir, tree.digest):
            # An empty file has no line to match, and casd may not store its blob.
            if size and matcher(path):
                entries.append((path, h))
                if size > ripgrep.RG_CHUNK:
                    large.add(h)
        return entries
    except Exception as exc:
        ledger.fail(
            "traversal_errors",
            f"ERROR: CAS traversal failed for tree {tree.digest}: {exc}",
            exc,
            entries=tree.elements,
        )
        return None


class GroupSearch:
    """One rg run over new blobs of a group, writing to a spool while Python
    gathers the next group; finish() waits and records its hits."""

    def __init__(self, cmd, farm, files_mode):
        self.farm = farm
        self.files_mode = files_mode
        self.closed = False
        self.out = tempfile.TemporaryFile(mode="w+b")
        self.errors = tempfile.TemporaryFile(mode="w+b")
        self.proc = None
        try:
            self.proc = subprocess.Popen(cmd, cwd=farm, stdout=self.out, stderr=self.errors)
        except BaseException:
            self.close()
            raise

    def finish(self, hits):
        try:
            self.proc.wait()
            # Record what rg produced, then report its failure.
            self.out.seek(0)
            lines = processes.iter_records(self.out, self.files_mode)
            if self.files_mode:
                hits.record_files(lines)
            else:
                hits.record_matches(lines)
            if self.proc.returncode not in (0, 1):
                self.errors.seek(0)
                message = self.errors.read(65536).decode("utf-8", "replace")
                raise processes.SearchError("rg failed: " + message)
        finally:
            self.close()

    def close(self):
        """Terminate and reap rg, then remove its spools and farm; idempotent."""
        if self.closed:
            return
        self.closed = True
        try:
            if self.proc is not None and self.proc.poll() is None:
                processes.stop_process(self.proc)
        finally:
            self.out.close()
            self.errors.close()
            shutil.rmtree(self.farm, ignore_errors=True)


def search_blobs(trees, args, ledger, cas_dir, emitter):
    stats = ledger.stats
    matcher = matching.make_content_filter(args)
    objects_dir = os.path.join(cas_dir, "objects")
    files_mode = args.files_with_matches
    rg_cmd = rg_blob_command(args)
    # Mapping costs more than reading for the many small files, so only the
    # files that rg would judge differently from run to run are mapped.
    rg_large_cmd = rg_cmd if args.binary_files == "text" else rg_blob_command(args, mmap=True)
    large = set()
    stats["search_jobs"] = args.jobs
    search_start = time.monotonic()

    def emit_tree(tree, entries, hits):
        if args.origin:
            tree.gitreview = origins.CasGitreviewCache(
                cas.CasTreeReader(cas_dir, tree.digest), args.gitreview_mode, args.gitreview_nearest
            )
        for path, h in entries:
            if not hits.matched(h):
                continue
            # Same order as the FUSE backend: each match, then each element.
            targets = [
                (element_info, origins.get_origin_for_element_path(element_info, path, tree, args))
                for element_info in tree.elements
            ]
            if files_mode:
                for element_info, origin in targets:
                    emitter.emit_file(element_info, path, origin)
                continue
            for line_number, text in hits.iter_matches(h):
                for element_info, origin in targets:
                    emitter.emit_match(element_info, path, line_number, text, origin)
        tree.gitreview = None

    tree_list = list(trees.values())
    position = 0

    def gather(hits):
        """Consecutive trees until enough new blobs justify one rg run."""
        nonlocal position
        group = []
        new = {}
        files = 0
        while position < len(tree_list) and len(new) < GROUP_BLOBS and files < GROUP_FILES:
            tree = tree_list[position]
            position += 1
            entries = tree_entries(tree, cas_dir, matcher, ledger, large)
            if entries is None:
                continue
            group.append((tree, entries))
            files += len(entries)
            for _, h in entries:
                if h not in hits.searched:
                    new[h] = None
        # Claimed now so the next group, gathered while rg runs, skips them.
        hits.searched.update(new)
        return group, list(new)

    # Blobs rg could not open because they are gone from the CAS.
    missing = set()
    counted = set()

    def note_missing(new, error):
        """Record the group's missing blobs; return the rest of rg's error, if any."""
        absent = {
            h for h in new if not os.path.exists(os.path.join(objects_dir, h[:2], h[2:]))
        } - missing
        if not absent:
            return error
        missing.update(absent)
        other = [line for line in error.splitlines() if "No such file or directory" not in line]
        return "\n".join(other)

    def report_missing(tree, entries):
        paths = [path for path, h in entries if h in missing]
        if not paths:
            return
        labels = ", ".join(entry.label for entry in tree.elements)
        shown = paths[0] + (f" and {len(paths) - 1} more" if len(paths) > 1 else "")
        text = "source files are missing from the local cache"
        ledger.fail(
            "missing_blobs",
            f"ERROR: {text}: {labels}: {shown}; run bst source fetch",
            Failure(f"{text}: {shown}", "missing-blobs"),
            entries=tree.elements,
            count=len({h for _, h in entries if h in missing} - counted),
        )
        counted.update(h for _, h in entries if h in missing)

    def complete(group, new, running, hits):
        errors = []
        for group_search in running:
            try:
                group_search.finish(hits)
            except processes.SearchError as exc:
                errors.append(str(exc))
        error = note_missing(new, "\n".join(errors)) if errors else None
        # Like the FUSE backend, emit what rg produced before its failure.
        for tree, entries in group:
            stats["searched_files"] += len(entries)
            emit_tree(tree, entries, hits)
            if missing:
                report_missing(tree, entries)
        if error:
            digests = ", ".join(str(tree.digest) for tree, _ in group)
            ledger.fail("search_errors", f"ERROR: trees {digests}: {error}", error)

    hits = BlobHits(files_mode)
    root = tempfile.mkdtemp(prefix="bst-source-grep-blobs-", dir=farm_base())
    previous = None
    # Every GroupSearch started and not yet closed, so that an interrupt or a
    # closed output while one group is emitted also stops the next group's rg.
    started = []
    try:
        while position < len(tree_list) or previous is not None:
            current = None
            if position < len(tree_list):
                group, new = gather(hits)
                running = []
                stats["searched_blobs"] += len(new)
                for cmd, hashes in (
                    (rg_cmd, [h for h in new if h not in large]),
                    (rg_large_cmd, [h for h in new if h in large]),
                ):
                    if hashes:
                        stats["rg_processes"] += 1
                        farm = make_farm(root, objects_dir, hashes)
                        running.append(GroupSearch(cmd, farm, files_mode))
                        started.append(running[-1])
                current = (group, new, running)
            # The previous group's rg ran while this one was gathered.
            if previous is not None:
                pending, previous = previous, None
                complete(*pending, hits)
            previous = current
    finally:
        try:
            for group_search in started:
                group_search.close()
        finally:
            hits.close()
        shutil.rmtree(root, ignore_errors=True)
        stats["search_seconds"] = time.monotonic() - search_start

    emitter.out.flush()

    return ledger.exit_status()
