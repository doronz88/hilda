"""
ABI-level descriptions of Swift types.

A :class:`SwiftType` does not describe a Swift type in full. It only says how a value of the type crosses a
function boundary (which machine scalars it is made of, or that it is passed by address) and how to convert
it from and to a Python value. That is all the raw calling layer needs; see ``docs/swift-abi/calling-convention.md``.

The scalars of a type are its *leaves*: the primitive fields left after flattening every struct and tuple.
A value made of several leaves is handed to clang as a C struct with one field per leaf, and clang's
``swiftcall`` lowering, which is the one the Swift compiler itself uses, decides the registers.
"""

import struct
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Union
from typing import Optional as Opt

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport

__all__ = [
    "ArgumentError",
    "Bool",
    "Bytes",
    "CScalar",
    "Collection",
    "Double",
    "Float",
    "Indirect",
    "Int",
    "Int8",
    "Int16",
    "Int32",
    "Int64",
    "Metatype",
    "Object",
    "Optional",
    "Pointer",
    "Raw",
    "String",
    "Struct",
    "SwiftType",
    "Tagged",
    "Tuple",
    "UInt",
    "UInt8",
    "UInt16",
    "UInt32",
    "UInt64",
    "Void",
    "infer_type",
    "natural_layout",
]


class ArgumentError(TypeError):
    """Raise when a Python value is not what a parameter of a Swift function takes."""

    pass


@dataclass(frozen=True)
class CScalar:
    """A machine scalar: the C type that names it in an expression, and how to (un)pack it."""

    c_type: str
    fmt: str
    size: int

    def literal(self, value: Union[int, float]) -> str:
        """The C expression for a Python value of this scalar."""
        if self.fmt in "fd":
            value = float(value)
            if value != value:
                body = '__builtin_nan("")'
            elif value in (float("inf"), float("-inf")):
                body = "__builtin_inf()" if value > 0 else "-__builtin_inf()"
            else:
                body = value.hex()

            return f"({self.c_type}){body}"

        if self.fmt == "?":
            return "(bool)1" if value else "(bool)0"

        bits = self.size * 8
        return f"({self.c_type})0x{int(value) & ((1 << bits) - 1):x}ULL"


C_I8 = CScalar("signed char", "b", 1)
C_U8 = CScalar("unsigned char", "B", 1)
C_I16 = CScalar("short", "h", 2)
C_U16 = CScalar("unsigned short", "H", 2)
C_I32 = CScalar("int", "i", 4)
C_U32 = CScalar("unsigned int", "I", 4)
C_I64 = CScalar("long", "q", 8)
C_U64 = CScalar("unsigned long", "Q", 8)
C_BOOL = CScalar("bool", "?", 1)
C_FLOAT = CScalar("float", "f", 4)
C_DOUBLE = CScalar("double", "d", 8)
C_PTR = CScalar("void *", "Q", 8)


def natural_layout(leaves: tuple[CScalar, ...]) -> tuple[tuple[int, ...], int, int]:
    """
    Lay scalars out one after the other, each at its natural alignment, as C and Swift both do for a flat
    struct.

    :return: (offsets, size, alignment); size has no tail padding, as in Swift.
    """
    offsets: list[int] = []
    offset = 0
    alignment = 1

    for leaf in leaves:
        offset = (offset + leaf.size - 1) & ~(leaf.size - 1)
        offsets.append(offset)
        offset += leaf.size
        alignment = max(alignment, leaf.size)

    return tuple(offsets), offset, alignment


