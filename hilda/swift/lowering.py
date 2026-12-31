"""
Decide how a value is passed, from the metadata of its type.

The registers a struct takes follow from the scalars it is made of and their offsets, which the metadata
gives. Whether it is passed in registers at all does not: a struct of a library built with library evolution
is passed by address unless it is ``@frozen``, and nothing in the binary says which it is. ``Resilience``
answers that from the interface files of the SDK, and takes a guess without them.
"""

import glob
import os
import re
import subprocess
from collections.abc import Sequence
from functools import cached_property
from typing import TYPE_CHECKING, Any, Optional

from hilda.swift import abi
from hilda.swift.metadata import ContextDescriptor, Metadata, MetadataKind

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport

__all__ = [
    "COLLECTIONS",
    "KNOWN_TYPES",
    "MAX_REGISTER_UNITS",
    "SYSTEM_PREFIXES",
    "Aggregate",
    "Bits",
    "Resilience",
    "has_dependent_layout",
    "is_collection",
    "is_wrapped_value",
    "lower",
    "register_units",
]

# Most of a value that still travels in registers: more units than this and it is passed by address.
MAX_REGISTER_UNITS = 4

KNOWN_TYPES: dict[str, abi.SwiftType] = {
    "Swift.Int": abi.Int,
    "Swift.UInt": abi.UInt,
    "Swift.Int8": abi.Int8,
    "Swift.UInt8": abi.UInt8,
    "Swift.Int16": abi.Int16,
    "Swift.UInt16": abi.UInt16,
    "Swift.Int32": abi.Int32,
    "Swift.UInt32": abi.UInt32,
    "Swift.Int64": abi.Int64,
    "Swift.UInt64": abi.UInt64,
    "Swift.Bool": abi.Bool,
    "Swift.Float": abi.Float,
    "Swift.Double": abi.Double,
    "Swift.String": abi.String,
    "Swift.UnsafePointer": abi.Pointer,
    "Swift.UnsafeMutablePointer": abi.Pointer,
    "Swift.UnsafeRawPointer": abi.Pointer,
    "Swift.UnsafeMutableRawPointer": abi.Pointer,
    "Swift.OpaquePointer": abi.Pointer,
    "Swift.Array": abi.Collection,
    "Swift.ContiguousArray": abi.Collection,
    "Swift.Dictionary": abi.Collection,
    "Swift.Set": abi.Collection,
}
#: The qualified names of the collection types.
COLLECTIONS = frozenset(name for name, type_ in KNOWN_TYPES.items() if type_ is abi.Collection)

SYSTEM_PREFIXES = ("/System/", "/usr/lib/", "/Library/Apple/", "/private/preboot/")
# Kinds of types that are pointers whatever their generic arguments are.
FIXED_LAYOUT_KINDS: tuple[int, ...] = (
    MetadataKind.CLASS,
    MetadataKind.OBJC_CLASS_WRAPPER,
    MetadataKind.FOREIGN_CLASS,
    MetadataKind.FUNCTION,
    MetadataKind.METATYPE,
    MetadataKind.EXISTENTIAL_METATYPE,
)
# Dispatch thunk, enum case.
RESILIENT_SUFFIXES = ("Tj", "WC")
FROZEN = re.compile(r"@frozen\b[^\n]*?\b(?:struct|enum)\s+(\w+)")


