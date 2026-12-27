import os
import subprocess
import sys
import time

import pytest

from bst_utilities._source_grep import application, mounts, processes, source_cache


class Process:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        self.stopped = True
        return 0


def test_mount_readiness_polls_with_backoff(tmp_path, monkeypatch):
    checks = iter([False] * 8 + [True])
    sleeps = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(os.path, "ismount", lambda path: next(checks))
    monkeypatch.setattr(time, "sleep", sleeps.append)
    manager = mounts.FuseMountManager("fuse", "cas", str(tmp_path), "SHA256", False, False)
    manager.ensure_mount("abcdef/42")
    assert sleeps[0] == mounts.MOUNT_POLL_INITIAL
    assert sleeps == sorted(sleeps)
    assert max(sleeps) == mounts.MOUNT_POLL_MAX
    # Readiness costs ~1 ms when buildbox-fuse mounts quickly, not a full 50 ms poll.
    assert sum(sleeps[:2]) < 0.005


@pytest.mark.parametrize(
    "keep,force,released", [(False, False, True), (True, False, False), (True, True, True)]
)
def test_release_tears_down_one_mount(tmp_path, monkeypatch, keep, force, released):
    unmounted = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(os.path, "ismount", lambda path: path not in unmounted)
    monkeypatch.setattr(mounts, "unmount_mountpoint", lambda path: unmounted.append(path) or True)
    manager = mounts.FuseMountManager("fuse", "cas", str(tmp_path), "SHA256", keep, force)
    paths = []
    for digest in ("a/1", "b/2"):
        paths.append(manager.ensure_mount(digest))
        manager.release(digest)
    assert manager.started == 2
    assert manager.peak == (1 if released else 2)
    assert unmounted == (paths if released else [])
    assert all(not os.path.exists(p) for p in paths) == released
    manager.cleanup()
    assert unmounted == (paths if released else [])


def test_options_may_follow_target_and_pattern(monkeypatch, capsys):
    # Intermixed parsing reaches semantic validation instead of rejecting PATTERN.
    monkeypatch.setattr(
        sys,
        "argv",
        ["bst-source-grep", "x.bst", "-n", "pat", "--backend", "cas", "--glob", "a\\*"],
    )
    with pytest.raises(SystemExit) as exc:
        application.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "cannot evaluate one of the content globs" in err
    assert "unrecognized arguments" not in err


def test_release_relies_on_sigterm_unmount(tmp_path, monkeypatch):
    stopped = []

    class Fuse(Process):
        def terminate(self):
            stopped.append(self)  # buildbox-fuse unmounts itself on SIGTERM
            super().terminate()

    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Fuse())
    monkeypatch.setattr(os.path, "ismount", lambda path: not stopped)
    monkeypatch.setattr(mounts, "unmount_mountpoint", calls.append)
    manager = mounts.FuseMountManager("fuse", "cas", str(tmp_path), "SHA256", False, False)
    path = manager.ensure_mount("a/1")
    manager.release("a/1")
    assert len(stopped) == 1
    assert calls == []
    assert not os.path.exists(path)


def test_ordered_pool_bounds_work_and_preserves_order():
    import threading
    import time

    lock = threading.Lock()
    running = [0, 0]  # current, peak

    def work(item):
        with lock:
            running[0] += 1
            running[1] = max(running[1], running[0])
        time.sleep(0.01 * (5 - item % 5))  # later items often finish first
        with lock:
            running[0] -= 1
        return item * 10

    assert list(processes.iter_ordered(range(12), 3, work)) == [(i, i * 10) for i in range(12)]
    assert 1 < running[1] <= 3


def test_ordered_pool_aborts_and_cancels_on_early_close():
    started, aborted = [], []

    def work(item):
        started.append(item)
        return item

    gen = processes.iter_ordered(range(100), 2, work, on_abort=lambda: aborted.append(True))
    assert next(gen) == (0, 0)
    gen.close()
    assert aborted == [True]
    assert len(started) <= 4


def test_ordered_pool_does_not_abort_after_completion():
    aborted = []
    assert list(processes.iter_ordered([], 2, str, on_abort=lambda: aborted.append(1))) == []
    assert list(processes.iter_ordered([1], 2, str, on_abort=lambda: aborted.append(1))) == [
        (1, "1")
    ]
    assert aborted == []


def test_rg_runner_refuses_new_processes_after_abort(tmp_path):
    runner = processes.RgRunner()
    runner.abort()
    with pytest.raises(processes.SearchError, match="aborted"):
        with open(tmp_path / "out", "wb") as out:
            runner.run([sys.executable, "-c", "pass"], str(tmp_path), out)


class FakeRpc:
    """A FetchTree future that blocks until it is resolved or cancelled."""

    def __init__(self, outcome):
        import threading

        self.outcome = outcome
        self.cancelled = False
        self.done = threading.Event()
        if outcome != "block":
            self.done.set()

    def result(self):
        # grpc futures wait in short slices, so a signal can interrupt them.
        while not self.done.wait(0.05):
            pass
        if self.cancelled:
            raise RuntimeError("cancelled")
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def cancel(self):
        self.cancelled = True
        self.done.set()


