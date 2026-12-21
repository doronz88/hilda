"""
The members of a Swift type by name: picking the getter, the setter or the overload a use of the name means,
and what the wrappers of an instance, of a value and of a type share to give their members as attributes.
"""

from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.swift.abi import ArgumentError
from hilda.swift.metadata import MetadataKind

if TYPE_CHECKING:
    from hilda.swift.function import SwiftFunction
    from hilda.swift.metadata import Metadata

__all__ = [
    "Listing",
    "MemberAccess",
    "SwiftCallable",
    "SwiftMethodGroup",
    "assign_member",
    "is_hidden",
    "is_member",
    "lookup_member",
    "member_names",
    "stored_properties",
]

# The kinds of function a wrapper reaches by the name of a member: it calls a getter to read the member and a
# setter to assign it, and gives a method to be called.
MEMBER_KINDS = ("getter", "setter", "function")
HIDDEN_NOTE = "    // as ['...']: an attribute of Hilda's has that name, so the member is reached by subscript"


class SwiftCallable:
    """
    What a Swift function, the overloads of a name and a method of an instance have in common.

    A keyword is always an argument label of the Swift declaration: ``scale(point, by=2.0)``. What Hilda has
    to be told besides is said with :meth:`bind` and :meth:`generic`, so that no label is taken for an
    option.
    """

    def __call__(self, /, *args: Any, **labelled: Any) -> Any:
        return self._call_with(args, labelled)

    def bind(self, instance: Any) -> "SwiftCallable":
        """
        :param instance: what the method is called on; the metatype, for a class method called on a subclass
        :return: the same, called on that instance: ``greet.bind(counter)('me')``
        """
        raise NotImplementedError

    def generic(self, *types: Union[str, "Metadata"]) -> "SwiftCallable":
        """
        :param types: what the generic parameters of the function are, when the arguments do not tell:
            Metadata, or mangled type names such as ``'Sf'``
        :return: the same, with those types: ``describe.generic('Sf')(1.5)``
        """
        raise NotImplementedError

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        """
        :param args: the arguments given by position
        :param labelled: the arguments given by their label
        """
        raise NotImplementedError


class SwiftMethodGroup(SwiftCallable):
    """The functions of a type that share a name: overloads, and the same method up the class hierarchy."""

    def __init__(
        self,
        name: str,
        functions: list["SwiftFunction"],
        instance: Any,
        generics: tuple[Union[str, "Metadata"], ...] = (),
    ) -> None:
        self.name = name
        self.functions = functions
        self.instance = instance
        self.generics = generics

    def bind(self, instance: Any) -> "SwiftMethodGroup":
        return SwiftMethodGroup(self.name, self.functions, instance, self.generics)

    def generic(self, *types: Union[str, "Metadata"]) -> "SwiftMethodGroup":
        return SwiftMethodGroup(self.name, self.functions, self.instance, types)

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        """
        Call the function the arguments fit best: by their labels and their number, then by how close each
        value is to the type of its parameter. An ``int`` picks ``Int`` over ``Double``, and never ``String``.

        :raise TypeError: no function takes these arguments, or functions with other labels take them as well
        """
        candidates: list[tuple[tuple[bool, int], SwiftFunction, list[Any]]] = []
        for function in self.functions:
            ordered = function.arguments(args, labelled)
            ranked = function.fit(ordered) if ordered is not None else 0
            if ranked:
                # A call written as Swift writes it, every label given, comes before one that leaves labels out.
                as_written = all(label == "_" or label in labelled for label in function.labels)
                candidates.append(((as_written, ranked), function, ordered))

        if not candidates:
            raise TypeError(f"no {self.name} takes these arguments; there is:\n{self._signatures(self.functions)}")

        # The sort is stable: of the functions that fit as well, the first stays first. It is the override
        # of the most derived class.
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        best = [function for ranked, function, _ in candidates if ranked == candidates[0][0]]
        if len({function.labels for function in best}) > 1:
            raise TypeError(
                f"several {self.name} take these arguments; give the labels of one:\n{self._signatures(best)}"
            )

        mismatch: Optional[ArgumentError] = None
        for _, function, ordered in candidates:
            try:
                return function.invoke(ordered, None, self.instance, self.generics)
            except ArgumentError as e:
                # What the ranking could not tell, such as a generic parameter the value does not conform to.
                # Nothing was called yet: the next function may still take the arguments.
                mismatch = mismatch or e

        raise mismatch

    @staticmethod
    def _signatures(functions: list["SwiftFunction"]) -> str:
        return "\n".join(f"  {function.demangled}" for function in functions)

    def __repr__(self) -> str:
        return f"<SwiftMethodGroup {self.name} ({len(self.functions)})>"


