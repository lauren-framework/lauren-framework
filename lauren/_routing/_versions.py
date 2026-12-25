"""Which API versions serve a path, answered in one walk (private).

Versions that share their paths have one complete route tree each. A refused request (404, 405, an
unsupported version, a preflight) has to know what *every* version answers at its path.
:meth:`Router.freeze` therefore folds the trees into one: a :class:`VersionNode` per template, which
remembers for each version the methods allowed there and the template's rank in that version's own
match order. One walk then finds all nodes a path reaches, whatever the number of versions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any


class VersionNode:
    """One path template of any version (compared by identity)."""

    __slots__ = ("root", "serving", "statics", "params", "wildcard")

    def __init__(self, root: VersionNode | None = None) -> None:
        #: The root of the node's tree: there is one tree per host pattern.
        self.root: VersionNode = root if root is not None else self
        #: Version → (rank in that version's match order, methods allowed).
        self.serving: dict[str, tuple[int, tuple[str, ...]]] = {}
        self.statics: dict[str, VersionNode] = {}
        #: Converter key → (converter, node); any segment matches where the converter is ``None``.
        self.params: dict[str, tuple[Any, VersionNode]] = {}
        self.wildcard: VersionNode | None = None

    def add(
        self, version: str, node: Any, allow: Callable[[Any], tuple[str, ...]], rank: Iterator[int]
    ) -> None:
        """Fold in ``node`` of ``version``'s route tree, and everything below it.

        The recursion follows the router's match order. Versions may order parameters of equal
        specificity differently, hence a rank per version.
        """
        if node.has_routes():
            self.serving[version] = (next(rank), allow(node))
        for text, child in node.children_static.items():
            mine = self.statics.get(text)
            if mine is None:
                mine = self.statics[text] = VersionNode(self.root)
            mine.add(version, child, allow, rank)
        for child in node.param_children:
            known = self.params.get(child.segment)
            if known is None:
                known = self.params[child.segment] = (child.converter, VersionNode(self.root))
            known[1].add(version, child, allow, rank)
        if node.child_wildcard is not None:
            if self.wildcard is None:
                self.wildcard = VersionNode(self.root)
            self.wildcard.add(version, node.child_wildcard, allow, rank)

    def collect(self, segments: list[str], idx: int, out: list[VersionNode]) -> None:
        """Append every node with routes that ``segments[idx:]`` reaches from here."""
        if idx == len(segments):
            if self.serving:
                out.append(self)
        else:
            seg = segments[idx]
            child = self.statics.get(seg)
            if child is not None:
                child.collect(segments, idx + 1, out)
            if seg:
                for converter, node in self.params.values():
                    if converter is None or converter.matches(seg):
                        node.collect(segments, idx + 1, out)
        if self.wildcard is not None:
            out.append(self.wildcard)


def allowed_by_version(nodes: Iterable[VersionNode]) -> dict[str, set[str]]:
    """Version → methods it answers, for the nodes one path reaches.

    Within a tree the best-ranked node of a version decides; the trees of several matching host
    patterns add up.
    """
    best: dict[tuple[VersionNode, str], tuple[int, tuple[str, ...]]] = {}
    for node in nodes:
        for version, found in node.serving.items():
            key = (node.root, version)
            if key not in best or found[0] < best[key][0]:
                best[key] = found
    out: dict[str, set[str]] = {}
    for (_, version), (_, methods) in best.items():
        out.setdefault(version, set()).update(methods)
    return out


__all__ = ["VersionNode", "allowed_by_version"]