class SwiftType:
    """How a Swift type is passed and returned, and how it converts from and to Python."""

    #: Shown in errors and reprs.
    name: str = "?"
    #: True if values are passed and returned by address.
    indirect: bool = False

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        """The scalars of a directly passed value, in memory order."""
        raise NotImplementedError

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        """Convert a Python value into one Python number for each leaf."""
        raise NotImplementedError

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        """
        Convert the numbers of the leaves into a Python value.

        :param borrowed: whether what the numbers were read from keeps the value. A String that is not
            borrowed is released once it is decoded. Nothing else is released either way: an object comes
            back as its address, with the reference the numbers had.
        """
        raise NotImplementedError

    def layout(self) -> tuple[tuple[int, ...], int, int]:
        """
        :return: (offset of each leaf, size, alignment), the size without tail padding
        """
        return natural_layout(self.leaves)

    @property
    def size(self) -> int:
        return self.layout()[1]

    @property
    def stride(self) -> int:
        _, size, alignment = self.layout()
        return max(1, (size + alignment - 1) & ~(alignment - 1))

    def pack(self, swift: "SwiftSupport", value: Any) -> bytes:
        """The in-memory representation of a Python value."""
        return self.pack_scalars(self.lower(swift, value))

    def pack_scalars(self, scalars: tuple[Any, ...]) -> bytes:
        """Put the numbers of the leaves where they are in memory."""
        leaves = self.leaves
        offsets, size, _ = self.layout()
        buf = bytearray(size)

        for leaf, offset, scalar in zip(leaves, offsets, scalars):
            if leaf.fmt in "bBhHiIqQ":
                scalar = int(scalar) & ((1 << (leaf.size * 8)) - 1)
                struct.pack_into("<" + leaf.fmt.upper(), buf, offset, scalar)
            else:
                struct.pack_into("<" + leaf.fmt, buf, offset, scalar)

        return bytes(buf)

    def unpack_scalars(self, data: bytes) -> tuple[Any, ...]:
        """Read the numbers of the leaves out of memory."""
        leaves = self.leaves
        offsets, _, _ = self.layout()
        return tuple(struct.unpack_from("<" + leaf.fmt, data, offset)[0] for leaf, offset in zip(leaves, offsets))

    def unpack(self, swift: "SwiftSupport", data: bytes) -> Any:
        """Convert the in-memory representation into a Python value."""
        return self.lift(swift, self.unpack_scalars(data))

    def __call__(self, value: Any) -> "Tagged":
        """Tag a Python value with this type: ``Int32(5)``, ``Float(1.5)``."""
        return Tagged(self, value)

    def __repr__(self) -> str:
        return f"<SwiftType {self.name}>"


@dataclass(frozen=True)
class Tagged:
    """A Python value with the Swift type it is to be passed as."""

    type: SwiftType
    value: Any


class _Scalar(SwiftType):
    def __init__(self, name: str, leaf: CScalar) -> None:
        self.name = name
        self._leaf = leaf

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return (self._leaf,)

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        if self._leaf.fmt in "fd":
            return (float(value),)

        if self._leaf.fmt == "?":
            return (bool(value),)

        return (int(value),)

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        return scalars[0]


class _Pointer(_Scalar):
    """Anything that is one pointer: class references, collections, unsafe pointers, thick metatypes."""

    def __init__(self, name: str) -> None:
        super().__init__(name, C_PTR)

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        return (0 if value is None else int(value),)

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        return swift.client.symbol(scalars[0])


class _Void(SwiftType):
    name = "Void"

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return ()

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        return ()

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        return None


class _String(SwiftType):
    """
    ``Swift.String``: two words. A Python ``str`` is converted on the way in, and on the way out the Swift
    string is decoded, and released unless it is borrowed.
    """

    name = "String"

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return (C_U64, C_U64)

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        if isinstance(value, str):
            return swift.new_string(value)

        word0, word1 = value
        return (int(word0), int(word1))

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        return swift.decode_string(*scalars) if borrowed else swift.take_string(*scalars)