def is_hidden(wrapper: object, name: str) -> bool:
    """
    Whether an attribute of a wrapper has the name of a Swift member. The attribute is what ``wrapper.name``
    gives and sets, and the member is reached with ``wrapper['name']``.
    """
    return name in getattr(wrapper, "__dict__", ()) or hasattr(type(wrapper), name)


def is_member(function: "SwiftFunction", static: bool = False) -> bool:
    """
    Whether a function is one a wrapper reaches by the name of a member: an accessor of a property, or a
    method. An initializer is not: a type is called to make an instance.

    :param static: whether the wrapper is that of a type, whose members are the static ones; the members
        of an instance or of a value are those that take ``self``
    """
    signature = function.signature
    return signature.kind in MEMBER_KINDS and signature.has_self != static


def member_names(functions: list["SwiftFunction"], static: bool = False) -> set[str]:
    """The names of the computed properties and of the methods among the functions of a type."""
    return {function.name for function in functions if is_member(function, static)}


def _named(functions: list["SwiftFunction"], name: str, kind: str, static: bool) -> list["SwiftFunction"]:
    found = [f for f in functions if f.name == name and f.signature.kind == kind and is_member(f, static)]
    # A dispatch thunk finds the override of the class of the instance: prefer it to the body it stands for.
    return sorted(found, key=lambda function: not function.signature.dispatch_thunk)


def lookup_member(functions: list["SwiftFunction"], name: str, instance: Any, static: bool = False) -> Any:
    """
    Get a computed property or a method out of the functions of a type.

    :param functions: the functions of the type; of those that fit as well, the first is preferred
    :param name: the name of the member
    :param instance: what the member is of: an instance or a value. For a static member, the metatype of a
        class or the metadata of a struct or an enum.
    :param static: whether to look for a static member
    :return: the value of a property, or the methods of that name as a SwiftMethodGroup
    :raise AttributeError: the functions have no getter and no method of that name
    """
    getters = _named(functions, name, "getter", static)
    if getters:
        return getters[0].invoke((), instance=instance)

    methods = _named(functions, name, "function", static)
    if methods:
        return SwiftMethodGroup(name, methods, instance)

    raise AttributeError(name)


def assign_member(functions: list["SwiftFunction"], name: str, instance: Any, value: Any, static: bool = False) -> bool:
    """
    Set a property through its setter, out of the functions of a type.

    :param functions: the functions of the type
    :param name: the name of the property
    :param instance: what the property is of, as for :func:`lookup_member`
    :param value: what to set it to
    :param static: whether to look for a static property
    :return: False if the functions have no setter of that name, and nothing was set
    """
    setters = _named(functions, name, "setter", static)
    if setters:
        setters[0].invoke((value,), instance=instance)

    return bool(setters)


def stored_properties(metadata: "Metadata") -> dict[str, tuple[int, Optional["Metadata"]]]:
    """
    The stored properties a struct or a Swift class declares, in the order of the declaration.

    :return: name to (offset, metadata of the type). The offset is from the start of a value of a struct,
        or of an instance of a class. The metadata is None for a type that cannot be read.
    """
    descriptor = metadata.descriptor
    if descriptor is None or metadata.kind not in (MetadataKind.CLASS, MetadataKind.STRUCT):
        return {}

    return {
        field.name: (offset, metadata.field_type(field))
        for field, offset in zip(descriptor.fields, metadata.field_offsets)
    }