def cache_check_fixture(outcomes):
    from types import SimpleNamespace

    pytest.importorskip("buildstream")
    import grpc

    class NotFound(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.NOT_FOUND

    class Unavailable(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.UNAVAILABLE

    errors = {"missing": NotFound(), "boom": Unavailable()}
    rpcs, calls = {}, []

    def future(request):
        h = request.root_digest.hash
        rpcs[h] = FakeRpc(errors.get(outcomes[h], outcomes[h]))
        rpcs[h].request = request
        return rpcs[h]

    class Cas:
        _remote_cache = False
        _casd = SimpleNamespace(
            get_local_cas=lambda: SimpleNamespace(FetchTree=SimpleNamespace(future=future))
        )

        def contains_directory(self, digest):
            calls.append(digest.hash)
            return "original"

    from buildstream._protos.build.bazel.remote.execution.v2 import remote_execution_pb2

    def element(h):
        files = remote_execution_pb2.Digest(hash=h, size_bytes=1)
        cache = SimpleNamespace(load_proto=lambda accessor: SimpleNamespace(files=files))
        accessor = SimpleNamespace(
            get_files=lambda: None,
            update_resolved_state=lambda: None,
            is_resolved=lambda: True,
            _elementsourcescache=cache,
            sources=[object()],
        )
        return SimpleNamespace(_sources=accessor), files

    cas = Cas()
    return cas, SimpleNamespace(get_cascache=lambda: cas), element, rpcs, calls


def test_cache_state_checked_once_per_tree():
    outcomes = {"a": None, "missing": "missing", "boom": "boom", "b": None}
    cas, ctx, element, rpcs, calls = cache_check_fixture(outcomes)
    elements, digests = zip(*(element(h) for h in ["a", "a", "missing", "boom", "b"]))
    assert source_cache.prefetch_source_cache_state(elements, ctx, 2) == 4
    assert sorted(rpcs) == ["a", "b", "boom", "missing"]
    assert cas.contains_directory(digests[0]) is True
    assert cas.contains_directory(digests[2]) is False
    assert calls == []
    # Indefinite answers fall back to BuildStream's own call and error handling.
    assert cas.contains_directory(digests[3]) == "original"
    assert calls == ["boom"]


def test_cache_checks_cancel_in_flight_rpcs_on_interrupt():
    import os
    import signal
    import threading

    outcomes = {h: "block" for h in "abcd"}
    cas, ctx, element, rpcs, _ = cache_check_fixture(outcomes)
    elements = [element(h)[0] for h in "abcd"]
    timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            source_cache.prefetch_source_cache_state(elements, ctx, 3)
    finally:
        timer.cancel()
    # Only `workers` RPCs were started and every one was cancelled.
    assert len(rpcs) == 3
    assert all(rpc.cancelled for rpc in rpcs.values())


def test_rg_abort_kills_children_that_ignore_sigterm(tmp_path):
    import threading
    import time

    child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    runner = processes.RgRunner()
    out = open(tmp_path / "out", "w+b")
    errors = []

    def work():
        try:
            runner.run([sys.executable, "-c", child], str(tmp_path), out)
        except processes.SearchError as exc:
            errors.append(exc)

    worker = threading.Thread(target=work)
    worker.start()
    deadline = time.monotonic() + 10
    while (not runner.active or b"ready" not in (tmp_path / "out").read_bytes()) and (
        time.monotonic() < deadline
    ):
        time.sleep(0.01)
    (proc,) = list(runner.active)
    start = time.monotonic()
    runner.abort(grace=0.2)
    worker.join(timeout=5)
    out.close()
    assert not worker.is_alive()
    assert time.monotonic() - start < 5
    assert proc.returncode is not None and errors


def test_shared_cache_checks_record_single_new_trees():
    outcomes = {"a": None, "b": None, "c": None}
    cas, ctx, element, rpcs, calls = cache_check_fixture(outcomes)
    elements = {h: element(h) for h in outcomes}

    def load(*hashes):
        selected = [elements[h][0] for h in hashes]
        return source_cache.prefetch_source_cache_state(selected, ctx, 2, shared=True)

    # Option sets reaching [a, b], [a, c] and [b, c]: c is new once, then known.
    assert load("a", "b") == 2
    assert load("a", "c") == 1
    assert load("b", "c") == 0
    assert sorted(rpcs) == ["a", "b", "c"]
    for h in outcomes:
        assert cas.contains_directory(elements[h][1]) is True
    assert calls == []


def test_shared_cache_checks_single_tree_selection_once():
    cas, ctx, element, rpcs, calls = cache_check_fixture({"a": None})
    only, digest = element("a")
    assert [
        source_cache.prefetch_source_cache_state([only], ctx, 2, shared=True) for _ in range(3)
    ] == [1, 0, 0]
    assert cas.contains_directory(digest) is True
    assert calls == []


def test_unshared_single_tree_keeps_buildstream_check():
    cas, ctx, element, rpcs, calls = cache_check_fixture({"a": None})
    only, digest = element("a")
    assert source_cache.prefetch_source_cache_state([only], ctx, 2) == 0
    assert rpcs == {}
    assert cas.contains_directory(digest) == "original"


def test_directory_only_checks_cover_a_single_tree():
    cas, ctx, element, rpcs, calls = cache_check_fixture({"a": None})
    only, digest = element("a")
    checked = source_cache.prefetch_source_cache_state([only], ctx, 2, verify_files=False)
    assert checked == 1
    assert rpcs["a"].request.fetch_file_blobs is False
    # BuildStream's own call, which verifies every file blob, is not needed.
    assert cas.contains_directory(digest) is True
    assert calls == []
