"""
A Swift value that is not an object: a struct, an enum, a collection, an ``Any``.
"""

import contextlib
import struct
from collections.abc import Generator
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.exceptions import ConvertingFromNSObjectError
from hilda.swift import abi
from hilda.swift.lowering import is_collection, is_wrapped_value, lower
from hilda.swift.members import Listing, MemberAccess, assign_member, lookup_member, member_names, stored_properties
from hilda.swift.metadata import VWT_INITIALIZE_WITH_COPY, Metadata, MetadataKind
from hilda.swift.process import while_stopped
from hilda.swift.symbol import SwiftSymbol

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport
    from hilda.swift.function import SwiftFunction
    from hilda.swift.script import Script
    from hilda.symbol import Symbol

__all__ = ["SwiftValue"]

# Swift._bridgeAnythingToObjectiveC<A>(A) -> Swift.AnyObject
BRIDGE_ANYTHING_TO_OBJC = "$ss27_bridgeAnythingToObjectiveCyyXlxlF"


class SwiftValue(MemberAccess):
    """
    A value of a Swift struct or enum, or of anything else that is not an object and has no Python
    equivalent: an ``Array``, an ``Any``, a value of a generic type.

    Hilda holds the value itself: its bytes are in Python, and nothing is allocated for it in the process.
    That is what a call returns. A value can also be one that is in the process, such as a global or a stored
    property of an object: it then has an ``address``, and reading and setting its members goes there.

    A value of one of the few types that cannot be moved, such as a struct with a ``weak`` reference, is
    both: Hilda holds it, at the address of the block of memory a call returned it in. The block is freed
    once the Python object is gone.

    Stored properties, computed properties and methods are attributes: ``point.x``, ``url.path``,
    ``point.move(dx=1.0)``. A ``mutating`` method changes the value it is called on. A member that has the
    name of an attribute of this class is reached with ``value['name']``.
    """

    # Every public attribute of this class hides the Swift member of the same name, which is then only
    # reached by subscript. So the class has few of them, and what the other modules of the package use
    # of a value has a name that starts with an underscore: _address, _copy, _memory, _python and the
    # methods that make a value.

    if TYPE_CHECKING:
        metadata: Metadata
        _swift: "SwiftSupport"
        _data: Optional[bytearray]
        _address: Optional[int]
        _owner: Optional["SwiftValue"]
        _offset: int
        _owns: bool

    def __init__(
        self,
        swift: "SwiftSupport",
        metadata: Metadata,
        *,
        data: Optional[bytes] = None,
        address: Optional[int] = None,
        owner: Optional["SwiftValue"] = None,
        offset: int = 0,
        owns: bool = False,
    ) -> None:
        """
        A value is made with :meth:`_held`, :meth:`_at` or :meth:`_in_block`, and a part of one with
        :meth:`_part`: each gives the arguments that go together.

        :param metadata: the metadata of the type of the value
        :param data: the bytes of a value Hilda holds
        :param address: where a value of the process is
        :param owner: the value this one is a part of, or what keeps its memory valid
        :param offset: where a part is in a value Hilda holds
        :param owns: whether the value has references of its own to what it refers to, which are released
            once this object is gone. With an address, the address is that of a block of memory which was
            allocated for the value, and which is freed then.
        """
        state = self.__dict__
        state["_swift"] = swift
        state["metadata"] = metadata
        state["_data"] = bytearray(data) if data is not None else None
        state["_address"] = int(address) if address is not None else None
        state["_owner"] = owner
        state["_offset"] = offset
        state["_owns"] = owns

    @classmethod
    def _held(cls, swift: "SwiftSupport", data: bytes, metadata: Metadata, owned: bool = False) -> "SwiftValue":
        """
        A value Hilda holds, given its bytes.

        :param owned: whether the bytes come with references of their own to what the value refers to, as
            those a function returns do. They are released once the Python object is gone.
        """
        return cls(swift, metadata, data=data, owns=owned and not metadata.is_pod)

    @classmethod
    def _at(
        cls, swift: "SwiftSupport", address: int, metadata: Metadata, owner: Optional["SwiftValue"] = None
    ) -> "SwiftValue":
        """
        A value that is in the process, whose members are read and set where it is.

        :param owner: what keeps the memory at the address valid, if it is a value Hilda holds
        """
        return cls(swift, metadata, address=address, owner=owner)

    @classmethod
    def _in_block(cls, swift: "SwiftSupport", address: int, metadata: Metadata) -> "SwiftValue":
        """
        A value Hilda holds in the block of memory it was made in, for a value that cannot be moved, by
        Hilda or by anything else. The block is freed once the Python object is gone.
        """
        return cls(swift, metadata, address=address, owns=True)

    def __del__(self) -> None:
        state = self.__dict__
        if not state.get("_owns"):
            return

        # Releasing runs code in the process, which is not for a destructor to do: the next call does it.
        if state["_address"] is not None:
            state["_swift"]._release_later(state["_address"], state["metadata"])
        elif state["_data"] is not None:
            state["_swift"]._release_later(bytes(state["_data"]), state["metadata"])

    # Where the value is

    @property
    def address(self) -> Optional["Symbol"]:
        """Where the value is in the process, as a Symbol; None for a value Hilda holds."""
        return self._swift.client.symbol(self._address) if self._address is not None else None

    @property
    def type_name(self) -> str:
        """The name of the type of the value, as Swift prints it."""
        return self.metadata.name

    def _root(self) -> tuple["SwiftValue", int]:
        """The value Hilda holds that this one is a part of, and the offset in it."""
        value, offset = self, 0
        while value._data is None:
            offset += value._offset
            value = value._owner

        return value, offset

    @while_stopped("_swift.client")
    def peek(self) -> bytes:
        """The bytes of the value."""
        size = self.metadata.size
        if self._address is not None:
            return self._swift.client.peek(self._address, size)

        root, offset = self._root()
        return bytes(root._data[offset : offset + size])

    @contextlib.contextmanager
    def _memory(self, write_back: bool = False) -> Generator[int, None, None]:
        """
        The address of the value for as long as it takes to read it or to write to it there: where it is, or
        a copy that is put in the process for a value Hilda holds.

        :param write_back: whether what is left of the copy becomes the value Hilda holds
        """
        if self._address is not None:
            yield self._address
            return

        root, offset = self._root()
        with self._swift._scratch(bytes(root._data)) as block:
            yield block + offset
            if write_back:
                root._data[:] = self._swift.client.peek(block, len(root._data))

    def _source(self) -> Union[bytes, int]:
        """Where the value is read from: its address if it is in the process, or else its bytes."""
        return self._address if self._address is not None else self.peek()

    def _place(self, script: "Script") -> Union[int, str]:
        """Where a script reads the value from: its address, or a buffer of the script that holds its bytes."""
        return self._address if self._address is not None else script.buffer(self.peek())

    def _assign(self, data: bytes) -> None:
        """Replace the bytes of a value Hilda holds, or of a part of one, by what a call left of its copy."""
        root, offset = self._root()
        root._data[offset : offset + len(data)] = data

    def _part(self, offset: int, metadata: Metadata) -> "SwiftValue":
        """A value inside this one: a stored property, the payload of an optional, an element of a tuple."""
        if self._address is not None:
            return SwiftValue._at(self._swift, self._address + offset, metadata, owner=self)

        return SwiftValue(self._swift, metadata, owner=self, offset=offset)

    def _copy(self) -> bytes:
        """The bytes of a copy that has references of its own, for a callee that consumes what it is given."""
        metadata = self.metadata
        if metadata.is_pod:
            return self.peek()

        script = self._swift._script()
        self._copy_in(script, read_back=True)
        _, (copied,) = script.run()

        return copied[: metadata.size]

    def _copy_in(self, script: "Script", read_back: bool = False) -> str:
        """
        Have a script make a copy that has references of its own, in a buffer of the script, for what the
        script calls next to consume. It gives a pointer to the copy.

        :param read_back: whether the script gives the bytes of the copy
        """
        metadata = self.metadata
        if metadata.is_pod:
            return script.buffer(self.peek(), read_back)

        destination = script.buffer(bytes(metadata.stride), read_back)
        copy = metadata.value_witness(VWT_INITIALIZE_WITH_COPY)
        script.do(f"{script.call(copy, destination, self._place(script), metadata.address)};")
        return destination

    # Python

    def _python(self) -> Any:
        """
        The Python equivalent of the value if its type has one, and the value itself otherwise. The value
        keeps what it refers to: nothing is released.
        """
        swift = self._swift
        metadata = self.metadata
        kind = metadata.kind
        type_ = lower(swift, metadata)

        if kind == MetadataKind.OPTIONAL and not isinstance(type_, abi.Optional):
            # The payload is at the start of the optional.
            return None if self.case == "none" else self._part(0, metadata.generic_argument(0))._python()

        if kind == MetadataKind.TUPLE:
            return tuple(self._part(offset, element)._python() for element, offset in metadata.tuple_elements)

        if is_wrapped_value(type_):
            return self

        scalars = type_.unpack_scalars(self.peek())
        value = swift.wrap(type_.lift(swift, scalars, borrowed=True), metadata)
        if isinstance(value, SwiftSymbol) and self._address is None:
            # The object is only sure to be there for as long as the value that refers to it is.
            value._swift_owner = self._root()[0]

        return value

    @while_stopped("_swift.client")
    def py(self) -> Any:
        """
        Convert the value to Python.

        A value of a type that has an Objective-C counterpart is converted through it, nested as it comes:
        an ``Array`` to a list, a ``Dictionary`` to a dict, a ``Date`` to a datetime, a ``Data`` to bytes.
        The stored properties of such a type are how it is made, and not what it means.

        Of the other types, a struct becomes a dict of its stored properties, and an enum the name of its
        case.

        :raise TypeError: the value has no Python equivalent: its type has no Objective-C counterpart, or
            one Hilda does not convert, and it is neither a struct whose stored properties can be read nor
            an enum
        """
        swift = self._swift
        metadata = self.metadata

        # A collection is known to have a counterpart: the runtime is not asked.
        if is_collection(metadata) or swift.is_bridged(metadata):
            script = swift._script()
            script.word(script.call(BRIDGE_ANYTHING_TO_OBJC, self._place(script), metadata.address))
            (bridged,), _ = script.run()

            try:
                return self._from_objc(swift.client.symbol(bridged))
            finally:
                # The bridge returned the object with a reference for its caller.
                swift.client.symbols.swift_unknownObjectRelease(bridged)

        properties = self.fields
        if any(type_ is not None for _, type_ in properties.values()):
            found: dict[Any, Any] = {}
            for name, (offset, type_) in properties.items():
                if type_ is not None:
                    value = self._part(offset, type_)._python()
                    found[name] = value.py() if isinstance(value, SwiftValue) else value

            return found

        if metadata.kind == MetadataKind.ENUM:
            return self.case

        raise TypeError(f"{self.type_name} has no Python equivalent")

    def _from_objc(self, bridged: "Symbol") -> Any:
        """Convert what the value bridges to in Objective-C to Python."""
        swift = self._swift
        metadata = self.metadata
        collection = metadata.descriptor.qualified_name if is_collection(metadata) else None
        element: Optional[Metadata] = None
        if collection is not None:
            # What it holds: the values, for a Dictionary, which come after the keys.
            element = metadata.generic_argument(1 if collection == "Swift.Dictionary" else 0)

        if element is None or not swift.holds_object(element):
            try:
                return swift.client.decode_cf(bridged)
            except ConvertingFromNSObjectError:
                counterpart: str = swift.client.symbols.object_getClassName(bridged).peek_str()
                raise TypeError(
                    f"{self.type_name} has no Python equivalent: in Objective-C it is a {counterpart}"
                ) from None

        # A collection of instances of Swift classes: Objective-C has no value to give for them. Their
        # pointers are copied to a block in one evaluation, however many there are.
        client = swift.client
        script = swift._script()
        count = script.variable(script.message(int(bridged), "count"))

        if collection == "Swift.Dictionary":
            # The keys, then the values. The keys also as an array, to convert them all at once.
            block = script.variable(script.call("malloc", f"{count} * 16 + 8"))
            script.do(f"{script.call('CFDictionaryGetKeysAndValues', int(bridged), block, f'{block} + {count} * 8')};")
            allocated = script.message(script.call("objc_getClass", '"NSArray"'), "alloc")
            script.word(script.message(allocated, "initWithObjects:count:", block, count))
        else:
            items = script.message(int(bridged), "allObjects") if collection == "Swift.Set" else int(bridged)
            block = script.variable(script.call("malloc", f"{count} * 8 + 8"))
            script.do(f"{script.call('CFArrayGetValues', items, 0, count, block)};")
            script.word(0)

        script.word(count)
        script.word(block)
        (keys, count, block), _ = script.run()

        try:
            words = struct.unpack(f"<{count * (2 if keys else 1)}Q", client.peek(block, count * (16 if keys else 8)))
            objects = [self._object(pointer, element) for pointer in words[-count:]] if count else []
            return dict(zip(client.decode_cf(keys), objects)) if keys else objects
        finally:
            script = swift._script()
            script.do(f"{script.call('free', block)};")
            if keys:
                script.do(f"{script.message(keys, 'release')};")

            script.run()

    def _object(self, pointer: int, metadata: Metadata) -> Any:
        """The wrapper of an object a collection holds, which keeps the collection."""
        wrapper = self._swift.wrap(pointer, metadata)
        if wrapper is not None:
            wrapper._swift_owner = self
        return wrapper

    @property
    @while_stopped("_swift.client")
    def case(self) -> Optional[str]:
        """The name of the case an enum value holds; ``some`` or ``none`` for an Optional. None if not an enum."""
        if self.metadata.kind not in (MetadataKind.ENUM, MetadataKind.OPTIONAL):
            return None

        # A value Hilda holds is given as its bytes, which go in the call itself.
        return self._swift.enum_case(self._address if self._address is not None else self.peek(), self.metadata)

    # Members

    @property
    @while_stopped("_swift.client")
    def fields(self) -> dict[str, tuple[int, Optional[Metadata]]]:
        """The stored properties of a struct: name to (offset, metadata of the type)."""
        metadata = self.metadata
        return stored_properties(metadata) if metadata.kind == MetadataKind.STRUCT else {}

    @property
    def functions(self) -> list["SwiftFunction"]:
        """The functions the symbol table has for the type of the value."""
        return self._swift.members(self.metadata)

    def _readable_fields(self) -> list[str]:
        """
        The stored properties :meth:`member` gives. One whose type cannot be read is given by its address,
        which a value Hilda holds does not have.
        """
        located = self._address is not None
        return [name for name, (_, type_) in self.fields.items() if type_ is not None or located]

    @while_stopped("_swift.client")
    def member(self, name: str) -> Any:
        """
        Get a stored property, a computed property or a method by name. ``value['name']`` is the same, and
        is the only way to a member that has the name of an attribute of SwiftValue, such as ``address`` or
        ``fields``.

        :return: the value of a property, or the methods of that name as a SwiftMethodGroup. A stored
            property whose type cannot be read is given as the Symbol of where it is.
        :raise AttributeError: the value has no member of that name, or the member is a stored property
            whose type cannot be read, in a value Hilda holds
        """
        fields = self.fields
        if name in fields:
            offset, type_ = fields[name]
            if type_ is not None:
                return self._part(offset, type_)._python()

            if self._address is None:
                raise AttributeError(f"the type of {self.type_name}.{name} is unknown, and Hilda holds the value")

            return self._swift.client.symbol(self._address + offset)

        try:
            return lookup_member(self.functions, name, self)
        except AttributeError:
            raise AttributeError(f"{self.type_name} has no member {name!r}") from None

    @while_stopped("_swift.client")
    def set_member(self, name: str, value: Any) -> None:
        """
        Set a property: through its setter if the symbol table has it, in the value otherwise.

        :raise AttributeError: the value has no property of that name to set
        """
        if assign_member(self.functions, name, self, value):
            return

        offset, type_ = self.fields.get(name, (0, None))
        if type_ is None:
            raise AttributeError(f"{self.type_name} has no settable member {name!r}")

        with self._memory(write_back=True) as address:
            self._swift.write(address + offset, type_, value)

    @while_stopped("_swift.client")
    def _member_names(self) -> set[str]:
        # A stored property comes before a computed one of the same name, also when it cannot be given.
        return set(self._readable_fields()) | (member_names(self.functions) - set(self.fields))

    @while_stopped("_swift.client")
    def show(self) -> None:
        """Print the stored properties with their values, the case of an enum, and the functions of the type."""
        fields = self.fields
        listing = Listing(self, f"{self.metadata.kind_name} {self.type_name} {{  // {self._where('held by Hilda')}")
        if fields:
            with self._memory() as address:
                listing.add_fields(fields, address, self._readable_fields())

        case = self.case
        if case is not None:
            listing.add(f"case {case}")

        listing.add_functions(self.functions)
        print(listing)

    def __int__(self) -> int:
        if self._address is None:
            raise TypeError(f"Hilda holds this {self.type_name}: it has no address")
        return self._address

    def _where(self, held: str) -> str:
        """
        Where the value is, for a description: held, at an address of the process, or both for a value
        Hilda holds in a block of memory.

        :param held: how to say that Hilda holds the value
        """
        if self._address is None:
            return held

        return f"{held} at 0x{self._address:x}" if self._owns else f"at 0x{self._address:x}"

    def __repr__(self) -> str:
        return f"<SwiftValue {self.type_name} {self._where('held')}>"

    @while_stopped("_swift.client")
    def __str__(self) -> str:
        """What ``print`` shows for the value in Swift."""
        return self._swift._describe(self)
