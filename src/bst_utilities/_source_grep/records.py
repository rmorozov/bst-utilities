"""Plain records of what a run searches; none of them refers to BuildStream objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple


class Digest(NamedTuple):
    """A CAS digest; as text, the form buildbox-fuse and the path index use."""

    hash: str
    size_bytes: int

    def __str__(self):
        return f"{self.hash}/{self.size_bytes}"


@dataclass(slots=True)
class ElementEntry:
    """An element whose sources are a given tree."""

    label: str
    recipe: str
    sources: list = field(default_factory=list)
    """Attribution records of its sources (origins.source_infos), for --origin."""
    option_sets: list | None = None
    """The --all-options sets that reached the tree, or None in a plain run."""


@dataclass(slots=True)
class Tree:
    """A distinct cached source tree and the elements that share it."""

    digest: Digest
    entries: dict[str, ElementEntry] = field(default_factory=dict)
    """By display name: the recipe with --strip-junctions, else the label."""
    submodules: Any = None
    """submodules.SubmoduleIndex, once the trees were checked."""
    gitreview: Any = None
    """An origins cache of .gitreview files, while the tree is searched."""

    @property
    def elements(self):
        return self.entries.values()
