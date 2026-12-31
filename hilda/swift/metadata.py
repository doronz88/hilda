"""
Read Swift type metadata out of the debugged process.

Nearly everything here is memory reads. Two things are asked of the runtime instead: the name of a type, and
the type of a field, which reflection metadata gives as a mangled name. The layouts are those of 64-bit Apple
platforms, described in ``docs/swift-abi/metadata.md``.
"""

import struct
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from hilda.hilda_client import HildaClient
    from hilda.swift.client import SwiftSupport

__all__ = [
    "CONTEXT_CLASS",
    "CONTEXT_ENUM",
    "CONTEXT_MODULE",
    "CONTEXT_STRUCT",
    "VWT_DESTROY",
    "VWT_GET_ENUM_TAG",
    "VWT_GET_ENUM_TAG_SINGLE_PAYLOAD",
    "VWT_INITIALIZE_WITH_COPY",
    "Conformance",
    "ContextDescriptor",
    "Field",
    "Metadata",
    "MetadataKind",
    "Method",
    "conformances",
    "records",
]


class MetadataKind:
    """Values of the kind word of type metadata. Anything above ``LAST_ENUMERATED`` is an isa: a class."""

    CLASS = 0
    STRUCT = 0x200
    ENUM = 0x201
    OPTIONAL = 0x202
    FOREIGN_CLASS = 0x203
    FOREIGN_REFERENCE_TYPE = 0x204
    OPAQUE = 0x300
    TUPLE = 0x301
    FUNCTION = 0x302
    EXISTENTIAL = 0x303
    METATYPE = 0x304
    OBJC_CLASS_WRAPPER = 0x305
    EXISTENTIAL_METATYPE = 0x306
    EXTENDED_EXISTENTIAL = 0x307
    LAST_ENUMERATED = 0x7FF


# Context descriptor kinds (low five bits of the flags).
CONTEXT_MODULE = 0
CONTEXT_EXTENSION = 1
CONTEXT_ANONYMOUS = 2
CONTEXT_PROTOCOL = 3
CONTEXT_CLASS = 16
CONTEXT_STRUCT = 17
CONTEXT_ENUM = 18
CONTEXT_IS_GENERIC = 0x80
CONTEXT_KIND_NAMES: dict[int, str] = {
    CONTEXT_CLASS: "class",
    CONTEXT_STRUCT: "struct",
    CONTEXT_ENUM: "enum",
    CONTEXT_PROTOCOL: "protocol",
}
# Flags of the descriptor of a type, above the 16 bits every context has.
TYPE_METADATA_INITIALIZATION_MASK = 0x0003_0000
TYPE_SINGLETON_METADATA_INITIALIZATION = 0x0001_0000
TYPE_FOREIGN_METADATA_INITIALIZATION = 0x0002_0000
CLASS_IS_ACTOR = 0x0080_0000
CLASS_HAS_RESILIENT_SUPERCLASS = 0x2000_0000
CLASS_HAS_VTABLE = 0x8000_0000
# Flags of a generic context that put more than parameters and requirements after its header.
GENERIC_HAS_MORE_MASK = 0x7

# Flags of a method of a class.
METHOD_KINDS: tuple[str, ...] = ("method", "init", "getter", "setter", "modify", "read")
METHOD_KIND_MASK = 0x0F
METHOD_IS_INSTANCE = 0x10
METHOD_IS_DYNAMIC = 0x20
METHOD_IS_ASYNC = 0x40

# How the record of a conformance refers to the conforming type.
CONFORMANCE_TYPE_KIND_SHIFT = 3
CONFORMANCE_TYPE_KIND_MASK = 0x7
CONFORMANCE_DIRECT_TYPE_DESCRIPTOR = 0
CONFORMANCE_INDIRECT_TYPE_DESCRIPTOR = 1
CONFORMANCE_RECORD_SIZE = 16

