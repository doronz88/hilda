"""
An instance of a Swift class as a Python object, the way ``ObjectiveCSymbol`` is one of an Objective-C class.

The stored properties come from the metadata of the class. The methods come from the symbol table: metadata
does not name them, so a method whose symbol was stripped cannot be called by name.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.swift.members import Listing, MemberAccess, assign_member, lookup_member, member_names, stored_properties
from hilda.swift.metadata import Metadata
from hilda.swift.process import while_stopped
from hilda.symbol import Symbol

if TYPE_CHECKING:
    from hilda.hilda_client import HildaClient
    from hilda.swift.function import SwiftFunction

__all__ = ["SwiftSymbol"]


class SwiftSymbol(MemberAccess, Symbol):
    """
    An instance of a Swift class.

    Stored properties, computed properties and methods are attributes: ``counter.count``,
    ``counter.greet('me')``, ``counter.count = 5``. Labels are keywords: ``pair.total(plus=3)``. A static
    member is a member of the type, and is reached through it: ``p.swift['MyApp.Counter'].make(3)``.
    """

    if TYPE_CHECKING:
        _client: "HildaClient"
        _swift_cache: dict[str, Any]

    @classmethod
    def create(cls, value: int, client: "HildaClient") -> "SwiftSymbol":
        """
        :param value: address of the instance
        :param hilda.hilda_client.HildaClient client: Hilda client
        """
        symbol = super().create(value, client)
        symbol._swift_cache = {}
        return symbol

    def _cached(self, key: str, make: Callable[[], Any]) -> Any:
        cache = self._swift_cache
        if key not in cache:
            cache[key] = make()

        return cache[key]

    @property
    @while_stopped("_client")
    def metadata(self) -> Metadata:
        """The metadata of the class of the instance."""
        swift = self._client.swift
        return self._cached("metadata", lambda: Metadata(swift, swift.dynamic_type(self)))

    @property
    def type_name(self) -> str:
        """The name of the class of the instance, as Swift prints it."""
        return self.metadata.name

    @property
    @while_stopped("_client")
    def classes(self) -> list[Metadata]:
        """The class of the instance and its Swift superclasses, the class itself first."""

        def make() -> list[Metadata]:
            classes: list[Metadata] = []
            metadata = self.metadata

            while metadata is not None and metadata.is_swift_class and metadata.descriptor is not None:
                classes.append(metadata)
                metadata = metadata.superclass

            return classes

        return self._cached("classes", make)

    @property
    @while_stopped("_client")
    def fields(self) -> dict[str, tuple[int, Optional[Metadata]]]:
        """The stored properties, inherited ones first: name to (offset, metadata of the type)."""

        def make() -> dict[str, tuple[int, Optional[Metadata]]]:
            fields: dict[str, tuple[int, Optional[Metadata]]] = {}
            for metadata in reversed(self.classes):
                fields.update(stored_properties(metadata))

            return fields

        return self._cached("fields", make)

    @property
    def functions(self) -> list["SwiftFunction"]:
        """The functions the symbol table has for the class and its superclasses, those of the class first."""
        swift = self._client.swift
        return [function for metadata in self.classes for function in swift.members(metadata)]

    def reload(self) -> None:
        """Forget what was read about the class of the instance."""
        self._swift_cache.clear()

    @while_stopped("_client")
    def show(self) -> None:
        """Print the stored properties with their values, and the functions of the class and of its superclasses."""
        fields = self.fields
        listing = Listing(self, f"{' : '.join(metadata.name for metadata in self.classes)} {{")
        listing.add_fields(fields, int(self), fields)
        listing.add_functions(self.functions)
        print(listing)

    @while_stopped("_client")
    def member(self, name: str) -> Any:
        """
        Get a stored property, a computed property or a method by name. ``obj['name']`` is the same, and is
        the only way to a member that has the name of an attribute of Symbol, such as ``name``, ``id`` or
        ``read``: the attribute is what ``obj.name`` gives and sets.

        :return: the value of a property, or the methods of that name as a SwiftMethodGroup. A stored
            property whose type cannot be read is given as the Symbol of where it is.
        :raise AttributeError: the instance has no member of that name
        """
        fields = self.fields
        if name in fields:
            offset, type_ = fields[name]
            if type_ is None:
                return self._client.symbol(self + offset)

            return self._client.swift.read(self + offset, type_)

        try:
            return lookup_member(self.functions, name, self)
        except AttributeError:
            raise AttributeError(f"{self.type_name} has no member {name!r}") from None

    @while_stopped("_client")
    def set_member(self, name: str, value: Any) -> None:
        """
        Set a property: through its setter if the symbol table has it, in memory otherwise.

        :raise AttributeError: the instance has no property of that name to set
        """
        if assign_member(self.functions, name, self, value):
            return

        offset, type_ = self.fields.get(name, (0, None))
        if type_ is None:
            raise AttributeError(f"{self.type_name} has no settable member {name!r}")

        self._client.swift.write(self + offset, type_, value)

    @while_stopped("_client")
    def _member_names(self) -> set[str]:
        return set(self.fields) | member_names(self.functions)

    def __setattr__(self, name: str, value: Any) -> None:
        if "_swift_cache" in self.__dict__:
            super().__setattr__(name, value)
        else:
            # The instance is still being made: these are the attributes every Symbol has.
            Symbol.__setattr__(self, name, value)

    def __getitem__(self, item: Union[str, int]) -> Any:
        # A number is an index into the memory at the address, as it is for any Symbol.
        if isinstance(item, str):
            return self.member(item)

        return Symbol.__getitem__(self, item)

    def __setitem__(self, item: Union[str, int], value: Any) -> None:
        if isinstance(item, str):
            self.set_member(item, value)
        else:
            Symbol.__setitem__(self, item, value)

    def __repr__(self) -> str:
        return f"<SwiftSymbol 0x{int(self):x} {self.type_name}>"
