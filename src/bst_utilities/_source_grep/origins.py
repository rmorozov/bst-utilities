"""Attribute files to source metadata and enrich origins from cached .gitreview files."""

from __future__ import annotations

import argparse
import os

from . import paths


def bst_get(node, key):
    if node is None:
        return None

    if isinstance(node, dict):
        return node.get(key)

    getter = getattr(node, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:
            return None

    return None


def bst_value(obj, names):
    """
    Fetch a scalar-ish value from an object or mapping.

    IMPORTANT:
    This intentionally does NOT call callables. BuildStream source objects
    can have methods such as track() or fetch(), and calling those may access
    the network.
    """
    for name in names:
        value = None

        if isinstance(obj, dict):
            value = obj.get(name)
        else:
            try:
                value = getattr(obj, name, None)
            except Exception:
                value = None

            if value is None:
                value = bst_get(obj, name)

        if callable(value):
            continue

        if value is not None and str(value) != "":
            return value

    return None


def describe_source_object(src, index):
    kind = bst_value(
        src,
        (
            "kind",
            "source_kind",
            "_kind",
            "plugin_kind",
            "_plugin_kind",
        ),
    )

    url = bst_value(
        src,
        (
            "url",
            "_url",
            "original_url",
            "repository",
            "location",
            "path",
            "filename",
            "tarball",
            "uri",
            "clone_url",
            "fetch_url",
            "repo_url",
            "resolved_url",
        ),
    )

    ref = bst_value(
        src,
        (
            "ref",
            "_ref",
            "commit",
            "tag",
            "branch",
            "revision",
            "sha",
            "digest",
            "track",
            "track_ref",
        ),
    )

    track = bst_value(
        src,
        (
            "track",
            "_track",
            "tracking",
            "track_ref",
        ),
    )

    directory = bst_value(
        src,
        (
            "directory",
            "_directory",
            "subdir",
            "target_directory",
        ),
    )

    gerrit_project = bst_value(
        src,
        (
            "gerrit_project",
            "_gerrit_project",
            "project",
            "project_name",
        ),
    )

    raw = None
    for attr in (
        "source",
        "_source",
        "node",
        "_node",
        "spec",
        "_spec",
        "yaml",
        "_yaml",
    ):
        try:
            candidate = getattr(src, attr, None)
        except Exception:
            candidate = None

        if candidate is not None:
            raw = candidate
            break

    if raw is not None:
        kind = bst_get(raw, "kind") or kind
        url = bst_get(raw, "url") or bst_get(raw, "path") or url
        ref = bst_get(raw, "ref") or ref
        track = bst_get(raw, "track") or track
        directory = bst_get(raw, "directory") or directory
        gerrit_project = bst_get(raw, "gerrit_project") or gerrit_project

    # buildstream-plugins `git` keeps its URL and ref on a GitMirror.
    try:
        mirror = getattr(src, "mirror", None)
    except Exception:
        mirror = None
    if mirror is not None and not callable(mirror):
        url = url or bst_value(mirror, ("url",))
        ref = ref or bst_value(mirror, ("ref",))

    if ref is None and track is not None:
        ref = track

    if kind is None:
        kind = type(src).__name__

    directory = paths.normalize_relative_dir(directory)

    label = str(kind) if kind else "source"

    if url:
        label += f" {url}"

    if ref:
        label += f" #{ref}"

    if directory:
        label += f" directory={directory}"

    if gerrit_project:
        label += f" gerrit_project={gerrit_project}"

    gerrit_project_effective = paths._normalize_gerrit_project(gerrit_project)

    return {
        "id": f"src{index}",
        "kind": str(kind) if kind is not None else None,
        "url": str(url) if url is not None else None,
        "ref": str(ref) if ref is not None else None,
        "track": str(track) if track is not None else None,
        "directory": directory,
        "gerrit_project": str(gerrit_project) if gerrit_project is not None else None,
        "gerrit_project_effective": gerrit_project_effective,
        "gerrit_project_source": "source-plugin" if gerrit_project is not None else None,
        "label": label,
    }


def source_infos(sources):
    """Attribution records, plain data, of an element's source plugin objects."""
    infos = []

    for i, src in enumerate(sources, 1):
        try:
            infos.append(describe_source_object(src, i))
        except Exception:
            infos.append(
                {
                    "id": f"src{i}",
                    "kind": None,
                    "url": None,
                    "ref": None,
                    "track": None,
                    "directory": "",
                    "gerrit_project": None,
                    "gerrit_project_effective": None,
                    "gerrit_project_source": None,
                    "label": "unparsable-source",
                }
            )

    return infos


def guess_source_info(source_infos, path: str):
    if not source_infos:
        return None

    best = None
    best_len = -1

    for info in source_infos:
        d = info.get("directory", "")

        if not d or d == ".":
            continue

        if path == d or path.startswith(d + "/"):
            if len(d) > best_len:
                best = info
                best_len = len(d)

    if best is not None:
        return best

    if len(source_infos) == 1:
        return source_infos[0]

    return None


def parse_gitreview_text(text: str):
    host = None
    port = None
    project = None

    section = None

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if not line or line.startswith("#") or line.startswith(";"):
            continue

        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue

        if section == "gerrit" and "=" in line:
            key, value = line.split("=", 1)
            key = key.strip().lower()
            value = value.strip()

            if key == "project":
                project = value
            elif key == "host":
                host = value
            elif key == "port":
                port = value

    if host is None and port is None and project is None:
        return None

    return {
        "host": host,
        "port": port,
        "project": project,
        "project_normalized": paths._normalize_gerrit_project(project),
    }


def enrich_origin_with_gitreview(origin_obj, gitreview_info):
    if gitreview_info is None:
        return origin_obj

    if origin_obj is None:
        origin_obj = {"id": "gitreview"}
    else:
        origin_obj = dict(origin_obj)

    origin_obj["gitreview"] = gitreview_info

    gitreview_project = gitreview_info.get("project_normalized") or gitreview_info.get("project")

    if gitreview_project:
        origin_obj["gitreview_project"] = gitreview_project

        source_gerrit_project = origin_obj.get("gerrit_project")

        if source_gerrit_project:
            origin_obj["gerrit_project_match"] = paths._normalize_gerrit_project(
                source_gerrit_project
            ) == paths._normalize_gerrit_project(gitreview_project)

        origin_obj["gerrit_project_effective"] = gitreview_project
        origin_obj["gerrit_project_source"] = "gitreview"

    if origin_obj.get("id") in ("ambiguous", "no-source") and gitreview_project:
        origin_obj["id"] = "gitreview"
    elif "id" not in origin_obj:
        origin_obj["id"] = "gitreview"

    return origin_obj


class MountedGitreviewCache:
    def __init__(self, root: str, mode: str, nearest: bool):
        self.root = root
        self.mode = mode
        self.nearest = nearest
        self.dir_cache = {}
        self.nearest_cache = {}

    def _read_dir(self, rel_dir: str):
        if rel_dir in self.dir_cache:
            return self.dir_cache[rel_dir]

        if rel_dir:
            path = os.path.join(self.root, rel_dir, ".gitreview")
        else:
            path = os.path.join(self.root, ".gitreview")

        info = None

        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    info = parse_gitreview_text(f.read())
            except Exception:
                info = None

        self.dir_cache[rel_dir] = info
        return info

    def for_path(self, rel_path: str, root: str = ""):
        """
        The .gitreview of the repository root `root` (the tree root, or the
        submodule rel_path belongs to), or with `nearest` of the nearest
        directory between rel_path and `root`; never above `root`, whose
        .gitreview belongs to another repository.
        """
        if self.mode == "never":
            return None

        if not self.nearest:
            return self._read_dir(root)

        d = os.path.dirname(rel_path)

        if d in self.nearest_cache:
            return self.nearest_cache[d]

        visited = []
        cur = d

        while True:
            visited.append(cur)

            if cur in self.nearest_cache:
                result = self.nearest_cache[cur]
                for v in visited:
                    self.nearest_cache[v] = result
                return result

            exact = self._read_dir(cur)

            if exact is not None:
                for v in visited:
                    self.nearest_cache[v] = exact
                return exact

            if cur == root:
                for v in visited:
                    self.nearest_cache[v] = None
                return None

            cur = os.path.dirname(cur)


class CasGitreviewCache(MountedGitreviewCache):
    """The same from CAS records, without a mount."""

    def __init__(self, reader, mode, nearest):
        super().__init__("", mode, nearest)
        self.reader = reader

    def _read_dir(self, rel_dir):
        if rel_dir not in self.dir_cache:
            path = f"{rel_dir}/.gitreview" if rel_dir else ".gitreview"
            try:
                data = self.reader.read_file(path)
                info = parse_gitreview_text(data.decode("utf-8", "replace")) if data else None
            except Exception:
                # Origin enrichment is optional; unavailable metadata is not a search error.
                info = None
            self.dir_cache[rel_dir] = info
        return self.dir_cache[rel_dir]


def get_origin_for_element_path(entry, rel_path: str, tree, args: argparse.Namespace):
    if not args.origin:
        return None

    source_info = guess_source_info(entry.sources, rel_path)

    if source_info is not None:
        origin = dict(source_info)
    else:
        origin = {
            "id": "ambiguous" if entry.sources else "no-source",
        }

    module = tree.submodules.for_path(rel_path) if tree.submodules is not None else None
    root = ""
    if module is not None:
        root = module["path"]
        origin["submodule"] = {"path": module["path"], "url": module["url"]}
        # The source's Gerrit project names the superproject, not this file's.
        if origin.get("gerrit_project_source") == "source-plugin":
            origin["gerrit_project_effective"] = None
            origin["gerrit_project_source"] = None

    if args.gitreview_mode != "never":
        needs_gitreview = False

        if args.gitreview_mode == "always":
            needs_gitreview = True
        else:
            if not origin.get("gerrit_project_effective"):
                needs_gitreview = True

        if needs_gitreview:
            if tree.gitreview is not None:
                gitreview_info = tree.gitreview.for_path(rel_path, root)
                if gitreview_info is not None:
                    origin = enrich_origin_with_gitreview(origin, gitreview_info)

    return origin