# Value witness table.
VWT_DESTROY = 0x08
VWT_INITIALIZE_WITH_COPY = 0x10
VWT_GET_ENUM_TAG_SINGLE_PAYLOAD = 0x30
VWT_SIZE = 0x40
VWT_STRIDE = 0x48
VWT_FLAGS = 0x50
# Only in the table of an enum.
VWT_GET_ENUM_TAG = 0x58
VWT_ALIGNMENT_MASK = 0xFF
VWT_IS_NON_POD = 0x0001_0000
VWT_IS_NON_BITWISE_TAKABLE = 0x0010_0000

# Existential type flags.
EXISTENTIAL_WITNESS_TABLES_MASK = 0x00FF_FFFF
EXISTENTIAL_SPECIAL_PROTOCOL_MASK = 0x3F00_0000
EXISTENTIAL_SPECIAL_PROTOCOL_ERROR = 0x0100_0000
EXISTENTIAL_HAS_SUPERCLASS = 0x4000_0000
EXISTENTIAL_NOT_CLASS_CONSTRAINED = 0x8000_0000

# The Swift bits of the data pointer of a class.
CLASS_IS_SWIFT_MASK = 3

FIELD_RECORD_SIZE = 12
GENERIC_REQUIREMENT_SIZE = 12
METHOD_DESCRIPTOR_SIZE = 8


@dataclass(frozen=True)
class Field:
    """A stored property, or an enum case."""

    name: str
    #: Address and length of the mangled name of its type, which may hold symbolic references. 0 for none.
    type_name: int
    type_name_length: int
    is_var: bool
    is_indirect_case: bool


@dataclass(frozen=True)
class Method:
    """An entry of the vtable of a class. The descriptor does not name it; the symbol table may."""

    #: method, init, getter, setter, modify or read
    kind: str
    is_instance: bool
    is_dynamic: bool
    is_async: bool
    #: The implementation of this class; 0 if it has none. For an async method, its async function pointer.
    address: int


class _Reader:
    def __init__(self, swift: "SwiftSupport", address: int) -> None:
        self.swift = swift
        self.client: HildaClient = swift.client
        self.address = int(address)

    def _read(self, offset: int, fmt: str) -> int:
        return struct.unpack("<" + fmt, self.client.peek(self.address + offset, struct.calcsize("<" + fmt)))[0]

    def _pointer(self, offset: int) -> int:
        return self.swift.strip(self._read(offset, "Q"))

    def _relative(self, offset: int) -> int:
        """Resolve a relative direct pointer; 0 if it is null."""
        value = self._read(offset, "i")
        return self.address + offset + value if value else 0

    def _relative_indirectable(self, offset: int) -> int:
        """Resolve a relative pointer whose low bit says the target is the address of the pointer."""
        value = self._read(offset, "i")
        if value == 0:
            return 0

        target = self.address + offset + (value & ~1)
        if value & 1:
            return self.swift.strip(struct.unpack("<Q", self.client.peek(target, 8))[0])

        return target

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.address == self.address

    def __hash__(self) -> int:
        return hash((type(self), self.address))


