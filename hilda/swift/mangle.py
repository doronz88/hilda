"""
Mangle the name of a type into the string the Swift runtime looks the type up by, which is also what the
symbols of its members start with.

A type inside a symbol cannot be cut out of the symbol name, because it may be written as a substitution of
something earlier in the name. So the type is mangled again, from its tree, in the long form: no
substitutions, which the runtime accepts as well. A type that is known by its descriptor, or by its name as
Swift writes it, is mangled the same way.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Optional

from hilda.swift.demangle import Node
from hilda.swift.metadata import CONTEXT_CLASS, CONTEXT_ENUM, CONTEXT_MODULE, CONTEXT_STRUCT

if TYPE_CHECKING:
    from hilda.swift.metadata import ContextDescriptor

__all__ = [
    "BOUND_GENERIC_KINDS",
    "MODULES",
    "NOMINAL_KINDS",
    "UnsupportedTypeError",
    "mangle_candidates",
    "mangle_descriptor",
    "mangle_type",
    "qualified_name",
]

NOMINAL_KINDS: dict[str, str] = {
    "Structure": "V",
    "Class": "C",
    "Enum": "O",
    "Protocol": "P",
    "TypeAlias": "a",
    "OtherNominalType": "XY",
}
BOUND_GENERIC_KINDS = ("BoundGenericStructure", "BoundGenericClass", "BoundGenericEnum", "BoundGenericOtherNominalType")
MODULES: dict[str, str] = {"Swift": "s", "__C": "So", "__C_Synthesized": "SC"}
# The letter that ends the name of a nominal type, by the kind of its descriptor.
DESCRIPTOR_KINDS: dict[int, str] = {
    CONTEXT_CLASS: NOMINAL_KINDS["Class"],
    CONTEXT_STRUCT: NOMINAL_KINDS["Structure"],
    CONTEXT_ENUM: NOMINAL_KINDS["Enum"],
}
# The common types of the standard library have a short name, which is how the symbols of their members start.
STANDARD_TYPES: dict[str, str] = {
    "Swift.String": "SS",
    "Swift.Substring": "Ss",
    "Swift.Character": "SJ",
    "Swift.Int": "Si",
    "Swift.UInt": "Su",
    "Swift.Bool": "Sb",
    "Swift.Double": "Sd",
    "Swift.Float": "Sf",
    "Swift.Array": "Sa",
    "Swift.Dictionary": "SD",
    "Swift.Set": "Sh",
    "Swift.Optional": "Sq",
}


class UnsupportedTypeError(NotImplementedError):
    """Raise for a type this module cannot mangle."""

    pass


def _identifier(text: str) -> str:
    if not text.isascii() or text[:1].isdigit() or not text:
        raise UnsupportedTypeError(f"cannot mangle the identifier {text!r}")

    return f"{len(text)}{text}"


def _module(name: str) -> str:
    # A few modules have a short name.
    return MODULES.get(name) or _identifier(name)


def _context(node: Node, arguments: list[list[str]]) -> str:
    node = node.unwrap()

    if node.kind == "Module":
        return _module(node.text)

    if node.kind == "Extension":
        # A type declared in an extension: the extended type, then the module of the extension.
        return _nominal(node.children[1], arguments) + _context(node.children[0], arguments) + "E"

    return _nominal(node, arguments)


def _nominal(node: Node, arguments: list[list[str]]) -> str:
    """
    Mangle a nominal type without its generic arguments, collecting those of every level, outermost first.
    """
    node = node.unwrap()

    if node.kind in BOUND_GENERIC_KINDS:
        mangled = _nominal(node.children[0], arguments)
        # The level of this type is the last one _nominal added.
        arguments[-1] = [mangle_type(argument) for argument in node.children[1].children]
        return mangled

    if node.kind not in NOMINAL_KINDS:
        raise UnsupportedTypeError(f"cannot mangle a {node.kind} as a nominal type")

    context = _context(node.children[0], arguments)
    name = node.children[1]

    if name.kind == "PrivateDeclName":
        identifier = _identifier(name.children[1].text) + _identifier(name.children[0].text) + "LL"
    elif name.kind == "Identifier":
        identifier = _identifier(name.text)
    else:
        raise UnsupportedTypeError(f"cannot mangle a type named by a {name.kind}")

    arguments.append([])
    return context + identifier + NOMINAL_KINDS[node.kind]


def _type_list(types: list[str]) -> str:
    """Mangle a list of types, each optionally followed by a label."""
    if not types:
        return "y"

    return types[0] + "_" + "".join(types[1:])


def _protocol(node: Node) -> str:
    # A protocol in a list is written without the trailing P.
    return _nominal(node, [])[:-1]


def _index(value: int) -> str:
    """A number as the mangling writes one: ``_`` for 0, then ``0_``, ``1_`` and so on."""
    return "_" if value == 0 else f"{value - 1}_"


def mangle_type(node: Node) -> str:
    """
    :param node: a type of a demangling tree
    :return: its mangled name, without a ``$s`` prefix. A generic parameter stays one: the name is then
        looked up in the type that binds it.
    :raise UnsupportedTypeError: the type is of a kind this function does not know
    """
    node = node.unwrap()
    kind = node.kind

    if kind == "DependentGenericParamType":
        depth, index = node.children[0].index or 0, node.children[1].index or 0
        if depth == 0:
            return "x" if index == 0 else "q" + _index(index - 1)

        return "qd" + _index(depth - 1) + _index(index)

    if kind in NOMINAL_KINDS or kind in BOUND_GENERIC_KINDS:
        arguments: list[list[str]] = []
        mangled = _nominal(node, arguments)
        if any(arguments):
            mangled += "y" + "_".join("".join(level) for level in arguments) + "G"

        return mangled

    if kind == "Tuple":
        if not node.children:
            return "yt"

        elements: list[str] = []
        for element in node.children:
            label = element.child("TupleElementName")
            mangled = mangle_type(element.child("Type"))
            elements.append(mangled + (_identifier(label.text) if label is not None else ""))

        return _type_list(elements) + "t"

    if kind in ("FunctionType", "NoEscapeFunctionType"):
        if node.child("AsyncAnnotation", "TypedThrowsAnnotation", "GlobalActorFunctionType") is not None:
            raise UnsupportedTypeError("cannot mangle this function type")

        parameters = node.child("ArgumentTuple").children[0].unwrap()
        if parameters.kind == "Tuple":
            parameters_mangled = _type_list([mangle_type(e.child("Type")) for e in parameters.children])
        else:
            parameters_mangled = mangle_type(parameters)

        result = mangle_type(node.child("ReturnType").children[0])
        throws = "K" if node.child("ThrowsAnnotation") is not None else ""
        return result + parameters_mangled + throws + ("XE" if kind == "NoEscapeFunctionType" else "c")

    if kind == "Metatype":
        return mangle_type(node.children[-1]) + "m"

    if kind == "ExistentialMetatype":
        return mangle_type(node.children[-1]) + "Xp"

    if kind == "ProtocolList":
        protocols = [_protocol(protocol) for protocol in node.children[0].children]
        return _type_list(protocols) + "p"

    if kind == "ProtocolListWithAnyObject":
        protocols = [_protocol(protocol) for protocol in node.children[0].children[0].children]
        return _type_list(protocols) + "Xl"

    if kind == "ProtocolListWithClass":
        protocols = [_protocol(protocol) for protocol in node.children[0].children[0].children]
        return _type_list(protocols) + mangle_type(node.children[1]) + "Xc"

    if kind == "ExistentialType" or kind == "ConstrainedExistential":
        return mangle_type(node.children[0])

    raise UnsupportedTypeError(f"cannot mangle a {kind}")


def qualified_name(node: Node) -> str:
    """``Module.Outer.Name`` of a nominal type of a demangling tree, without generic arguments."""
    node = node.unwrap()

    if node.kind in BOUND_GENERIC_KINDS:
        return qualified_name(node.children[0])

    if node.kind == "Module":
        return node.text

    if node.kind == "Extension":
        return qualified_name(node.children[1])

    if node.kind in NOMINAL_KINDS:
        name = node.children[1]
        text = name.children[1].text if name.kind == "PrivateDeclName" else name.text
        return f"{qualified_name(node.children[0])}.{text}"

    raise UnsupportedTypeError(f"a {node.kind} has no qualified name")


def mangle_descriptor(descriptor: "ContextDescriptor") -> Optional[str]:
    """
    :param descriptor: the descriptor of a nominal type, or of a module
    :return: its mangled name, without generic arguments and without a ``$s`` prefix; None for a type that
        has no name of this form, such as one declared inside a function
    """
    standard = STANDARD_TYPES.get(descriptor.qualified_name)
    if standard is not None:
        return standard

    try:
        if descriptor.kind == CONTEXT_MODULE:
            return _module(descriptor.name)

        letter = DESCRIPTOR_KINDS.get(descriptor.kind)
        parent = mangle_descriptor(descriptor.parent) if descriptor.parent is not None else None
        if letter is None or parent is None:
            return None

        return parent + _identifier(descriptor.name) + letter
    except UnsupportedTypeError:
        return None


def mangle_candidates(path: Sequence[str]) -> list[str]:
    """
    :param path: the components of the qualified name of a nominal type, its module first
    :return: the mangled names the type may have, without a ``$s`` prefix: a name as Swift writes it does
        not say whether the type, and each type it is nested in, is a class, a struct or an enum. None if a
        component is not an identifier this module can mangle.
    """
    try:
        candidates = [_module(path[0])]
        for component in path[1:]:
            identifier = _identifier(component)
            candidates = [
                candidate + identifier + letter for candidate in candidates for letter in DESCRIPTOR_KINDS.values()
            ]
    except UnsupportedTypeError:
        return []

    return candidates
