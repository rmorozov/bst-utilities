"""Temporary: list -l results per backend on one cache and explain every difference."""

import os
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, "src")
from bst_utilities._source_grep import adapter, cas

def main():
    project, config, target, old_src = sys.argv[1:]
    work = os.path.dirname(config)


    def listing(name, src, *extra):
        start = time.monotonic()
        env = dict(os.environ, PYTHONPATH=src)
        cmd = [sys.executable, "-m", "bst_utilities.source_grep", "--config", config]
        cmd += ["--mount-dir", f"{work}/mounts", target, "-l", "-F", "Copyright", *extra]
        r = subprocess.run(cmd, cwd=project, env=env, capture_output=True)
        lines = r.stdout.decode("utf-8", "surrogateescape").splitlines()
        print(f"{name}: exit {r.returncode}, {len(lines)} lines, {time.monotonic() - start:.0f}s")
        print(r.stderr.decode()[-1500:], flush=True)
        return lines


    here = os.path.abspath("src")
    runs = {
        "cas": listing("cas", here),
        "fuse": listing("fuse", here, "--backend", "fuse"),
        "fuse-old": listing("fuse-old", old_src),
    }
    sets = {name: set(lines) for name, lines in runs.items()}
    for name in ("fuse", "fuse-old"):
        print(f"only cas vs {name}:", sorted(sets["cas"] - sets[name])[:60])
        print(f"only {name}:", sorted(sets[name] - sets["cas"])[:60])

    wanted = {}
    for name in ("fuse", "fuse-old"):
        for line in sets["cas"] ^ sets[name]:
            label, _, path = line.partition(".bst:")
            while ".bst:" in path:
                more, _, path = path.partition(".bst:")
                label += ".bst:" + more
            wanted.setdefault(label + ".bst", set()).add(path)

    Context, Project, Stream = adapter.load_api()
    ctx = Context()
    adapter.silence_messages(ctx)
    with ctx:
        ctx.load(config)
        stream = Stream(ctx, datetime.now(), interrupt_callback=None, ticker_callback=lambda: None)
        stream.init()
        proj = Project(project, ctx, cli_options=[], fetch_subprojects=lambda j: None)
        stream.set_project(proj)
        for element in adapter.call_load_selection(stream, [target], adapter.make_selection("all")):
            paths = wanted.get(adapter.element_label(element))
            if not paths:
                continue
            digest = adapter.source_tree(element)[0]
            root = adapter.cas_directory(ctx)
            for path, h, size in cas.iter_cas_file_digests(root, digest):
                if path in paths:
                    file = f"{root}/objects/{h[:2]}/{h[2:]}"
                    data = open(file, "rb").read()
                    print(
                        adapter.element_label(element), repr(path), h[:12], size, len(data),
                        "nul", data.find(b"\0"), "match", data.find(b"Copyright"),
                        "head", data[:8], "disk", oct(os.stat(file).st_mode), flush=True,
                    )
        adapter.cleanup_stream(stream)


if __name__ == "__main__":
    main()
