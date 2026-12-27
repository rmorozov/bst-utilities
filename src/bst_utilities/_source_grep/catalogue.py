"""Group selected elements by cached source-tree digest without losing attribution."""

from __future__ import annotations

from . import adapter, cas_layout, option_space, origins, paths, source_cache
from .ledger import Failure


def discover_trees(
    elements, args, ledger, use_fuse, trees=None, option_set=None, need_digest=False
):
    """
    Group `elements` into `trees` (a new dict unless one is passed in).

    With `option_set`, the elements came from one --all-options load: an
    element whose name already reached the same tree under another option set
    gains that set in its "option_sets" list instead of a second entry.
    FUSE and blob searches (`need_digest`) skip trees without a CAS digest.
    """
    stats = ledger.stats
    if trees is None:
        trees = {}
    context = f" [options: {option_space.label(option_set)}]" if option_set is not None else ""

    # ------------------------------------------------------------
    # Pass 1: discover unique source trees
    # ------------------------------------------------------------

    for element in elements:
        stats["elements"] += 1

        label = adapter.element_label(element)
        recipe = paths.strip_junction_name(label) if args.strip_junctions else label

        directory, status, detail = source_cache.load_source_directory(element)

        if status == "nosources":
            stats["sourceless_elements"] += 1
            continue

        if status == "unresolved":
            text = f"source refs are unresolved: {label} ({detail})"
            ledger.fail(
                "unresolved_elements",
                f"ERROR: {text}{context}",
                Failure(text, "unresolved"),
                name=label,
            )
            continue

        if status == "uncached":
            text = f"source tree is not cached: {label}"
            if detail:
                text += f" ({detail})"
            ledger.fail(
                "uncached_elements",
                f"ERROR: {text}{context}",
                Failure(text, "uncached"),
                name=label,
            )
            continue

        stats["cached_elements"] += 1

        digest_obj = cas_layout.get_cas_directory_digest(directory)
        digest_value = cas_layout.digest_to_fuse_value(digest_obj)

        if digest_value is None or (need_digest and not getattr(digest_obj, "hash", None)):
            if use_fuse or need_digest:
                text = f"could not determine CAS digest for: {label}"
                ledger.fail(
                    "no_digest_elements",
                    f"WARNING: {text}{context}",
                    Failure(text, "no-digest"),
                    name=label,
                )
                continue
            stats["no_digest_elements"] += 1

            tree_key = f"nondigest:{label}:{id(element)}"
        else:
            tree_key = digest_value

        tree = trees.get(tree_key)
        if tree is None:
            tree = {
                "digest": digest_value,
                "digest_obj": digest_obj,
                "directory": directory,
                "elements": [],
                "recipes_seen": set(),
                "entries": {},
                "mountpoint": None,
                "gitreview": origins.CasGitreviewCache(
                    directory, args.gitreview_mode, args.gitreview_nearest
                )
                if not use_fuse and args.origin
                else None,
            }
            trees[tree_key] = tree
            stats["trees"] += 1

        if option_set is not None:
            key = recipe if args.strip_junctions else label
            existing = tree["entries"].get(key)
            if existing is not None:
                # Sets load one after another, so a repeat of the latest set
                # is a second junction instance within the same load.
                if existing["option_sets"][-1] is option_set:
                    stats["duplicate_elements"] += 1
                else:
                    existing["option_sets"].append(option_set)
                continue
            # Only --origin reads the element later; holding it would keep this
            # option set's whole element graph alive.
            entry = {"element": element if args.origin else None, "label": label, "recipe": recipe}
            entry["option_sets"] = [option_set]
            tree["entries"][key] = entry
            tree["elements"].append(entry)
            continue

        if args.strip_junctions:
            if recipe in tree["recipes_seen"]:
                stats["duplicate_elements"] += 1
                continue
            tree["recipes_seen"].add(recipe)

        tree["elements"].append(
            {
                "element": element,
                "label": label,
                "recipe": recipe,
            }
        )

    return trees
