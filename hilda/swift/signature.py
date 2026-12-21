"""
Read the signature of a Swift function out of the demangling tree of its symbol.

The mangled name records the declared signature: the type the function is a member of, the labels, the type
of each parameter and of the result, ``throws`` and ``async``, and the generic parameters with their
constraints. It does not record ``mutating``.
"""

from dataclasses import dataclass, field
from typing import Optional

from hilda.swift.demangle import Node

__all__ = ["Parameter", "Requirement", "Signature", "UnsupportedSymbolError", "parse_signature"]

# The kind of a signature, by the node of what it is the signature of.
FUNCTION_ENTITIES: dict[str, str] = {"Function": "function", "Allocator": "allocator", "Constructor": "constructor"}
ACCESSORS: dict[str, str] = {
    "Getter": "getter",
    "Setter": "setter",
    "ModifyAccessor": "modify",
    "ReadAccessor": "read",
    "UnsafeAddressor": "addressor",
    "UnsafeMutableAddressor": "addressor",
}
NOMINAL_CONTEXTS = ("Class", "Structure", "Enum", "Protocol")
CLASS_CONTEXTS = ("Class",)
PARAMETER_WRAPPERS = ("InOut", "Owned", "Shared", "Isolated", "Sending", "NoDerivative", "CompileTimeLiteral")


class UnsupportedSymbolError(NotImplementedError):
    """Raise for a symbol that is not a function this module can describe."""

    pass


@dataclass
class Parameter:
    label: Optional[str]
    type: Node
    inout: bool = False
    owned: bool = False


@dataclass
class Requirement:
    """``T: P``: a generic parameter of the function, by depth and index, and a protocol."""

    depth: int
    index: int
    protocol: Node


@dataclass
class Signature:
    #: function, allocator (``init`` that allocates), constructor, getter or setter
    kind: str
    name: str
    #: The nominal type the function is a member of, or None for a global function.
    context: Optional[Node]
    static: bool
    parameters: list[Parameter] = field(default_factory=list)
    #: None for ``Void``.
    result: Optional[Node] = None
    throws: bool = False
    typed_throws: bool = False
    is_async: bool = False
    #: Number of generic parameters at each depth the signature of the function itself declares.
    generic_parameter_counts: list[int] = field(default_factory=list)
    requirements: list[Requirement] = field(default_factory=list)
    #: Whether the symbol is a dispatch thunk: it looks the implementation up in the class of ``self``.
    dispatch_thunk: bool = False
    #: Whether the function is declared in an extension of a protocol, where ``Self`` is generic.
    in_protocol: bool = False
    #: The module of a global function; of a member, the module of the extension that declares it, if one does.
    module: Optional[str] = None

    @property
    def is_member(self) -> bool:
        return self.context is not None

    @property
    def is_class_member(self) -> bool:
        return self.context is not None and self.context.unwrap().kind in CLASS_CONTEXTS

    @property
    def has_self(self) -> bool:
        """Whether a call takes an instance."""
        return self.is_member and not self.static and self.kind != "allocator"


def _is_void(node: Node) -> bool:
    node = node.unwrap()
    return node.kind == "Tuple" and not node.children


def _parameter(node: Node, label: Optional[str]) -> Parameter:
    parameter = Parameter(label=label, type=node)
    node = node.unwrap()

    while node.kind in PARAMETER_WRAPPERS:
        parameter.inout = parameter.inout or node.kind == "InOut"
        parameter.owned = parameter.owned or node.kind == "Owned"
        node = node.children[0].unwrap()

    parameter.type = node
    return parameter


def _function_type(signature: Signature, node: Node, labels: Optional[Node]) -> None:
    node = node.unwrap()

    if node.kind == "DependentGenericType":
        generic = node.child("DependentGenericSignature")

        for child in generic.children:
            if child.kind == "DependentGenericParamCount":
                signature.generic_parameter_counts.append(child.index)
            elif child.kind == "DependentGenericConformanceRequirement":
                subject = child.children[0].unwrap()
                if subject.kind != "DependentGenericParamType":
                    raise UnsupportedSymbolError("a constraint on an associated type is not supported")

                signature.requirements.append(
                    Requirement(subject.children[0].index, subject.children[1].index, child.children[1].unwrap())
                )
            elif child.kind in ("DependentGenericLayoutRequirement", "DependentGenericInverseConformanceRequirement"):
                # AnyObject and ~Copyable constraints: nothing is passed for them.
                continue
            else:
                raise UnsupportedSymbolError(f"a {child.kind} is not supported")

        node = node.children[-1].unwrap()

    if node.kind != "FunctionType":
        raise UnsupportedSymbolError(f"expected a function type, found a {node.kind}")

    signature.throws = node.child("ThrowsAnnotation", "TypedThrowsAnnotation") is not None
    signature.typed_throws = node.child("TypedThrowsAnnotation") is not None
    signature.is_async = node.child("AsyncAnnotation") is not None

    label_nodes = labels.children if labels is not None else []
    arguments = node.child("ArgumentTuple").children[0].unwrap()
    # A parameter list is a tuple; a lone unlabelled parameter is written bare.
    types = [element.child("Type") for element in arguments.children] if arguments.kind == "Tuple" else [arguments]

    for index, type_ in enumerate(types):
        label = None
        if index < len(label_nodes) and label_nodes[index].kind == "Identifier":
            label = label_nodes[index].text

        signature.parameters.append(_parameter(type_, label))

    result = node.child("ReturnType").children[0]
    signature.result = None if _is_void(result) else result.unwrap()