class ContextDescriptor(_Reader):
    """A context descriptor: a module, an extension, or a nominal type."""

    @cached_property
    def flags(self) -> int:
        return self._read(0, "I")

    @property
    def kind(self) -> int:
        return self.flags & 0x1F

    @property
    def is_type(self) -> bool:
        return self.kind >= CONTEXT_CLASS

    @property
    def is_generic(self) -> bool:
        return bool(self.flags & CONTEXT_IS_GENERIC)

    @property
    def kind_name(self) -> str:
        """class, struct, enum or protocol; actor for a class that is one."""
        if self.kind == CONTEXT_CLASS and self.flags & CLASS_IS_ACTOR:
            return "actor"

        return CONTEXT_KIND_NAMES.get(self.kind, "context")

    @cached_property
    def parent(self) -> Optional["ContextDescriptor"]:
        parent = self._relative_indirectable(4)
        return ContextDescriptor(self.swift, parent) if parent else None

    @cached_property
    def name(self) -> str:
        """The unqualified name of a module, a protocol or a type."""
        if self.kind in (CONTEXT_EXTENSION, CONTEXT_ANONYMOUS):
            return ""

        return self.client.peek_str(self._relative(8))

    @cached_property
    def module(self) -> str:
        """The name of the module the context is in."""
        context = self
        while context is not None and context.kind != CONTEXT_MODULE:
            context = context.parent

        return context.name if context is not None else ""

    @cached_property
    def qualified_name(self) -> str:
        """``Module.Outer.Name``."""
        names: list[str] = []
        context = self

        while context is not None:
            if context.name:
                names.append(context.name)
            context = context.parent

        return ".".join(reversed(names))

    @cached_property
    def access_function(self) -> int:
        """The address of the function that returns the metadata of a type that is not generic; 0 for none."""
        return self._relative(0x0C)

    @property
    def _layout(self) -> tuple[int, int, int]:
        """Offsets of (number of fields, field offset vector offset, end of the fixed part)."""
        if self.kind == CONTEXT_CLASS:
            return 0x24, 0x28, 0x2C

        return 0x14, 0x18, 0x1C

    @cached_property
    def field_offset_vector_offset(self) -> int:
        """Where the field offsets are in the metadata, in words; 0 for none. Structs and classes only."""
        return self._read(self._layout[1], "I")

    @cached_property
    def generic_key_arguments(self) -> int:
        """How many words the generic arguments of the type take in its metadata: metadata, then witness tables."""
        if not self.is_generic:
            return 0

        # TypeGenericContextDescriptorHeader: two relative pointers, then {params, requirements, key arguments, flags}.
        return self._read(self._layout[2] + 8 + 4, "H")

    @cached_property
    def fields(self) -> list[Field]:
        """The stored properties of a struct or class in declaration order; the cases of an enum, payload cases first."""
        descriptor = self._relative(0x10)
        if not descriptor:
            return []

        header = self.client.peek(descriptor, 16)
        record_size, count = struct.unpack_from("<HI", header, 10)
        if record_size != FIELD_RECORD_SIZE:
            return []

        records = self.client.peek(descriptor + 16, count * FIELD_RECORD_SIZE)
        fields: list[Field] = []

        for index in range(count):
            base = descriptor + 16 + index * FIELD_RECORD_SIZE
            flags, type_offset, name_offset = struct.unpack_from("<Iii", records, index * FIELD_RECORD_SIZE)
            type_name = base + 4 + type_offset if type_offset else 0

            fields.append(
                Field(
                    name=self.client.peek_str(base + 8 + name_offset) if name_offset else "",
                    type_name=type_name,
                    type_name_length=self._mangled_name_length(type_name) if type_name else 0,
                    is_var=bool(flags & 2),
                    is_indirect_case=bool(flags & 1),
                )
            )

        return fields

    @cached_property
    def vtable(self) -> Optional[list[Method]]:
        """
        The methods a class adds to its superclass, in vtable order: what it overrides is not here. None if
        the descriptor has more after its generic signature than this reads.
        """
        if self.kind != CONTEXT_CLASS or not self.flags & CLASS_HAS_VTABLE:
            return []

        offset = self._layout[2]
        if self.is_generic:
            # Two relative pointers, {parameters, requirements, key arguments, flags}, then one byte for each
            # parameter, padded to four, and the requirements.
            parameters, requirements, _, flags = struct.unpack("<4H", self.client.peek(self.address + offset + 8, 8))
            if flags & GENERIC_HAS_MORE_MASK:
                return None

            offset += 16 + ((parameters + 3) & ~3) + requirements * GENERIC_REQUIREMENT_SIZE

        if self.flags & CLASS_HAS_RESILIENT_SUPERCLASS:
            offset += 4

        initialization = self.flags & TYPE_METADATA_INITIALIZATION_MASK
        if initialization == TYPE_FOREIGN_METADATA_INITIALIZATION:
            offset += 4
        elif initialization == TYPE_SINGLETON_METADATA_INITIALIZATION:
            offset += 12

        count = self._read(offset + 4, "I")
        offset += 8
        data = self.client.peek(self.address + offset, count * METHOD_DESCRIPTOR_SIZE)
        methods: list[Method] = []

        for index in range(count):
            flags, implementation = struct.unpack_from("<Ii", data, index * METHOD_DESCRIPTOR_SIZE)
            kind = flags & METHOD_KIND_MASK
            where = self.address + offset + index * METHOD_DESCRIPTOR_SIZE + 4

            methods.append(
                Method(
                    kind=METHOD_KINDS[kind] if kind < len(METHOD_KINDS) else f"kind{kind}",
                    is_instance=bool(flags & METHOD_IS_INSTANCE),
                    is_dynamic=bool(flags & METHOD_IS_DYNAMIC),
                    is_async=bool(flags & METHOD_IS_ASYNC),
                    address=where + implementation if implementation else 0,
                )
            )

        return methods

    def _mangled_name_length(self, address: int) -> int:
        """The length of a mangled name. Symbolic references embed raw bytes, so a zero inside one does not end it."""
        data = b""
        length = 0

        while True:
            if length >= len(data):
                data += self.client.peek(address + len(data), 64)

            byte = data[length]
            if byte == 0:
                return length

            if 0x01 <= byte <= 0x17:
                length += 5
            elif 0x18 <= byte <= 0x1F:
                length += 9
            else:
                length += 1

    def __repr__(self) -> str:
        return f"<ContextDescriptor {self.qualified_name} 0x{self.address:x}>"