class MemberAccess:
    """
    Gives the Swift members of what a wrapper stands for as attributes and by subscript: ``wrapper.name``
    and ``wrapper['name']`` read a member, and assigning to either sets a property.

    An attribute of the wrapper itself comes first: a Swift member of the same name is only reached by
    subscript.
    """

    def member(self, name: str) -> Any:
        """Get a member by name."""
        raise NotImplementedError

    def set_member(self, name: str, value: Any) -> None:
        """Set a property by name."""
        raise NotImplementedError

    def _member_names(self) -> set[str]:
        """The names :meth:`member` gives something for."""
        raise NotImplementedError

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        return self.member(name)

    def __setattr__(self, name: str, value: Any) -> None:
        # An attribute of Hilda's is set as one, as it is read as one: wrapper['name'] = value sets the member.
        if name.startswith("_") or is_hidden(self, name):
            super().__setattr__(name, value)
        else:
            self.set_member(name, value)

    def __getitem__(self, name: str) -> Any:
        return self.member(name)

    def __setitem__(self, name: str, value: Any) -> None:
        self.set_member(name, value)

    def __dir__(self) -> list[str]:
        return sorted(self._member_names() | set(super().__dir__()))


def _described(address: int, metadata: "Metadata") -> str:
    """What ``print`` shows for the value at an address, or the name of what failed when nothing does."""
    try:
        return metadata.swift.describe(address, metadata)
    except Exception as e:
        return f"<{type(e).__name__}>"


class Listing:
    """
    What ``show()`` prints for a wrapper: a head, a line for each stored property, case and function, and a
    closing brace.

    A line is marked when the wrapper reaches what it shows by a name that is also an attribute of Hilda's:
    ``wrapper['name']`` is then the only way to it. A note at the end says what the mark means.
    """

    def __init__(self, wrapper: object, head: str) -> None:
        """
        :param wrapper: the wrapper whose ``show()`` this is
        :param head: the first line, up to the opening brace and what follows it
        """
        self._wrapper = wrapper
        self._lines = [head]
        self._hidden = False

    def add(self, text: str, comment: Optional[str] = None, member: Optional[str] = None) -> None:
        """
        Add a line.

        :param text: what the line shows
        :param comment: what to say of it at the end of the line, such as an offset or an address
        :param member: the name the wrapper reaches it by, if it does
        """
        comments = [comment] if comment is not None else []
        if member is not None and is_hidden(self._wrapper, member):
            comments.append(f"as ['{member}']")
            self._hidden = True

        self._lines.append(f"    {text}  // {', '.join(comments)}" if comments else f"    {text}")

    def add_fields(
        self,
        fields: dict[str, tuple[int, Optional["Metadata"]]],
        address: Optional[int] = None,
        members: Collection[str] = (),
    ) -> None:
        """
        Add a line for each stored property.

        :param fields: name to (offset, metadata of the type)
        :param address: where the instance or the value is, to show what each stored property holds
        :param members: the names of the stored properties the wrapper gives by name
        """
        for name, (offset, type_) in fields.items():
            text = f"var {name}: {type_.name if type_ is not None else '?'}"
            if address is not None and type_ is not None:
                text += f" = {_described(address + offset, type_)}"

            self.add(text, f"0x{offset:x}", name if name in members else None)

    def add_functions(self, functions: list["SwiftFunction"], static: bool = False) -> None:
        """
        Add a line for each function.

        :param static: whether the wrapper is that of a type, as for :func:`is_member`
        """
        for function in functions:
            self.add(
                function.demangled, f"0x{function.address:x}", function.name if is_member(function, static) else None
            )

    def __str__(self) -> str:
        return "\n".join([*self._lines, *([HIDDEN_NOTE] if self._hidden else []), "}"])
