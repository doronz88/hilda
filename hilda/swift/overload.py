"""
Whether a Python value can be what a parameter of a Swift function takes, which is what picks an overload.

A rank of ``NO`` is only given to a value that is clearly of another type, such as a ``str`` for an ``Int``.
A value this module cannot tell about is ranked ``WEAK``, and the call is left to fail or not.
"""

from typing import TYPE_CHECKING, Any

from hilda.swift import abi
from hilda.swift.demangle import Node
from hilda.swift.lowering import COLLECTIONS, KNOWN_TYPES
from hilda.swift.mangle import BOUND_GENERIC_KINDS, NOMINAL_KINDS, qualified_name
from hilda.swift.symbol import SwiftSymbol
from hilda.swift.value import SwiftValue

if TYPE_CHECKING:
    from hilda.swift.metadata import Metadata

__all__ = ["EXACT", "GOOD", "NO", "WEAK", "describe", "fit"]

#: The value cannot be of the type.
NO = 0
#: The value is converted, or nothing says it is not of the type: an ``int`` for a ``Double``, an address.
WEAK = 1
#: The value is of the family of the type: an ``int`` for an ``Int32``, a ``list`` for an ``Array``.
GOOD = 2
#: The value is what Swift takes a literal of that kind to be, or is of the very type: an ``int`` for an ``Int``.
EXACT = 3

INTEGERS = frozenset(f"Swift.{sign}{bits}" for sign in ("Int", "UInt") for bits in ("", "8", "16", "32", "64"))
FLOATS = frozenset(("Swift.Double", "Swift.Float", "Swift.Float16", "Swift.Float80"))
SCALARS = INTEGERS | FLOATS | {"Swift.Bool", "Swift.String"}
POINTERS = frozenset(name for name, type_ in KNOWN_TYPES.items() if type_ is abi.Pointer)
# The collections a list makes.
SEQUENCES = COLLECTIONS - {"Swift.Dictionary"}
CLASS_KINDS = ("Class", "BoundGenericClass")
STRUCT_KINDS = ("Structure", "BoundGenericStructure")


def _name(metadata: "Metadata") -> str:
    """The qualified name of the type of a value, without generic arguments, as :func:`qualified_name` gives it."""
    descriptor = metadata.descriptor
    return descriptor.qualified_name if descriptor is not None else metadata.name


def _last(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _is_nominal(node: Node) -> bool:
    return node.kind in NOMINAL_KINDS or node.kind in BOUND_GENERIC_KINDS


def _arguments(node: Node) -> list[Node]:
    """The generic arguments of a bound generic type."""
    return node.children[1].children if len(node.children) > 1 else []


def describe(node: Node) -> str:
    """The type of a parameter, for a message."""
    node = node.unwrap()
    if node.kind == "Tuple":
        return f"tuple of {len(node.children)}"

    if not _is_nominal(node):
        return node.kind

    name = qualified_name(node)
    if name == "Swift.Optional" and _arguments(node):
        return f"{describe(_arguments(node)[0])}?"

    return name


def _fit_named(metadata: "Metadata", name: str) -> int:
    """A value that knows its Swift type, for a nominal type."""
    value_type = _name(metadata)
    if value_type == name:
        return EXACT

    # A type that is declared in an extension is not named the same way by its descriptor and by a symbol.
    return GOOD if _last(value_type) == _last(name) else NO


def _fit_object(value: SwiftSymbol, node: Node, name: str) -> int:
    """An instance of a Swift class."""
    if name in POINTERS:
        return WEAK
    if node.kind not in CLASS_KINDS:
        return NO

    if any(_name(metadata) == name for metadata in value.classes):
        return EXACT

    # An Objective-C superclass is not among the Swift classes of the instance.
    return WEAK if name.startswith("__C.") else NO


def fit(value: Any, node: Node) -> int:
    """
    Rank how well a Python value fits the type of a parameter.

    :param node: the type, from the demangling of the function
    :return: ``NO``, ``WEAK``, ``GOOD`` or ``EXACT``
    """
    node = node.unwrap()
    if node.kind == "Tuple":
        if isinstance(value, (tuple, list)):
            return GOOD if len(value) == len(node.children) else NO
        return WEAK if isinstance(value, (SwiftValue, bytes, bytearray, abi.Tagged)) else NO

    if not _is_nominal(node):
        # A generic parameter, an existential, a function, a metatype: nothing to tell by.
        return WEAK

    name = qualified_name(node)

    if isinstance(value, SwiftValue):
        ranked = _fit_named(value.metadata, name)
        if ranked or name != "Swift.Optional":
            return ranked

    if name == "Swift.Optional" and _arguments(node):
        if value is None or (isinstance(value, abi.Tagged) and isinstance(value.type, abi.Optional)):
            return GOOD
        return fit(value, _arguments(node)[0])

    if isinstance(value, abi.Tagged):
        # A value tagged with a scalar type is of that type and of no other.
        if any(value.type is KNOWN_TYPES.get(scalar) for scalar in SCALARS):
            return EXACT if KNOWN_TYPES.get(name) is value.type else NO
        return WEAK

    if value is None:
        return NO

    if isinstance(value, SwiftSymbol):
        return _fit_object(value, node, name)

    if isinstance(value, bool):
        return EXACT if name == "Swift.Bool" else WEAK if name in INTEGERS else NO

    if isinstance(value, int):
        if name == "Swift.Int":
            return EXACT
        if name in INTEGERS or name in POINTERS:
            return GOOD
        # Anything else that is not a String may be given by its address; an enum, by its bits as a number.
        return NO if name == "Swift.String" else WEAK

    if isinstance(value, float):
        if name == "Swift.Double":
            return EXACT
        return GOOD if name in FLOATS or _last(name) == "CGFloat" else NO

    if isinstance(value, str):
        return EXACT if name == "Swift.String" else NO

    plain = name not in SCALARS and name not in POINTERS and name not in COLLECTIONS and node.kind not in CLASS_KINDS

    if isinstance(value, (bytes, bytearray)):
        # The bytes of a value passed by address, or of an enum.
        return WEAK if plain else NO

    if isinstance(value, dict):
        if name == "Swift.Dictionary":
            return GOOD
        return WEAK if plain and node.kind in STRUCT_KINDS else NO

    if isinstance(value, (list, tuple)):
        if name in SEQUENCES and isinstance(value, list):
            return GOOD
        # The stored properties of a struct, in order.
        return WEAK if plain and node.kind in STRUCT_KINDS else NO

    return WEAK