class Aggregate(abi.SwiftType):
    """A struct or a tuple, with its fields where Swift puts them. It is given as a tuple or a dict."""

    def __init__(
        self, name: str, fields: list[tuple[Optional[str], int, abi.SwiftType]], size: int, alignment: int
    ) -> None:
        """
        :param fields: (name, offset, type) of each field
        """
        self.name = name
        self.fields = fields
        self._size = size
        self._alignment = alignment

    @property
    def leaves(self) -> tuple[abi.CScalar, ...]:
        return tuple(leaf for _, _, type_ in self.fields for leaf in type_.leaves)

    def layout(self) -> tuple[tuple[int, ...], int, int]:
        offsets = [offset + inner for _, offset, type_ in self.fields for inner in type_.layout()[0]]
        return tuple(offsets), self._size, self._alignment

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        if isinstance(value, dict):
            given: dict[Any, Any] = value
            if len(given) != len(self.fields) or any(name not in given for name, _, _ in self.fields):
                raise abi.ArgumentError(f"{self.name} has the fields {self._names()}, got {', '.join(map(str, given))}")

            value = [given[name] for name, _, _ in self.fields]

        items: Optional[Sequence[Any]] = value if isinstance(value, (tuple, list)) else None
        if items is None or len(items) != len(self.fields):
            raise abi.ArgumentError(f"{self.name} takes a tuple or a dict of its fields {self._names()}, got {value!r}")

        return tuple(scalar for (_, _, type_), item in zip(self.fields, items) for scalar in type_.lower(swift, item))

    def _names(self) -> str:
        return ", ".join(name or str(index) for index, (name, _, _) in enumerate(self.fields))


class Bits(abi.SwiftType):
    """
    A value whose bytes travel as integers, whatever they mean: an enum with a fixed layout, an optional
    that has no simpler form, a value of an opaque type. It is given as its ``bytes``, or as an ``int`` that
    has the same bits, which for an enum without payloads is the number of the case.
    """

    def __init__(self, name: str, size: int, alignment: int) -> None:
        self.name = name
        self._size = size
        self._alignment = alignment

        leaves: list[abi.CScalar] = []
        offsets: list[int] = []
        offset = 0

        while offset < size:
            for leaf in (abi.C_U64, abi.C_U32, abi.C_U16, abi.C_U8):
                if offset % leaf.size == 0 and offset + leaf.size <= size:
                    leaves.append(leaf)
                    offsets.append(offset)
                    offset += leaf.size
                    break

        self._leaves = tuple(leaves)
        self._offsets = tuple(offsets)

    @property
    def leaves(self) -> tuple[abi.CScalar, ...]:
        return self._leaves

    def layout(self) -> tuple[tuple[int, ...], int, int]:
        return self._offsets, self._size, self._alignment

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        if isinstance(value, int):
            value = value.to_bytes(self._size, "little")

        value = bytes(value).ljust(self._size, b"\0")
        return tuple(
            int.from_bytes(value[offset : offset + leaf.size], "little")
            for leaf, offset in zip(self._leaves, self._offsets)
        )


def is_collection(metadata: Metadata) -> bool:
    """Whether a type is an Array, a Dictionary or a Set."""
    if metadata.kind != MetadataKind.STRUCT or metadata.descriptor is None:
        return False

    return metadata.descriptor.qualified_name in COLLECTIONS


def is_wrapped_value(type_: abi.SwiftType) -> bool:
    """
    Whether a value that is passed this way has no Python equivalent, and is given as a SwiftValue: a
    struct, an enum, a collection, and whatever is passed by address.

    :param type_: how values of the type are passed, as :func:`lower` gives it
    """
    return type_.indirect or type_ is abi.Collection or isinstance(type_, (Aggregate, Bits))


def has_dependent_layout(swift: "SwiftSupport", metadata: Metadata) -> bool:
    """
    Whether the layout of a generic struct or enum depends on its generic arguments.

    If it does, code written for the type in general cannot know the layout, and a method takes ``self`` by
    address even when the instance at hand would fit in registers. ``Array<T>`` does not depend on ``T``: it is
    one pointer. ``Optional<T>`` does.
    """
    descriptor = metadata.descriptor
    if descriptor is None or not descriptor.is_generic or metadata.is_class:
        return False

    if KNOWN_TYPES.get(descriptor.qualified_name) is not None:
        return False

    for field in descriptor.fields:
        bound = metadata.field_type(field)
        if bound is None:
            continue

        if bound.kind in FIXED_LAYOUT_KINDS or is_collection(bound):
            continue

        # The field has the same type whatever the arguments are if it can be found without them.
        if swift.type_by_mangled_name(field.type_name, field.type_name_length, descriptor.address, 0) is None:
            return True

    return False