class Tuple(SwiftType):
    """
    A tuple, or a struct given by its stored properties: ``Tuple(Int, Double)``. The Python value is a tuple.

    The fields are laid out one after the other at their natural alignment, which is the Swift layout unless
    a nested struct is more aligned than its own first field.
    """

    def __init__(self, *elements: SwiftType) -> None:
        for element in elements:
            if element.indirect:
                raise ValueError(f"{element.name} is passed by address and cannot be an element of a direct aggregate")

        self.elements = elements
        self.name = f"({', '.join(e.name for e in elements)})"

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return tuple(leaf for element in self.elements for leaf in element.leaves)

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        items: Opt[Sequence[Any]] = value if isinstance(value, (tuple, list)) else None
        if items is None or len(items) != len(self.elements):
            raise ArgumentError(f"{self.name} takes a tuple of {len(self.elements)} values, got {value!r}")

        return tuple(scalar for element, item in zip(self.elements, items) for scalar in element.lower(swift, item))

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        result: list[Any] = []
        index = 0

        for element in self.elements:
            count = len(element.leaves)
            result.append(element.lift(swift, scalars[index : index + count], borrowed))
            index += count

        return tuple(result)


#: A struct is passed exactly as the tuple of its stored properties.
Struct = Tuple


class Optional(SwiftType):
    """
    ``Optional<T>`` of a directly passed type; ``None`` is ``nil``.

    Where the payload has a spare bit pattern, ``nil`` uses it: a null pointer, two zero words for a String,
    ``2`` for a Bool. Otherwise the payload is passed as integers and a tag byte follows, set to 1 for ``nil``.
    """

    def __init__(self, wrapped: SwiftType) -> None:
        if wrapped.indirect:
            raise ValueError(f"Optional<{wrapped.name}> is passed by address; use Indirect")

        self.wrapped = wrapped
        self.name = f"{wrapped.name}?"
        self._tagged = not isinstance(wrapped, (_Pointer, _String)) and wrapped is not Bool

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        if not self._tagged:
            return (C_U8,) if self.wrapped is Bool else self.wrapped.leaves

        # An enum payload is plain bits: floating point fields travel in integer registers.
        payload = tuple(_AS_INTEGER.get(leaf.fmt, leaf) for leaf in self.wrapped.leaves)
        return (*payload, C_U8)

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        if not self._tagged:
            if self.wrapped is Bool:
                return (2 if value is None else int(bool(value)),)

            if value is None:
                return tuple(0 for _ in self.wrapped.leaves)

            return self.wrapped.lower(swift, value)

        if value is None:
            return (*(0 for _ in self.wrapped.leaves), 1)

        scalars = self.wrapped.lower(swift, value)
        return (*(_float_bits(leaf, scalar) for leaf, scalar in zip(self.wrapped.leaves, scalars)), 0)

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        if not self._tagged:
            if self.wrapped is Bool:
                return None if scalars[0] >= 2 else bool(scalars[0])

            if isinstance(self.wrapped, _String):
                return None if scalars == (0, 0) else self.wrapped.lift(swift, scalars, borrowed)

            return None if scalars[0] == 0 else self.wrapped.lift(swift, scalars, borrowed)

        if scalars[-1] & 1:
            return None

        payload = tuple(_bits_float(leaf, scalar) for leaf, scalar in zip(self.wrapped.leaves, scalars[:-1]))
        return self.wrapped.lift(swift, payload, borrowed)


_AS_INTEGER: dict[str, CScalar] = {"f": C_U32, "d": C_U64, "?": C_U8}


def _float_bits(leaf: CScalar, scalar: Union[int, float]) -> int:
    if leaf.fmt in "fd":
        return struct.unpack("<" + _AS_INTEGER[leaf.fmt].fmt, struct.pack("<" + leaf.fmt, scalar))[0]

    return int(scalar)


def _bits_float(leaf: CScalar, scalar: int) -> Union[int, float]:
    if leaf.fmt in "fd":
        return struct.unpack("<" + leaf.fmt, struct.pack("<" + _AS_INTEGER[leaf.fmt].fmt, scalar))[0]

    if leaf.fmt == "?":
        return bool(scalar)

    return scalar