def _context(signature: Signature, node: Node) -> None:
    node = node.unwrap()

    if node.kind == "Extension":
        signature.module = node.children[0].unwrap().text
        node = node.children[1].unwrap()

    if node.kind == "Module":
        signature.module = node.text
        return

    if node.kind not in NOMINAL_CONTEXTS:
        raise UnsupportedSymbolError(f"a function declared in a {node.kind} is not supported")

    signature.context = node
    signature.in_protocol = node.kind == "Protocol"


def _name(node: Optional[Node]) -> str:
    if node is None:
        return ""

    if node.kind == "PrivateDeclName":
        return node.children[-1].text

    if node.kind in ("PrefixOperator", "PostfixOperator", "InfixOperator", "Identifier"):
        return node.text

    raise UnsupportedSymbolError(f"a function named by a {node.kind} is not supported")


def parse_signature(tree: Optional[Node]) -> Signature:
    """
    :param tree: demangling tree of a symbol
    :raise UnsupportedSymbolError: the symbol is not a function, or is of a kind this module does not know
    """
    if tree is None or tree.kind != "Global" or not tree.children:
        raise UnsupportedSymbolError("not a Swift symbol")

    try:
        return _parse(tree)
    except (AttributeError, IndexError) as e:
        # A node this module expects is not there: the tree has a shape it does not know.
        raise UnsupportedSymbolError(f"a symbol with a signature that cannot be read: {e}") from e


def _parse(tree: Node) -> Signature:
    node = tree.children[0]
    static = False
    dispatch_thunk = False

    while node.kind in ("Static", "DispatchThunk"):
        static = static or node.kind == "Static"
        dispatch_thunk = dispatch_thunk or node.kind == "DispatchThunk"
        node = node.children[0]

    if len(tree.children) > 1 and tree.children[1].kind != "Suffix":
        raise UnsupportedSymbolError(f"a {tree.children[1].kind} symbol is not supported")

    if node.kind in FUNCTION_ENTITIES:
        name = _name(node.child("Identifier", "PrivateDeclName", "InfixOperator", "PrefixOperator", "PostfixOperator"))
        signature = Signature(kind=FUNCTION_ENTITIES[node.kind], name=name or "init", context=None, static=static)
        _context(signature, node.children[0])
        _function_type(signature, node.child("Type"), node.child("LabelList"))
    elif node.kind in ACCESSORS:
        storage = node.children[0]
        if storage.kind == "Static":
            static = True
            storage = storage.children[0]

        kind = ACCESSORS[node.kind]
        if storage.kind == "Variable":
            signature = Signature(kind=kind, name=_name(storage.children[1]), context=None, static=static)
            _context(signature, storage.children[0])
            value = storage.child("Type").unwrap()
        elif storage.kind == "Subscript":
            signature = Signature(kind=kind, name="subscript", context=None, static=static)
            _context(signature, storage.children[0])
            _function_type(signature, storage.child("Type"), storage.child("LabelList"))
            value = signature.result
        else:
            raise UnsupportedSymbolError(f"an accessor of a {storage.kind} is not supported")

        if kind == "setter":
            # The new value comes first and is consumed.
            signature.parameters.insert(0, Parameter(label=None, type=value, owned=True))
            signature.result = None
        elif kind == "getter":
            signature.result = value
        else:
            raise UnsupportedSymbolError(f"a {kind} accessor is not supported: call the getter or the setter")
    else:
        raise UnsupportedSymbolError(f"a {node.kind} symbol is not a function")

    signature.dispatch_thunk = dispatch_thunk
    if signature.kind in ("allocator", "constructor"):
        for parameter in signature.parameters:
            parameter.owned = True

    return signature