def register_units(type_: abi.SwiftType) -> int:
    """
    How many registers a directly passed value takes: one for each floating point scalar, and one for each
    8-byte chunk that holds integers, which are merged.
    """
    offsets = type_.layout()[0]
    floats = 0
    chunks: set[int] = set()

    for leaf, offset in zip(type_.leaves, offsets):
        if leaf.fmt in "fd":
            floats += 1
        else:
            chunks.add(offset // 8)

    return floats + len(chunks)


def _indirect(metadata: Metadata) -> abi.Indirect:
    indirect = abi.Indirect(size=max(metadata.stride, 1))
    indirect.name = f"@in {metadata.name}"
    return indirect


def lower(swift: "SwiftSupport", metadata: Metadata) -> abi.SwiftType:
    """
    :param hilda.swift.client.SwiftSupport swift: Swift support
    :param metadata: metadata of a type
    :return: how a value of the type is passed. An ``Indirect`` type is passed by address.
    """
    overrides = swift.resilience.overrides
    if overrides != swift._lowered_overrides:
        # ``resilience`` was told otherwise about a type since these were worked out.
        swift._lowered.clear()
        swift._lowered_overrides = overrides

    cached = swift._lowered.get(metadata.address)
    if cached is None:
        cached = _lower(swift, metadata)
        swift._lowered[metadata.address] = cached

    return cached


def _lower(swift: "SwiftSupport", metadata: Metadata) -> abi.SwiftType:
    kind = metadata.kind

    if kind in (
        MetadataKind.CLASS,
        MetadataKind.OBJC_CLASS_WRAPPER,
        MetadataKind.FOREIGN_CLASS,
        MetadataKind.FOREIGN_REFERENCE_TYPE,
    ):
        return abi.Object

    if kind in (MetadataKind.METATYPE, MetadataKind.EXISTENTIAL_METATYPE):
        return abi.Metatype

    if kind == MetadataKind.FUNCTION:
        # A thick function: the code and its context.
        return abi.Tuple(abi.Pointer, abi.Object)

    if kind == MetadataKind.EXISTENTIAL:
        if metadata.is_error_existential:
            return abi.Object

        if not metadata.is_class_existential:
            return _indirect(metadata)

        tables = metadata.existential_witness_tables
        return abi.Tuple(abi.Object, *([abi.Pointer] * tables)) if tables else abi.Object

    if kind == MetadataKind.TUPLE:
        fields: list[tuple[Optional[str], int, abi.SwiftType]] = [
            (None, offset, lower(swift, element)) for element, offset in metadata.tuple_elements
        ]
        return _aggregate(swift, metadata, fields)

    if kind == MetadataKind.OPAQUE:
        return Bits(metadata.name, metadata.size, metadata.alignment)

    descriptor = metadata.descriptor
    if descriptor is None or not metadata.is_bitwise_takable:
        return _indirect(metadata)

    known = KNOWN_TYPES.get(descriptor.qualified_name)
    if known is not None:
        return known

    if kind == MetadataKind.OPTIONAL:
        wrapped = lower(swift, metadata.generic_argument(0))
        if wrapped.indirect:
            return _indirect(metadata)

        simple = isinstance(wrapped, (abi._Scalar, abi._String))
        if simple and abi.Optional(wrapped).size == metadata.size:
            return abi.Optional(wrapped)

        return Bits(metadata.name, metadata.size, metadata.alignment)

    if swift.resilience.is_resilient(descriptor):
        return _indirect(metadata)

    if kind == MetadataKind.ENUM:
        for case in descriptor.fields:
            payload = metadata.field_type(case)
            if payload is not None and not case.is_indirect_case and lower(swift, payload).indirect:
                return _indirect(metadata)

        return Bits(metadata.name, metadata.size, metadata.alignment)

    if kind == MetadataKind.STRUCT:
        offsets = metadata.field_offsets
        fields = []

        for index, field in enumerate(descriptor.fields):
            field_type = metadata.field_type(field)
            if field_type is None or index >= len(offsets):
                return _indirect(metadata)

            fields.append((field.name, offsets[index], lower(swift, field_type)))

        return _aggregate(swift, metadata, fields)

    return _indirect(metadata)


def _aggregate(
    swift: "SwiftSupport", metadata: Metadata, fields: list[tuple[Optional[str], int, abi.SwiftType]]
) -> abi.SwiftType:
    if any(type_.indirect for _, _, type_ in fields):
        return _indirect(metadata)

    return Aggregate(metadata.name, fields, metadata.size, metadata.alignment)


class Resilience:
    """
    Tells whether a struct or an enum is resilient, that is, passed by address whatever it is made of.

    ``fixed`` and ``resilient`` hold the qualified names of types to answer for without looking:
    ``p.swift.resilience.fixed.add('MyKit.Point')``. A change to either applies from the next call on.
    """

    def __init__(self, swift: "SwiftSupport") -> None:
        self._swift = swift
        self._modules: dict[str, Optional[tuple[bool, set[str]]]] = {}
        self._images: dict[str, bool] = {}
        self.fixed: set[str] = set()
        self.resilient: set[str] = set()

    @property
    def overrides(self) -> tuple[frozenset[str], frozenset[str]]:
        """What ``fixed`` and ``resilient`` hold. How a type is passed is only known for as long as this is the same."""
        return frozenset(self.fixed), frozenset(self.resilient)

    @cached_property
    def sdk(self) -> Optional[str]:
        """The path of the SDK whose interface files say which types are ``@frozen``; None without Xcode."""
        triple = self._swift.client.target.GetTriple() or ""
        sdk = "iphoneos" if "-ios" in triple and "simulator" not in triple else "macosx"

        try:
            result = subprocess.run(["xcrun", "--sdk", sdk, "--show-sdk-path"], capture_output=True, text=True)
        except OSError:
            return None

        path = result.stdout.strip()
        return path if result.returncode == 0 and path else None

    def reload(self) -> None:
        """Forget what was read about the modules and the images. ``fixed`` and ``resilient`` are kept."""
        self._modules.clear()
        self._images.clear()

    def is_resilient(self, descriptor: ContextDescriptor) -> bool:
        name = descriptor.qualified_name
        if name in self.fixed:
            return False

        if name in self.resilient:
            return True

        module = descriptor.module
        if module in ("__C", "__C_Synthesized"):
            # Imported from C: laid out by clang.
            return False

        if module not in self._modules:
            self._modules[module] = self._read_interface(module)

        interface = self._modules[module]
        if interface is not None:
            library_evolution, frozen = interface
            return library_evolution and descriptor.name not in frozen

        if module == "Swift":
            # Nearly every public type of the standard library is frozen.
            return False

        return self._has_library_evolution(descriptor.address)

    def _has_library_evolution(self, address: int) -> bool:
        """Guess whether the image at an address was built with library evolution."""
        image = self._swift.client.target.ResolveLoadAddress(address).module
        if image is None or not image.IsValid():
            return False

        key = self._swift._image_key(image)
        if key not in self._images:
            # Dispatch thunks and enum case symbols are only emitted for resilient classes, protocols and
            # enums. Short of those, system libraries are built with library evolution and applications are not.
            self._images[key] = self._swift._image_path(image).startswith(SYSTEM_PREFIXES) or any(
                name.endswith(RESILIENT_SUFFIXES) for name, _, _ in self._swift._symbols_of_image(image)
            )

        return self._images[key]

    def _read_interface(self, module: str) -> Optional[tuple[bool, set[str]]]:
        """(built with library evolution, names of the frozen types) of a module of the SDK, or None."""
        if self.sdk is None:
            return None

        for directory in (
            f"System/Library/Frameworks/{module}.framework/Modules/{module}.swiftmodule",
            f"System/Library/PrivateFrameworks/{module}.framework/Modules/{module}.swiftmodule",
            f"System/Library/SubFrameworks/{module}.framework/Modules/{module}.swiftmodule",
            f"usr/lib/swift/{module}.swiftmodule",
        ):
            interfaces = sorted(glob.glob(os.path.join(self.sdk, directory, "arm64*.swiftinterface")))
            if not interfaces:
                continue

            with open(interfaces[0], errors="replace") as interface:
                text = interface.read()

            return "-enable-library-evolution" in text[:4096], set(FROZEN.findall(text))

        return None
