"""Group selected elements by cached source-tree digest without losing attribution."""

from __future__ import annotations

from . import adapter, option_space, origins, paths
from .ledger import Failure
from .records import ElementEntry, Tree


def discover_trees(elements, args, ledger, trees, option_set=None):
    """
    Group `elements` into `trees`, by the digest of their cached sources.

    With `option_set`, the elements came from one --all-options load: an
    element whose name already reached the same tree under another option set
    gains that set in its option_sets instead of a second entry. The records
    hold plain data, so no option set's element graph outlives its load.
    """
    stats = ledger.stats
    context = f" [options: {option_space.label(option_set)}]" if option_set is not None else ""

    for element in elements:
        stats["elements"] += 1

        label = adapter.element_label(element)
        recipe = paths.strip_junction_name(label) if args.strip_junctions else label

        digest, status, detail = adapter.source_tree(element)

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

        tree = trees.get(digest)
        if tree is None:
            tree = trees[digest] = Tree(digest)
            stats["trees"] += 1

        entry = tree.entries.get(recipe)
        if entry is not None:
            # Sets load one after another, so a repeat of the latest set is a
            # second junction instance within the same load.
            if option_set is None or entry.option_sets[-1] is option_set:
                stats["duplicate_elements"] += 1
            else:
                entry.option_sets.append(option_set)
            continue

        tree.entries[recipe] = ElementEntry(
            label=label,
            recipe=recipe,
            sources=origins.source_infos(adapter.element_sources(element)) if args.origin else [],
            option_sets=None if option_set is None else [option_set],
        )
