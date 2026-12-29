"""Run cancellable concurrent completeness checks of cached source trees."""

from __future__ import annotations

from collections import deque

from . import adapter


def prefetch_source_cache_state(elements, ctx, workers, shared=False, verify_files=True):
    """
    Answer BuildStream's per-element source cache checks from concurrent ones.

    With `verify_files` off, casd checks each tree's Directory records only, for
    searches that notice a missing file blob when they read it.

    ElementSources.query_cache() verifies each tree with a casd FetchTree call
    that stats every file blob; done serially per element it dominates load on
    large projects. Issue the same local-only FetchTree once per unique tree,
    with up to `workers` RPCs in flight, and serve CASCache.contains_directory()
    from the results. RPC futures are awaited on this thread and all of them are
    cancelled if the wait is interrupted, so Ctrl-C never waits on casd. Only
    the definite answers (OK, NOT_FOUND) are recorded; anything else, or a
    remote cache, leaves BuildStream's own call in place. With `shared`, calls
    (one per --all-options set) share the answers, only check new trees and
    record even a single new tree, so no tree is checked once per set.
    Returns the number of trees checked.
    """
    import grpc

    cas = ctx.get_cascache()
    original = cas.contains_directory
    local_cas = adapter.local_cas_stub(cas)
    if local_cas is None:
        return 0

    results = getattr(original, "known_directories", None)

    digests = {}
    for element in elements:
        try:
            digest = adapter.recorded_tree(element)
        except adapter.UnsupportedBuildStream:
            raise
        except Exception:
            continue  # Cataloguing meets the same error and reports it.
        if digest is not None:
            key = (digest.hash, digest.size_bytes)
            if results is None or key not in results:
                digests[key] = digest

    # A single full check gains no concurrency from one tree; shared loads still
    # record it so later option sets do not check it again.
    if len(digests) < (1 if shared or not verify_files else 2):
        return 0

    installed = results is not None
    if not installed:
        results = {}
    queue = deque(digests.items())
    in_flight = deque()
    try:
        while queue or in_flight:
            while queue and len(in_flight) < workers:
                key, digest = queue.popleft()
                in_flight.append((key, adapter.start_tree_check(local_cas, digest, verify_files)))
            # Leave the awaited RPC in in_flight so an interrupt cancels it too.
            key, future = in_flight[0]
            try:
                future.result()
                results[key] = True
            except grpc.RpcError as exc:
                if exc.code() == grpc.StatusCode.NOT_FOUND:
                    results[key] = False
            in_flight.popleft()
    finally:
        for _, future in in_flight:
            future.cancel()

    if installed:
        return len(digests)

    def contains_directory(digest, *args, **kwargs):
        known = results.get((digest.hash, digest.size_bytes))
        if known is None or args or kwargs:
            return original(digest, *args, **kwargs)
        return known

    contains_directory.known_directories = results
    cas.contains_directory = contains_directory
    return len(digests)


CACHE_CHECK_WORKERS = 8