class Metadata(_Reader):
    """Type metadata."""

    @cached_property
    def kind(self) -> int:
        kind = self._read(0, "Q")
        return MetadataKind.CLASS if kind > MetadataKind.LAST_ENUMERATED else kind

    @property
    def is_class(self) -> bool:
        return self.kind == MetadataKind.CLASS

    @cached_property
    def is_swift_class(self) -> bool:
        """Whether a class is a Swift one, with a descriptor and Swift fields, and not a plain Objective-C class."""
        return self.is_class and bool(self._read(0x20, "Q") & CLASS_IS_SWIFT_MASK)

    @property
    def kind_name(self) -> str:
        """class, actor, struct or enum for a type that has a descriptor; ``type`` for any other."""
        descriptor = self.descriptor
        return descriptor.kind_name if descriptor is not None else "type"

    @cached_property
    def _value_witnesses(self) -> bytes:
        """The words of the value witness table that follow its functions: size, stride and flags."""
        return self.client.peek(self._pointer(-8) + VWT_SIZE, VWT_FLAGS + 8 - VWT_SIZE)

    def value_witness(self, offset: int) -> int:
        """The address of a function of the value witness table, by its offset in the table."""
        table = self._pointer(-8)
        return self.swift.strip(struct.unpack("<Q", self.client.peek(table + offset, 8))[0])

    @property
    def size(self) -> int:
        return struct.unpack_from("<Q", self._value_witnesses, 0)[0]

    @property
    def stride(self) -> int:
        return struct.unpack_from("<Q", self._value_witnesses, VWT_STRIDE - VWT_SIZE)[0]

    @property
    def value_flags(self) -> int:
        return struct.unpack_from("<I", self._value_witnesses, VWT_FLAGS - VWT_SIZE)[0]

    @property
    def alignment(self) -> int:
        return (self.value_flags & VWT_ALIGNMENT_MASK) + 1

    @property
    def is_bitwise_takable(self) -> bool:
        return not self.value_flags & VWT_IS_NON_BITWISE_TAKABLE

    @property
    def is_pod(self) -> bool:
        return not self.value_flags & VWT_IS_NON_POD

    @cached_property
    def descriptor(self) -> Optional[ContextDescriptor]:
        """The descriptor of a struct, an enum or a Swift class."""
        if self.kind in (MetadataKind.STRUCT, MetadataKind.ENUM, MetadataKind.OPTIONAL):
            address = self._pointer(8)
        elif self.is_swift_class:
            address = self._pointer(0x40)
        else:
            return None

        return ContextDescriptor(self.swift, address) if address else None

    @cached_property
    def superclass(self) -> Optional["Metadata"]:
        if not self.is_class:
            return None

        address = self._pointer(8)
        return Metadata(self.swift, address) if address else None

    @property
    def _class_members_offset(self) -> int:
        """Words to add to the offsets the descriptor of a class gives, when its superclass is resilient."""
        descriptor = self.descriptor
        if not descriptor.flags & CLASS_HAS_RESILIENT_SUPERCLASS:
            return 0

        bounds = descriptor._relative(0x18)
        return struct.unpack("<q", self.client.peek(bounds, 8))[0] // 8

    @property
    def generic_arguments(self) -> int:
        """Address of the generic arguments: metadata of each parameter, then witness tables."""
        if self.is_class:
            # They are the first of the members the class adds to its superclass.
            descriptor = self.descriptor
            if descriptor.flags & CLASS_HAS_RESILIENT_SUPERCLASS:
                return self.address + 8 * self._class_members_offset

            positive, members = struct.unpack("<II", self.client.peek(descriptor.address + 0x1C, 8))
            return self.address + 8 * (positive - members)

        return self.address + 0x10

    def generic_argument(self, index: int) -> "Metadata":
        """The metadata bound to a generic parameter of the type."""
        return Metadata(
            self.swift, self.swift.strip(self._read(self.generic_arguments - self.address + 8 * index, "Q"))
        )

    @cached_property
    def field_offsets(self) -> list[int]:
        """The offset of each stored property of a struct or of a Swift class, in the order of the descriptor."""
        descriptor = self.descriptor
        count = len(descriptor.fields)
        vector = descriptor.field_offset_vector_offset
        if not count or not vector:
            return []

        if self.is_class:
            address = self.address + 8 * (vector + self._class_members_offset)
            return list(struct.unpack(f"<{count}Q", self.client.peek(address, 8 * count)))

        return list(struct.unpack(f"<{count}I", self.client.peek(self.address + 8 * vector, 4 * count)))

    def field_type(self, field: Field) -> Optional["Metadata"]:
        """The metadata of the type of a field, with the generic parameters of this type substituted."""
        if not field.type_name:
            return None

        return self.swift.type_by_mangled_name(
            field.type_name, field.type_name_length, self.descriptor.address, self.generic_arguments
        )

    @cached_property
    def tuple_elements(self) -> list[tuple["Metadata", int]]:
        """(metadata, offset) of each element of a tuple."""
        count = self._read(8, "Q")
        data = self.client.peek(self.address + 0x18, 16 * count)

        return [
            (Metadata(self.swift, self.swift.strip(element)), offset)
            for element, offset in struct.iter_unpack("<QQ", data)
        ]

    @property
    def existential_flags(self) -> int:
        return self._read(8, "I")

    @property
    def existential_witness_tables(self) -> int:
        """How many witness tables a value of a protocol type carries: one for each protocol that has one."""
        return self.existential_flags & EXISTENTIAL_WITNESS_TABLES_MASK

    @property
    def is_error_existential(self) -> bool:
        """Whether a protocol type is ``Error``, whose values are one pointer to a box."""
        return self.existential_flags & EXISTENTIAL_SPECIAL_PROTOCOL_MASK == EXISTENTIAL_SPECIAL_PROTOCOL_ERROR

    @property
    def is_class_existential(self) -> bool:
        """Whether the type is a protocol type that only classes conform to, ``AnyObject`` included."""
        if self.kind != MetadataKind.EXISTENTIAL or self.is_error_existential:
            return False

        return not self.existential_flags & EXISTENTIAL_NOT_CLASS_CONSTRAINED

    @cached_property
    def existential_protocols(self) -> list[int]:
        """Addresses of the protocol descriptors of an existential type; the low bit marks an Objective-C protocol."""
        flags, count = struct.unpack("<II", self.client.peek(self.address + 8, 8))
        offset = 0x18 if flags & EXISTENTIAL_HAS_SUPERCLASS else 0x10
        return list(struct.unpack(f"<{count}Q", self.client.peek(self.address + offset, 8 * count)))

    @cached_property
    def name(self) -> str:
        """The name of the type, as Swift prints it."""
        return self.swift.type_name(self.address)

    def __repr__(self) -> str:
        return f"<Metadata {self.name} 0x{self.address:x}>"


