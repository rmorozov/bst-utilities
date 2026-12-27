"""Search cached filenames with direct traversal or complete path indexes."""

from __future__ import annotations

import os
import time
from contextlib import closing
from pathlib import Path

from . import cas, matching, origins


def search_cas(trees, args, ledger, cas_dir, emitter):
    stats = ledger.stats
    emit_file = emitter.emit_file
    out = emitter.out
    search_start = time.monotonic()

    matcher = matching.make_path_filter(args)

    path_cache_dir = None
    if args.path_cache_enabled and args.path_cache_dir:
        path_cache_dir = Path(os.path.abspath(os.path.expanduser(args.path_cache_dir)))
        path_cache_dir.mkdir(parents=True, exist_ok=True)

    for tree in trees.values():
        path_iterator = cas.iter_cas_files(cas_dir, tree.digest)

        if path_cache_dir is not None:
            cache_file = (
                path_cache_dir / f"{tree.digest.hash}_{tree.digest.size_bytes}.v2.paths.jsonl"
            )

            if cache_file.is_file() and not args.rebuild_path_cache:
                stats["path_cache_hits"] += 1
                path_iterator = cas.iter_path_cache_file(cache_file)
            else:
                stats["path_cache_misses"] += 1
                path_iterator = cas.iter_directory_and_cache(path_iterator, cache_file)

        if args.origin:
            tree.gitreview = origins.CasGitreviewCache(
                cas.CasTreeReader(cas_dir, tree.digest), args.gitreview_mode, args.gitreview_nearest
            )
        with closing(cas.iter_checked_paths(path_iterator, tree, ledger)) as paths:
            for path in paths:
                if not matcher(path):
                    continue
                for entry in tree.elements:
                    origin = origins.get_origin_for_element_path(entry, path, tree, args)
                    emit_file(entry, path, origin)
        tree.gitreview = None

    stats["search_seconds"] = time.monotonic() - search_start

    out.flush()

    return ledger.exit_status()
