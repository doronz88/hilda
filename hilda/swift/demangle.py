"""
Demangle Swift symbols on the host, with the ``swift-demangle`` of the Xcode toolchain.

The tool prints the parse tree of a symbol, which names the kind of every type in a signature (struct,
class, enum, protocol). The demangled text does not, and the kind decides how a value is passed.
"""

import re
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from hilda.exceptions import HildaException

__all__ = ["Node", "SwiftDemangleError", "demangle", "demangle_trees", "is_swift_symbol"]

SWIFT_PREFIXES = ("$s", "_$s", "$S", "_$S", "_T0", "$e", "_$e")

_NODE = re.compile(r"^( *)kind=(\w+)(?:, text=\"(.*)\")?(?:, index=(\d+))?$")
_HEADER = "Demangling for "


class SwiftDemangleError(HildaException):
    """Raise when swift-demangle is missing or its output cannot be read."""

    pass


@dataclass
class Node:
    """A node of a demangling tree."""

    kind: str
    text: Optional[str] = None
    index: Optional[int] = None
    children: list["Node"] = field(default_factory=list)

    def child(self, *kinds: str) -> Optional["Node"]:
        """The first child of one of the given kinds."""
        for child in self.children:
            if child.kind in kinds:
                return child

        return None

    def unwrap(self) -> "Node":
        """The node itself, out of the ``Type`` nodes a tree wraps a type in."""
        node = self
        while node.kind == "Type" and node.children:
            node = node.children[0]

        return node

    def __repr__(self) -> str:
        text = f" {self.text!r}" if self.text is not None else ""
        index = f" #{self.index}" if self.index is not None else ""
        return f"<Node {self.kind}{text}{index} children={len(self.children)}>"


def is_swift_symbol(name: Optional[str]) -> bool:
    """Whether a symbol name is a Swift mangled name."""
    return bool(name) and name.startswith(SWIFT_PREFIXES)


def _run(arguments: list[str], names: list[str]) -> str:
    try:
        result = subprocess.run(
            ["xcrun", "swift-demangle", *arguments],
            input="\n".join(names) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as e:
        raise SwiftDemangleError(f"failed to run swift-demangle: {e}") from e

    return result.stdout


def demangle(names: list[str], simplified: bool = False) -> list[str]:
    """
    Demangle symbol names.

    :param names: mangled names; a name that is not a Swift symbol comes back unchanged
    :param simplified: leave module names and other noise out
    :return: one string for each name
    """
    if not names:
        return []

    arguments = ["--compact"]
    if simplified:
        arguments.append("--simplified")

    lines = _run(arguments, names).split("\n")[: len(names)]
    if len(lines) != len(names):
        raise SwiftDemangleError("swift-demangle did not answer for every name")

    return lines


def demangle_trees(names: list[str]) -> list[Optional[Node]]:
    """
    Parse symbol names.

    :param names: mangled names
    :return: the root :class:`Node` of each name, or None for a name that does not demangle
    """
    if not names:
        return []

    trees: dict[str, Node] = {}
    current: Optional[str] = None
    stack: list[Node] = []

    for line in _run(["--expand"], names).split("\n"):
        if line.startswith(_HEADER):
            current = line[len(_HEADER) :]
            stack = []
            continue

        match = _NODE.match(line)
        if match is None or current is None:
            # The demangled text follows each tree and ends it.
            continue

        indent, kind, text, index = match.groups()
        depth = len(indent) // 2
        node = Node(kind=kind, text=text, index=int(index) if index is not None else None)

        if depth == 0:
            trees[current] = node
            stack = [node]
            continue

        del stack[depth:]
        if not stack:
            continue

        stack[-1].children.append(node)
        stack.append(node)

    return [trees.get(name) for name in names]