def records(swift: "SwiftSupport", address: int, size: int) -> list[ContextDescriptor]:
    """
    Read a section of relative pointers to descriptors: ``__swift5_types`` or ``__swift5_protos``.

    :return: the ContextDescriptor each record refers to
    """
    client = swift.client
    data = client.peek(address, size & ~3)
    descriptors: list[ContextDescriptor] = []

    for index, (value,) in enumerate(struct.iter_unpack("<i", data)):
        if not value:
            continue

        target = address + 4 * index + (value & ~3)
        if value & 1:
            # The record points at a pointer to the descriptor, which another image defines.
            target = swift.strip(struct.unpack("<Q", client.peek(target, 8))[0])

        if target:
            descriptors.append(ContextDescriptor(swift, target))

    return descriptors


class Conformance(_Reader):
    """A record that says a type conforms to a protocol."""

    def __init__(self, swift: "SwiftSupport", address: int, data: bytes) -> None:
        super().__init__(swift, address)
        self._data = data

    def _read(self, offset: int, fmt: str) -> int:
        return struct.unpack_from("<" + fmt, self._data, offset)[0]

    @property
    def flags(self) -> int:
        return self._read(12, "I")

    @cached_property
    def type(self) -> Optional[ContextDescriptor]:
        """The descriptor of the conforming type, or None for an Objective-C class."""
        kind = (self.flags >> CONFORMANCE_TYPE_KIND_SHIFT) & CONFORMANCE_TYPE_KIND_MASK
        address = self._relative(4)
        if kind == CONFORMANCE_INDIRECT_TYPE_DESCRIPTOR and address:
            address = self.swift.strip(struct.unpack("<Q", self.client.peek(address, 8))[0])
        elif kind != CONFORMANCE_DIRECT_TYPE_DESCRIPTOR:
            return None

        return ContextDescriptor(self.swift, address) if address else None

    @cached_property
    def protocol(self) -> Optional[ContextDescriptor]:
        """The descriptor of the protocol."""
        address = self._relative_indirectable(0)
        return ContextDescriptor(self.swift, address) if address else None

    def __repr__(self) -> str:
        type_ = self.type.qualified_name if self.type is not None else "?"
        protocol = self.protocol.qualified_name if self.protocol is not None else "?"
        return f"<Conformance {type_}: {protocol}>"


# Most of the records of an image this far apart are read in one go.
MAX_RECORDS_SPAN = 16 * 1024 * 1024


def conformances(swift: "SwiftSupport", address: int, size: int) -> list[Conformance]:
    """
    Read a ``__swift5_proto`` section.

    :return: the :class:`Conformance` of each record
    """
    client = swift.client
    data = client.peek(address, size & ~3)
    addresses = [address + 4 * index + value for index, (value,) in enumerate(struct.iter_unpack("<i", data)) if value]
    if not addresses:
        return []

    low, high = min(addresses), max(addresses) + CONFORMANCE_RECORD_SIZE
    block = client.peek(low, high - low) if high - low <= MAX_RECORDS_SPAN else None
    found: list[Conformance] = []

    for record in addresses:
        if block is not None:
            raw = block[record - low : record - low + CONFORMANCE_RECORD_SIZE]
        else:
            raw = client.peek(record, CONFORMANCE_RECORD_SIZE)

        found.append(Conformance(swift, record, raw))

    return found