class Indirect(SwiftType):
    """
    A value passed or returned by address: a generic parameter, an existential such as ``Any``, a type of a
    library built with library evolution that is not ``@frozen``, an ``inout`` parameter, or an aggregate too
    big for registers.

    ``Indirect(Int)`` converts the value in memory from and to Python. ``Indirect(size=24)`` leaves it alone:
    as an argument the value is an address or ``bytes``, and as a result it is the address of a ``malloc``
    block the caller frees.
    """

    indirect = True

    def __init__(self, inner: Opt[SwiftType] = None, size: Opt[int] = None) -> None:
        if (inner is None) == (size is None):
            raise ValueError("Indirect takes either a type or a size")

        if inner is not None and inner.indirect:
            raise ValueError("Indirect takes a directly passed type")

        self.inner = inner
        self._stride = size if inner is None else max(inner.stride, 1)
        self.name = f"@in {inner.name}" if inner is not None else f"@in <{size} bytes>"

    @property
    def stride(self) -> int:
        """How much memory a value takes, which is what is allocated for a result."""
        return self._stride


class Bytes(SwiftType):
    """A value given as the bytes it is in memory, with no conversion and no ownership: ``Indirect(Bytes(24))``."""

    def __init__(self, size: int) -> None:
        self._size = size
        self.name = f"<{size} bytes>"

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return ()

    def layout(self) -> tuple[tuple[int, ...], int, int]:
        return (), self._size, 1

    def pack(self, swift: "SwiftSupport", value: Any) -> bytes:
        return bytes(value)

    def unpack(self, swift: "SwiftSupport", data: bytes) -> Any:
        return bytes(data)


class Raw(SwiftType):
    """A value of another type given as the numbers of its leaves, with no conversion and no ownership."""

    def __init__(self, inner: SwiftType) -> None:
        self.inner = inner
        self.name = inner.name

    @property
    def leaves(self) -> tuple[CScalar, ...]:
        return self.inner.leaves

    def layout(self) -> tuple[tuple[int, ...], int, int]:
        return self.inner.layout()

    def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
        return tuple(value)

    def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
        return tuple(scalars)


Void = _Void()
Bool = _Scalar("Bool", C_BOOL)
Int = _Scalar("Int", C_I64)
UInt = _Scalar("UInt", C_U64)
Int8 = _Scalar("Int8", C_I8)
UInt8 = _Scalar("UInt8", C_U8)
Int16 = _Scalar("Int16", C_I16)
UInt16 = _Scalar("UInt16", C_U16)
Int32 = _Scalar("Int32", C_I32)
UInt32 = _Scalar("UInt32", C_U32)
Int64 = _Scalar("Int64", C_I64)
UInt64 = _Scalar("UInt64", C_U64)
Float = _Scalar("Float", C_FLOAT)
Double = _Scalar("Double", C_DOUBLE)
#: Any unsafe pointer. The Python value is an address.
Pointer = _Pointer("Pointer")
#: A class reference, or anything else that is one retainable pointer, such as the context of a closure.
Object = _Pointer("Object")
#: An Array, a Dictionary or a Set: one retainable pointer, which means nothing without the type of the collection.
Collection = _Pointer("Collection")
#: A metatype value that has a representation: the address of type metadata.
Metatype = _Pointer("Metatype")
String = _String()


def infer_type(value: Any) -> SwiftType:
    """The Swift type a bare Python value is passed as."""
    if isinstance(value, Tagged):
        return value.type

    if isinstance(value, bool):
        return Bool

    if isinstance(value, int):
        # Symbols are ints too: addresses and integers are the same register.
        return UInt if int(value) >= 1 << 63 else Int

    if isinstance(value, float):
        return Double

    if isinstance(value, str):
        return String

    if value is None:
        return Pointer

    if isinstance(value, (bytes, bytearray)):
        return Indirect(size=max(len(value), 1))

    if isinstance(value, (tuple, list)):
        return Tuple(*(infer_type(item) for item in value))

    raise TypeError(f"cannot pass a {type(value).__name__} to a Swift function; tag it with a hilda.swift type")
