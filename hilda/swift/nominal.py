"""
A Swift type as a Python object, the way ``Class`` is an Objective-C class.

What the type is made of comes from its metadata. Its functions come from the symbol table: metadata does
not name them, so a function whose symbol was stripped cannot be called by name.
"""

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.swift.members import (
    Listing,
    MemberAccess,
    SwiftMethodGroup,
    assign_member,
    lookup_member,
    member_names,
    stored_properties,
)
from hilda.swift.metadata import Metadata, MetadataKind
from hilda.swift.process import while_stopped

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport
    from hilda.swift.function import SwiftFunction
    from hilda.swift.metadata import Method

__all__ = ["SwiftNominal"]

# The class every Swift class without a superclass has for one, by the names the runtime gives it.
ROOT_CLASSES = ("_TtCs12_SwiftObject", "Swift._SwiftObject")


class SwiftNominal(MemberAccess):
    """
    A Swift type: a class, a struct or an enum.

    Call it to make an instance with one of its initializers, labels as keywords:
    ``Counter(start=5, name='x')``. Its static methods and static properties are attributes, those a class
    inherits from its Swift superclasses included: ``Counter.make(3)``, ``Settings.volume = 5``.
    """

    if TYPE_CHECKING:
        metadata: Metadata
        _swift: "SwiftSupport"

    def __init__(self, swift: "SwiftSupport", metadata: Metadata) -> None:
        state = self.__dict__
        state["_swift"] = swift
        state["metadata"] = metadata

    @property
    def name(self) -> str:
        """The name of the type, as Swift prints it."""
        return self.metadata.name

    @property
    def functions(self) -> list["SwiftFunction"]:
        """The functions the symbol table has for the type: methods, accessors and initializers."""
        return self._swift.members(self.metadata)

    @property
    @while_stopped("_swift.client")
    def type_kind(self) -> str:
        """class, actor, struct or enum."""
        return self.metadata.kind_name

    @property
    @while_stopped("_swift.client")
    def superclass(self) -> Optional["SwiftNominal"]:
        """The superclass of a class, if it is a Swift class."""
        superclass = self.metadata.superclass
        if superclass is None or not superclass.is_swift_class:
            return None

        return SwiftNominal(self._swift, superclass)

    @property
    @while_stopped("_swift.client")
    def fields(self) -> dict[str, tuple[int, Optional[Metadata]]]:
        """The stored properties a class or a struct declares: name to (offset, metadata of the type)."""
        return stored_properties(self.metadata)

    @property
    @while_stopped("_swift.client")
    def cases(self) -> dict[str, Optional[Metadata]]:
        """The cases of an enum: name to the metadata of the payload, None for a case without one."""
        metadata = self.metadata
        if metadata.descriptor is None or metadata.kind not in (MetadataKind.ENUM, MetadataKind.OPTIONAL):
            return {}

        return {field.name: metadata.field_type(field) for field in metadata.descriptor.fields}

    @property
    def protocols(self) -> list[str]:
        """The protocols the type is declared to conform to, by name."""
        return self._swift.conformances(self.metadata)

    @property
    @while_stopped("_swift.client")
    def vtable(self) -> list[tuple["Method", Optional[str]]]:
        """
        The methods a class adds to its superclass, in vtable order: (Method, name). They are there when
        the symbols are stripped; the name then is None.
        """
        descriptor = self.metadata.descriptor
        methods = descriptor.vtable if descriptor is not None else None

        return [
            (method, self._swift.symbol_name(method.address) if method.address else None) for method in methods or []
        ]

    def iter_supers(self) -> Iterator["SwiftNominal"]:
        """The Swift superclasses of a class, nearest first."""
        superclass = self.superclass
        while superclass is not None:
            yield superclass
            superclass = superclass.superclass

    @property
    def _receiver(self) -> Union[int, Metadata]:
        """
        What an initializer or a static member is called on: the metatype of a class, which the function is
        given, or the metadata of a struct or an enum, which says what its generic arguments are.
        """
        return self.metadata.address if self.metadata.is_class else self.metadata

    def _static_functions(self) -> list["SwiftFunction"]:
        """The functions a static member is looked for in: those of the type, then of its Swift superclasses."""
        functions = list(self.functions)
        for superclass in self.iter_supers():
            functions.extend(superclass.functions)

        return functions

    @while_stopped("_swift.client")
    def __call__(self, /, *args: Any, **labelled: Any) -> Any:
        initializers = [function for function in self.functions if function.signature.kind == "allocator"]
        return SwiftMethodGroup("init", initializers, self._receiver)(*args, **labelled)

    @while_stopped("_swift.client")
    def member(self, name: str) -> Any:
        """
        Get a static property or a static method by name. ``Type['name']`` is the same, and is the only
        way to a member that has the name of an attribute of SwiftNominal, such as ``name`` or ``fields``.

        :return: the value of a property, or the methods of that name as a SwiftMethodGroup
        :raise AttributeError: the type has no static member of that name
        """
        try:
            return lookup_member(self._static_functions(), name, self._receiver, static=True)
        except AttributeError:
            raise AttributeError(f"{self.name} has no static member {name!r}") from None

    @while_stopped("_swift.client")
    def set_member(self, name: str, value: Any) -> None:
        """
        Set a static property, through its setter.

        :raise AttributeError: the type has no static property of that name to set
        """
        if not assign_member(self._static_functions(), name, self._receiver, value, static=True):
            raise AttributeError(f"{self.name} has no settable static member {name!r}")

    @while_stopped("_swift.client")
    def _member_names(self) -> set[str]:
        return member_names(self._static_functions(), static=True)

    @while_stopped("_swift.client")
    def show(self) -> None:
        """Print what the type declares: its stored properties, its cases and its functions."""
        metadata = self.metadata
        superclass = metadata.superclass if metadata.is_class else None
        # Swift does not show the class every class without a superclass has for one.
        inherits = [superclass.name] if superclass is not None and superclass.name not in ROOT_CLASSES else []
        inherits.extend(self.protocols)

        head = f"{self.type_kind} {self.name}"
        if inherits:
            head += f": {', '.join(inherits)}"

        head += " {"
        if not metadata.is_class:
            head += f"  // size {metadata.size}, stride {metadata.stride}, alignment {metadata.alignment}"

        listing = Listing(self, head)
        listing.add_fields(self.fields)
        for name, payload in self.cases.items():
            listing.add(f"case {name}" + (f"({payload.name})" if payload is not None else ""))

        functions = self.functions
        named = {function.address for function in functions}
        for method, name in self.vtable:
            if method.address and method.address not in named:
                scope = "" if method.is_instance else "static "
                listing.add(f"// vtable: {scope}{method.kind} {name or '<no symbol>'}", f"0x{method.address:x}")

        listing.add_functions(functions, static=True)
        print(listing)

    def __repr__(self) -> str:
        return f"<SwiftNominal {self.name}>"
