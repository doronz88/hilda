"""
Swift support, which a client exposes as ``p.swift``.

``SwiftSupport`` finds Swift types and functions by name and calls them with Python values. What it gives
back are the wrappers: ``SwiftNominal`` for a type, ``SwiftSymbol`` for an instance of a class, ``SwiftValue``
for a struct, an enum or a collection, and ``SwiftFunction`` or ``SwiftMethodGroup`` for what is called.

The rest is for the raw layer, ``p.swift_call``, which is told how each value is passed: the types that say
it, such as ``Int32``, ``Tuple`` and ``Indirect``, and ``InOut`` for bytes a call may change.
"""

from hilda.exceptions import SwiftError
from hilda.swift.abi import (
    ArgumentError,
    Bool,
    Collection,
    Double,
    Float,
    Indirect,
    Int,
    Int8,
    Int16,
    Int32,
    Int64,
    Metatype,
    Object,
    Optional,
    Pointer,
    String,
    Struct,
    SwiftType,
    Tagged,
    Tuple,
    UInt,
    UInt8,
    UInt16,
    UInt32,
    UInt64,
    Void,
)
from hilda.swift.call import InOut
from hilda.swift.client import SwiftSupport
from hilda.swift.demangle import SwiftDemangleError
from hilda.swift.function import SwiftFunction
from hilda.swift.mangle import UnsupportedTypeError
from hilda.swift.members import SwiftMethodGroup
from hilda.swift.metadata import Metadata
from hilda.swift.nominal import SwiftNominal
from hilda.swift.signature import UnsupportedSymbolError
from hilda.swift.symbol import SwiftSymbol
from hilda.swift.value import SwiftValue

__all__ = [
    "ArgumentError",
    "Bool",
    "Collection",
    "Double",
    "Float",
    "InOut",
    "Indirect",
    "Int",
    "Int8",
    "Int16",
    "Int32",
    "Int64",
    "Metadata",
    "Metatype",
    "Object",
    "Optional",
    "Pointer",
    "String",
    "Struct",
    "SwiftDemangleError",
    "SwiftError",
    "SwiftFunction",
    "SwiftMethodGroup",
    "SwiftNominal",
    "SwiftSupport",
    "SwiftSymbol",
    "SwiftType",
    "SwiftValue",
    "Tagged",
    "Tuple",
    "UInt",
    "UInt8",
    "UInt16",
    "UInt32",
    "UInt64",
    "UnsupportedSymbolError",
    "UnsupportedTypeError",
    "Void",
]
