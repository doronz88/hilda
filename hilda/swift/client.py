"""
Swift support for :class:`hilda.hilda_client.HildaClient`, exposed as ``p.swift``.

``SwiftSupport`` finds Swift types and functions by name, calls functions, and reads, makes and converts Swift
values. Under the calls by name is :meth:`SwiftSupport.call`, which is given the address of a function and the
ABI shape of its parameters and result; ``docs/swift-abi/index.md`` explains what its caller has to say and why.
"""

import contextlib
import logging
import struct
from collections.abc import Generator
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.exceptions import EvaluatingExpressionError, HildaException, SwiftError, SymbolAbsentError
from hilda.lldb_importer import lldb
from hilda.swift import demangle as demangler
from hilda.swift.abi import (
    ArgumentError,
    Bool,
    Indirect,
    Int,
    Object,
    Pointer,
    String,
    SwiftType,
    Tagged,
    Tuple,
    UInt32,
    UInt64,
    Void,
    infer_type,
)
from hilda.swift.call import CallBuilder, InOut, direct_leaves
from hilda.swift.function import SwiftFunction
from hilda.swift.lowering import SYSTEM_PREFIXES, Resilience, lower
from hilda.swift.mangle import mangle_candidates, mangle_descriptor, qualified_name
from hilda.swift.members import SwiftMethodGroup
from hilda.swift.metadata import (
    VWT_DESTROY,
    VWT_GET_ENUM_TAG,
    VWT_GET_ENUM_TAG_SINGLE_PAYLOAD,
    ContextDescriptor,
    Metadata,
    MetadataKind,
    conformances,
    records,
)
from hilda.swift.nominal import SwiftNominal
from hilda.swift.process import while_stopped
from hilda.swift.script import BUFFER_ALIGNMENT, Address, Script
from hilda.swift.signature import UnsupportedSymbolError, parse_signature
from hilda.swift.symbol import SwiftSymbol
from hilda.swift.value import SwiftValue

if TYPE_CHECKING:
    from hilda.hilda_client import HildaClient
    from hilda.symbol import Symbol

logger = logging.getLogger(__name__)

__all__ = ["SwiftSupport"]

# static Swift.String._fromUTF8Repairing(Swift.UnsafeBufferPointer<Swift.UInt8>)
#     -> (result: Swift.String, repairsMade: Swift.Bool)
#
# It is not public API: the standard library exports it for its own inlined code, so it is part of its ABI.
# Should it go away, the public way is String(cString:) for a string without a zero byte, and for one with:
# an NSString made of the bytes, given to String._unconditionallyBridgeFromObjectiveC of Foundation.
STRING_FROM_UTF8 = "$sSS18_fromUTF8RepairingySS6result_Sb11repairsMadetSRys5UInt8VGFZ"
# Swift.String.init<A>(describing: A) -> Swift.String
STRING_DESCRIBING = "$sSS10describingSSx_tclufC"
# Swift.String.init<A>(reflecting: A) -> Swift.String
STRING_REFLECTING = "$sSS10reflectingSSx_tclufC"
# (extension in Foundation):Swift.String._bridgeToObjectiveC() -> __C.NSString
STRING_TO_NSSTRING = "$sSS10FoundationE19_bridgeToObjectiveCSo8NSStringCyF"
# protocol descriptor for Swift._ObjectiveCBridgeable
OBJC_BRIDGEABLE = "$ss21_ObjectiveCBridgeableMp"

# Swift.String, second word (the object). See stdlib/public/core/StringObject.swift.
STRING_IMMORTAL = 1 << 63
STRING_COCOA = 1 << 62
STRING_SMALL = 1 << 61
STRING_ADDRESS_MASK = 0x0FFF_FFFF_FFFF_FFFF
STRING_SMALL_ASCII = 0xE0
STRING_SMALL_NON_ASCII = 0xA0
STRING_SMALL_CAPACITY = 15
# Swift.String, first word (count and flags).
STRING_COUNT_MASK = 0x0000_FFFF_FFFF_FFFF
STRING_TAIL_ALLOCATED = 1 << 60
# Offset of the UTF-8 of a native string from its storage object.
STRING_NATIVE_BIAS = 32
NS_UTF8_STRING_ENCODING = 4

# Bits of a pointer that are an address when LLDB cannot say.
ADDRESS_MASK = 0x0000_7FFF_FFFF_FFFF

# What a name can end with to say which accessor of a property it means, as the demangler writes them.
NAME_ACCESSORS = ("getter", "setter")
# The sections that list what an image declares.
TYPES_SECTIONS = ("__swift5_types", "__swift5_types2")
PROTOCOLS_SECTION = "__swift5_protos"
CONFORMANCES_SECTION = "__swift5_proto"


def _parse_name(name: str) -> tuple[tuple[str, ...], Optional[tuple[str, ...]], Optional[str]]:
    """
    Split the name of a declaration, ``Foundation.URL.init(fileURLWithPath:)``.

    :return: its components, its argument labels or None if the name gives none, and ``getter`` or ``setter``
        if the name ends with one
    """
    name = name.strip()
    labels = None
    if name.endswith(")") and "(" in name:
        name, _, inside = name[:-1].partition("(")
        labels = tuple(label.strip() or "_" for label in inside.split(":")[:-1])

    path = name.split(".")
    accessor = path.pop() if len(path) > 1 and path[-1] in NAME_ACCESSORS else None
    return tuple(path), labels, accessor


class SwiftSupport:
    """Calls Swift functions and converts Swift values in the debugged process."""

    def __init__(self, client: "HildaClient") -> None:
        """
        :param hilda.hilda_client.HildaClient client: Hilda client.
        """
        self.client = client

        #: Decides which structs and enums are passed by address; see hilda.swift.lowering.Resilience.
        self.resilience = Resilience(self)
        #: System images that are searched without being named, the way a Swift file sees what it imports:
        #: for a type whose name leaves the module out, after the program and the standard library, and for
        #: the members an extension adds to a type of another image.
        self.extension_images = ["Foundation"]

        # What was read about the process, which reload() forgets. First, the metadata of a type by its
        # mangled name, and by a name that is relative to the type it is found in.
        self._metadata_by_name: dict[str, Symbol] = {}
        self._types_in_context: dict[tuple[Union[int, str], int, int], Metadata] = {}
        # How each type is passed, as worked out for what ``resilience`` was told at the time.
        self._lowered: dict[int, SwiftType] = {}
        self._lowered_overrides = self.resilience.overrides
        # Whether each type has an Objective-C counterpart, by the address of its metadata.
        self._bridged: dict[int, bool] = {}
        # The function of each symbol, by its mangled name; None for a symbol Hilda cannot call.
        self._functions: dict[str, Optional[SwiftFunction]] = {}
        # What a name was found to be and the members of a type, for the images that were searched for them.
        self._named: dict[tuple[str, tuple[str, ...]], Union[SwiftNominal, SwiftFunction, SwiftMethodGroup]] = {}
        self._members: dict[tuple[int, tuple[str, ...]], list[SwiftFunction]] = {}
        # The Swift symbols, the sections and the records of each image.
        self._image_symbols: dict[str, list[tuple[str, int, str]]] = {}
        self._image_sections: dict[str, dict[str, tuple[int, int]]] = {}
        self._image_records: dict[tuple[str, str], list[Any]] = {}

        # Values Hilda held whose Python object is gone: the bytes of each, or the address of the block of
        # memory that was allocated for it, and the metadata of its type.
        self._pending: list[tuple[Union[bytes, int], Metadata]] = []

    def reload(self) -> None:
        """
        Forget what was read about the types, the functions and the images of the process, so that it is
        read again. An image the process loads may add types, and members and conformances to the types
        that were already looked at.

        ``extension_images`` and what ``resilience`` was told are kept. So is what a SwiftSymbol has read
        about its class, which its own ``reload()`` forgets.
        """
        self._metadata_by_name.clear()
        self._types_in_context.clear()
        self._lowered.clear()
        self._bridged.clear()
        self._functions.clear()
        self._named.clear()
        self._members.clear()
        self._image_symbols.clear()
        self._image_sections.clear()
        self._image_records.clear()
        self.resilience.reload()

    # Calling

    @while_stopped("client")
    def call(
        self,
        function: Address,
        *args: Any,
        ret: Optional[SwiftType] = Pointer,
        context: Optional[Union[int, bytes, bytearray, Tagged, InOut]] = None,
        throws: bool = False,
    ) -> Any:
        """
        Call a Swift function.

        Arguments are given in the order of the lowered signature: the declared parameters, then the type
        metadata and the witness tables of a generic function. A Python value is passed as the Swift type it
        looks like (``bool`` as Bool, ``int`` as Int, ``float`` as Double, ``str`` as String, a tuple as a
        struct of its items, ``bytes`` by address); tag it to say otherwise: ``swift.Int32(5)``,
        ``swift.Indirect(swift.Int)(5)``. A ``swift.InOut`` is passed by address too, and holds what the
        function left there once the call is over, also when the function threw.

        Nothing stays allocated for the call, and a String result is released once it is decoded.
        Nothing else is released: a String made for an argument and an object the function returns stay
        allocated, which is harmless; releasing what the callee consumed would not be. A call is also when
        what the values Hilda held referred to is released, once their Python objects are gone.

        :param function: address of the function, or its mangled name
        :param args: arguments
        :param ret: type of the result; None or ``swift.Void`` for none. By default one word, as a Symbol.
        :param context: value of the context register: ``self`` of a method on a class, the address of
            ``self`` for a method of a struct or an enum, the metatype for a class method. ``bytes`` are
            copied to a temporary and their address is passed; so is an ``InOut``, which is read back.
        :param throws: whether the function is declared ``throws``
        :raise hilda.exceptions.SwiftError: the function threw
        :return: the result, converted by ``ret``
        """
        client = self.client
        if ret is None:
            ret = Void

        script = self._script()
        builder = CallBuilder(script, function)
        # The buffers the call may change, which come back with what the script evaluates to.
        lent: list[InOut] = []

        for arg in args:
            if isinstance(arg, InOut):
                builder.add_pointer(self._lend(script, arg, lent))
                continue

            type_ = infer_type(arg)
            value = arg.value if isinstance(arg, Tagged) else arg
            if isinstance(type_, Indirect):
                self._add_indirect(script, builder, type_, value)
            else:
                builder.add_direct(type_.leaves, type_.lower(self, value), type_.layout()[0])

        context_expression = None
        if context is not None:
            if isinstance(context, Tagged):
                context = context.type.pack(self, context.value)

            if isinstance(context, InOut):
                context_expression = self._lend(script, context, lent)
            elif isinstance(context, (bytes, bytearray)):
                context_expression = script.buffer(bytes(context))
            else:
                context_expression = f"0x{int(context) & 0xFFFFFFFFFFFFFFFF:x}ULL"

        result = None
        if ret.indirect and ret.inner is not None:
            result = script.buffer(bytes(ret.stride), read_back=True)
        elif ret.indirect:
            # The block is the result, which the caller frees: it is allocated as the caller expects.
            result = script.variable(script.call("calloc", 1, ret.stride))

        leaves = direct_leaves(ret)
        thrown = builder.finish(leaves, context_expression, throws, result, None if ret.indirect else ret.layout()[0])
        if ret.indirect and ret.inner is None:
            script.do(f"if ({thrown}) {script.call('free', result)};")
            script.word(result)

        scalars, buffers = script.run()

        # A function that throws may have changed what it was given before it did.
        for buffer, data in zip(lent, buffers):
            buffer.data = data

        error = scalars[len(leaves)]
        if error:
            raise SwiftError(client.symbol(error), self._describe_error(error))

        if not ret.indirect:
            return ret.lift(self, tuple(scalars[: len(leaves)]))

        if ret.inner is None:
            return client.symbol(scalars[-1])

        return ret.inner.unpack(self, buffers[-1][: ret.inner.size])

    def _script(self) -> Script:
        """
        A script to run in the process: what belongs together is done in one evaluation.

        Code is about to run in the process, so this is also when what the values Hilda held referred to is
        released, once their Python objects are gone.
        """
        if self._pending:
            self._release_pending()

        return Script(self)

    @contextlib.contextmanager
    def _scratch(self, data: bytes) -> Generator[int, None, None]:
        """
        Put bytes in the memory of the process for as long as a ``with`` block lasts; it gives their address.
        LLDB allocates the memory, as it does for the expressions it runs: no code of the process is called.
        """
        process = self.client.process
        error = lldb.SBError()
        permissions = lldb.ePermissionsReadable | lldb.ePermissionsWritable
        block = process.AllocateMemory(len(data) + BUFFER_ALIGNMENT, permissions, error)
        if not error.Success() or block == lldb.LLDB_INVALID_ADDRESS:
            raise HildaException(f"failed to allocate {len(data)} bytes in the process")

        try:
            address = (block + BUFFER_ALIGNMENT - 1) & ~(BUFFER_ALIGNMENT - 1)
            if data:
                self.client.poke(address, data)

            yield address
        finally:
            process.DeallocateMemory(block)

    def _release_later(self, value: Union[bytes, int], metadata: Metadata) -> None:
        """
        Queue the release of what a value Hilda held refers to. A destructor calls this.

        :param value: the bytes of the value; or the address of the block of memory that was allocated for
            it, which is freed as well
        :param metadata: the metadata of the type of the value
        """
        self._pending.append((value, metadata))

    def _release_pending(self) -> None:
        """
        Release what the values whose Python object is gone referred to, in one evaluation. This runs code
        in the process, so it is done when code is about to run there anyway, and never from a destructor.
        """
        pending, self._pending = self._pending, []
        script = Script(self)

        try:
            for value, metadata in pending:
                destroy = metadata.value_witness(VWT_DESTROY)
                if isinstance(value, bytes):
                    script.do(f"{script.call(destroy, script.buffer(value), metadata.address)};")
                else:
                    script.do(f"{script.call(destroy, value, metadata.address)};")
                    script.do(f"{script.call('free', value)};")

            script.run()
        except Exception as e:
            # What could not be released stays allocated, which is what it would have been anyway.
            logger.debug(f"failed to release {len(pending)} values: {e}")

    def address_of(self, function: Address) -> int:
        """
        :param function: an address, or the name of a symbol (a mangled Swift name or a C name)
        :return: the address
        """
        if isinstance(function, str):
            return int(self.client.symbols[function])

        return int(function) & 0xFFFFFFFFFFFFFFFF

    @staticmethod
    def _lend(script: Script, buffer: InOut, lent: list[InOut]) -> str:
        """
        Put bytes where the callee can change them for the duration of the call; a pointer to them.

        :param lent: the buffer is added to it if the script gives what the callee left
        """
        if not buffer.data:
            return script.buffer(b"")

        lent.append(buffer)
        return script.buffer(buffer.data, read_back=True)

    def _add_indirect(self, script: Script, builder: CallBuilder, type_: Indirect, value: Any) -> None:
        if isinstance(value, (bytes, bytearray)):
            data = bytes(value)
        elif type_.inner is not None:
            data = type_.inner.pack(self, value)
        else:
            builder.add_address(int(value))
            return

        builder.add_pointer(script.buffer(data))

    def _describe_error(self, error: int) -> str:
        # A Swift error is boxed in an object that answers -description, and so is an NSError.
        try:
            return self.client.po(error)
        except HildaException:
            return f"Swift error at 0x{error:x}"

    # Strings

    @while_stopped("client")
    def new_string(self, value: str) -> tuple[int, int]:
        """
        Make a ``Swift.String``.

        :return: its two words. The string is owned by the caller unless it is small enough to be immediate.
        """
        utf8 = value.encode()
        if len(utf8) <= STRING_SMALL_CAPACITY:
            discriminator = STRING_SMALL_ASCII if utf8.isascii() else STRING_SMALL_NON_ASCII
            raw = utf8.ljust(STRING_SMALL_CAPACITY, b"\0") + bytes([discriminator | len(utf8)])
            return struct.unpack("<QQ", raw)

        # The function is given the bytes and how many they are, so a zero byte is a byte as any other.
        word0, word1, _ = self.call(STRING_FROM_UTF8, utf8, len(utf8), ret=Tuple(UInt64, UInt64, Bool))
        return word0, word1

    @while_stopped("client")
    def decode_string(self, word0: int, word1: int) -> str:
        """
        Read a ``Swift.String`` given its two words. The string is not released.
        """
        if word1 & STRING_SMALL:
            count = (word1 >> 56) & 0xF
            return struct.pack("<QQ", word0, word1)[:count].decode()

        address = word1 & STRING_ADDRESS_MASK
        if word1 & STRING_COCOA:
            # A lazily bridged NSString.
            return self._read_nsstring(address)

        if word0 & STRING_TAIL_ALLOCATED:
            # Native storage, or a literal in the binary: the UTF-8 is at a fixed offset.
            return self.client.peek(address + STRING_NATIVE_BIAS, word0 & STRING_COUNT_MASK).decode()

        # Shared storage: let Foundation do it.
        nsstring = self.call(STRING_TO_NSSTRING, String((word0, word1)), ret=Pointer)
        return self._read_nsstring(nsstring)

    def _read_nsstring(self, nsstring: int) -> str:
        script = self._script()
        script.word(script.message(int(nsstring), "UTF8String"))
        script.word(script.message(int(nsstring), "lengthOfBytesUsingEncoding:", NS_UTF8_STRING_ENCODING))
        (utf8, length), _ = script.run()
        if not utf8:
            return ""

        return self.client.peek(utf8, length).decode()

    @while_stopped("client")
    def take_string(self, word0: int, word1: int) -> str:
        """
        Read a ``Swift.String`` the caller owns, and release it.
        """
        value = self.decode_string(word0, word1)
        if not word1 & (STRING_SMALL | STRING_IMMORTAL) and word1 & STRING_ADDRESS_MASK:
            self.client.symbols.swift_bridgeObjectRelease(word1)

        return value

    @while_stopped("client")
    def peek_string(self, address: int) -> str:
        """
        Read the ``Swift.String`` stored at an address.
        """
        return self.decode_string(*struct.unpack("<QQ", self.client.peek(address, 16)))

    # Types

    @while_stopped("client")
    def metadata(self, mangled_type: str) -> "Symbol":
        """
        Get the metadata of a type by its mangled name, without the ``$s`` prefix: ``Si`` (Int), ``SS``
        (String), ``SaySiG`` ([Int]), ``yp`` (Any), ``5MyApp7CounterC``.

        :return: Symbol of the type metadata
        """
        if mangled_type.startswith(("$s", "$S")):
            mangled_type = mangled_type[2:]

        cached = self._metadata_by_name.get(mangled_type)
        if cached is not None:
            return cached

        metadata = self.client.symbols.swift_getTypeByMangledNameInEnvironment(mangled_type, len(mangled_type), 0, 0)
        if metadata == 0:
            raise SymbolAbsentError(f"no Swift type has the mangled name {mangled_type!r}")

        self._metadata_by_name[mangled_type] = metadata
        return metadata

    @while_stopped("client")
    def type_name(self, metadata: Union[Metadata, int, str], qualified: bool = True) -> str:
        """
        :param metadata: the metadata of a type: Metadata, an address, or a mangled type name
        :param qualified: whether to include module names
        :return: the name of the type, as Swift prints it
        """
        address = self._as_metadata(metadata).address
        pointer, length = self.call("swift_getTypeName", Pointer(address), Bool(qualified), ret=Tuple(Pointer, Int))
        return self.client.peek(pointer, length).decode()

    @while_stopped("client")
    def dynamic_type(self, obj: int) -> "Symbol":
        """
        :param obj: a class instance
        :return: Symbol of the metadata of its dynamic type
        """
        return self.client.symbols.swift_getObjectType(obj)

    @while_stopped("client")
    def conformance(self, metadata: Union[Metadata, int, str], protocol: Address) -> Optional["Symbol"]:
        """
        Look up how a type conforms to a protocol, as needed to call a generic function with a constraint.

        :param metadata: the metadata of the type
        :param protocol: address of the protocol descriptor, or its symbol: ``$sSHMp`` is Hashable
        :return: Symbol of the witness table, or None if the type does not conform
        """
        address = self._as_metadata(metadata).address
        table = self.client.symbols.swift_conformsToProtocol(address, self.address_of(protocol))
        return table if table else None

    @while_stopped("client")
    def is_bridged(self, metadata: Union[Metadata, int, str]) -> bool:
        """
        Whether a type has an Objective-C counterpart its values convert to, as ``Date`` has ``NSDate`` and
        ``Array`` has ``NSArray``: the types that conform to ``_ObjectiveCBridgeable``.

        :param metadata: the metadata of the type
        """
        address = self._as_metadata(metadata).address
        bridged = self._bridged.get(address)
        if bridged is None:
            bridged = self._bridged[address] = self.conformance(address, OBJC_BRIDGEABLE) is not None

        return bridged

    @while_stopped("client")
    def describe(self, address: int, metadata: Union[Metadata, int, str], reflecting: bool = False) -> str:
        """
        Describe any Swift value, as ``print`` does.

        :param address: where the value is in memory
        :param metadata: metadata of its type
        :param reflecting: use ``String(reflecting:)``, as ``debugPrint`` does
        """
        return self._describe(SwiftValue._at(self, address, self._as_metadata(metadata)), reflecting)

    def _describe(self, value: SwiftValue, reflecting: bool = False) -> str:
        """Describe a value in one evaluation: it is copied, and the initializer of the String consumes the copy."""
        script = self._script()
        builder = CallBuilder(script, STRING_REFLECTING if reflecting else STRING_DESCRIBING)
        builder.add_pointer(value._copy_in(script))
        builder.add_address(value.metadata.address)
        builder.finish(String.leaves)

        (word0, word1, _), _ = script.run()
        return self.take_string(word0, word1)

    def strip(self, pointer: int) -> int:
        """Remove the pointer authentication bits of a pointer read from memory."""
        fix = getattr(self.client.process, "FixAddress", None)
        if fix is not None:
            return fix(pointer)

        return pointer & ADDRESS_MASK

    @while_stopped("client")
    def type_by_mangled_name(
        self, name: Union[int, str], length: int, context: int = 0, generic_arguments: int = 0
    ) -> Optional[Metadata]:
        """
        Look a type up by a mangled name that may refer to the generic parameters of a type, as the names in
        reflection metadata do.

        :param name: the mangled name, or the address of one in the memory of the process, which may hold
            symbolic references
        :param length: the length of the name
        :param context: descriptor of the type the name is relative to, for its generic parameters
        :param generic_arguments: address of what those parameters are bound to
        :return: Metadata, or None if the runtime does not know the type
        """
        key = (name, context, generic_arguments)
        found = self._types_in_context.get(key)
        if found is None:
            metadata = self.client.symbols.swift_getTypeByMangledNameInContext(name, length, context, generic_arguments)
            if not metadata:
                # Not remembered: the image that defines the type may be loaded later.
                return None

            found = self._types_in_context[key] = Metadata(self, metadata)

        return found

    # Values

    @while_stopped("client")
    def value_at(self, address: int, metadata: Union[Metadata, int, str]) -> SwiftValue:
        """
        Get a Swift value that is in the process: a global, a local, a part of something else.

        :param address: where the value is
        :param metadata: the metadata of its type: Metadata, an address, or a mangled type name such as
            ``'5MyApp5PointV'``
        :return: the value, whose members are read and set where it is
        """
        return SwiftValue._at(self, address, self._as_metadata(metadata))

    def _as_metadata(self, metadata: Union[Metadata, int, str]) -> Metadata:
        if isinstance(metadata, Metadata):
            return metadata

        if isinstance(metadata, str):
            metadata = self.metadata(metadata)

        return Metadata(self, int(metadata))

    @while_stopped("client")
    def copy(self, address: int, metadata: Union[Metadata, int, str]) -> SwiftValue:
        """
        Copy a Swift value that is in the process, retaining what it refers to.

        :param address: where the value is
        :param metadata: the metadata of its type
        :return: the copy, which Hilda holds
        """
        metadata = self._as_metadata(metadata)
        return SwiftValue._held(self, SwiftValue._at(self, address, metadata)._copy(), metadata, owned=True)

    @while_stopped("client")
    def destroy(self, address: int, metadata: Union[Metadata, int, str]) -> None:
        """
        Destroy the Swift value at an address, releasing what it refers to. The memory itself is not freed.
        """
        metadata = self._as_metadata(metadata)
        if not metadata.is_pod:
            self.client.symbol(metadata.value_witness(VWT_DESTROY))(int(address), metadata.address)

    @while_stopped("client")
    def read(self, address: int, metadata: Union[Metadata, int, str]) -> Any:
        """
        Convert the Swift value at an address to Python. The memory keeps the value: nothing is released.

        :param metadata: the metadata of its type
        :return: a Python value if the type has an equivalent: a number, a ``str``, None for nil, a tuple,
            the wrapper of an object. A SwiftValue that is where the value is otherwise.
        """
        return SwiftValue._at(self, address, self._as_metadata(metadata))._python()

    @while_stopped("client")
    def is_class_existential(self, metadata: Union[Metadata, int, str]) -> bool:
        """Whether a type is a protocol type that only classes conform to, ``AnyObject`` included."""
        return self._as_metadata(metadata).is_class_existential

    @while_stopped("client")
    def holds_object(self, metadata: Union[Metadata, int, str]) -> bool:
        """Whether a value of a type is an instance of a Swift class, for all its declaration says."""
        metadata = self._as_metadata(metadata)
        if metadata.kind == MetadataKind.OPTIONAL:
            return self.holds_object(metadata.generic_argument(0))

        return metadata.kind == MetadataKind.CLASS or self.is_class_existential(metadata)

    @while_stopped("client")
    def is_reference(self, metadata: Union[Metadata, int, str]) -> bool:
        """
        Whether a value of a type is a reference to an object, which whoever consumes the value releases: an
        instance of a class, Swift or not, an optional of one, a protocol type only classes conform to, an
        ``Error``.
        """
        metadata = self._as_metadata(metadata)
        if metadata.kind == MetadataKind.OPTIONAL:
            return self.is_reference(metadata.generic_argument(0))

        if metadata.kind == MetadataKind.EXISTENTIAL:
            # Any other protocol type holds its value in a box, and is passed by address.
            return not lower(self, metadata).indirect

        return lower(self, metadata) is Object

    @while_stopped("client")
    def retain(self, value: Any, metadata: Union[Metadata, int, str]) -> None:
        """
        Add a reference to the object a value is, when its type is a reference to one. A callee that
        consumes the value, or the memory the value is stored in, then has a reference of its own.

        :param value: the object; with its witness tables for a protocol type; None for nil
        :param metadata: the metadata of the type of the value
        """
        if not self.is_reference(metadata):
            return

        pointer: Any = value[0] if isinstance(value, tuple) else value
        if isinstance(pointer, int) and not isinstance(pointer, bool) and pointer:
            self.client.symbols.swift_unknownObjectRetain(int(pointer))

    def wrap(self, value: Any, metadata: Union[Metadata, int, str]) -> Any:
        """
        Give a value that was read out of registers or out of memory as the wrapper of an object, when its
        type says it is one: a Swift class, an optional of one, ``AnyObject`` or a protocol only classes
        conform to. A value of an Objective-C class stays a Symbol, as everything Objective-C returns in
        Hilda does.

        :param value: what the type converts to: the object; with its witness tables for a protocol type
        :param metadata: the metadata of the type of the value
        """
        if not self.holds_object(metadata):
            return value

        # A protocol type comes with the witness tables of the object: the object says them again when asked.
        pointer = value[0] if isinstance(value, tuple) else value
        return self.symbol(pointer) if pointer else None

    @while_stopped("client")
    def existential(self, obj: int, metadata: Union[Metadata, int, str]) -> tuple[int, ...]:
        """
        :param obj: an instance of a class
        :param metadata: the metadata of a protocol type only classes conform to
        :return: what a value of that type is: the object, and its witness table for each protocol
        :raise TypeError: the class of the object does not conform to one of the protocols
        """
        metadata = self._as_metadata(metadata)
        tables: list[int] = []
        if metadata.existential_witness_tables:
            dynamic_type = self.dynamic_type(obj)
            for protocol in metadata.existential_protocols:
                table = self.conformance(dynamic_type, protocol)
                if table is None:
                    raise ArgumentError(f"{self.type_name(dynamic_type)} does not conform to {metadata.name}")

                tables.append(int(table))

        return (int(obj), *tables)

    @while_stopped("client")
    def enum_case(self, address: Union[int, bytes], metadata: Union[Metadata, int, str]) -> str:
        """
        :param address: where a value of an enum is, or the bytes of one
        :param metadata: the metadata of the enum
        :return: the name of the case the value holds; ``some`` or ``none`` for an Optional
        """
        metadata = self._as_metadata(metadata)
        if metadata.kind == MetadataKind.OPTIONAL:
            payload = metadata.generic_argument(0)
            get_tag = payload.value_witness(VWT_GET_ENUM_TAG_SINGLE_PAYLOAD)
            # An optional has one case besides its payload, which a tag other than 0 says it holds.
            tag = self.call(get_tag, address, UInt32(1), Pointer(payload.address), ret=UInt32)
            return "none" if tag else "some"

        if metadata.kind != MetadataKind.ENUM:
            raise TypeError(f"{metadata.name} is not an enum")

        tag = self.call(metadata.value_witness(VWT_GET_ENUM_TAG), address, Pointer(metadata.address), ret=UInt32)
        cases = metadata.descriptor.fields
        return cases[tag].name if tag < len(cases) else f"case{tag}"

    @while_stopped("client")
    def from_python(self, value: Any, metadata: Union[Metadata, int, str]) -> SwiftValue:
        """
        Make a Swift value out of a Python one through its Objective-C counterpart: a list as an Array, a dict
        as a Dictionary, and whatever else ``p.ns()`` takes and the Swift type bridges from.

        :param metadata: the metadata of the Swift type to make, or its mangled name: ``'SaySiG'`` is [Int]
        :raise TypeError: the Swift type does not bridge from what the Python value converts to
        :return: the value, which Hilda holds
        """
        metadata = self._as_metadata(metadata)
        source = struct.pack("<Q", int(self.client.ns(value)))
        made = self._dynamic_cast(source, self._as_metadata("yXl"), metadata)

        if made is None:
            raise ArgumentError(f"cannot make a {metadata.name} out of {value!r}")

        return made

    @while_stopped("client")
    def cast(self, value: Union[SwiftValue, SwiftSymbol], metadata: Union[Metadata, int, str]) -> SwiftValue:
        """
        Convert a value to another type the way ``as?`` does. That is how a value becomes an ``Any`` or a
        value of a protocol type, which keep it in a box of their own.

        :param value: a value, or an instance of a Swift class
        :param metadata: the metadata of the type to convert to
        :raise TypeError: the value cannot be of that type
        :return: the converted value, which Hilda holds
        """
        metadata = self._as_metadata(metadata)
        if isinstance(value, SwiftValue):
            converted = self._dynamic_cast(value._source(), value.metadata, metadata)
        else:
            converted = self._dynamic_cast(struct.pack("<Q", int(value)), value.metadata, metadata)

        if converted is None:
            raise ArgumentError(f"a {value.metadata.name} cannot be a {metadata.name}")

        return converted

    def _dynamic_cast(
        self, source: Union[bytes, int], source_metadata: Metadata, metadata: Metadata
    ) -> Optional[SwiftValue]:
        """
        Cast a copy of a value to another type. None if the value is not of that type.

        :param source: the bytes of the value, or its address
        """
        script = self._script()
        source = script.buffer(source) if isinstance(source, bytes) else int(source)
        movable = metadata.is_bitwise_takable
        if movable:
            destination = script.buffer(bytes(metadata.stride), read_back=True)
        else:
            # The value stays where it is made: in a block of its own, which is freed if there is no value.
            destination = script.variable(script.call("calloc", 1, metadata.stride))

        # swift_dynamicCast(dest, src, srcType, targetType, flags): 0 is a conditional cast of a copy.
        cast = script.call("swift_dynamicCast", destination, source, source_metadata.address, metadata.address, 0)
        done = script.variable(f"{cast} & 0xff")
        if not movable:
            script.do(f"if (!{done}) {script.call('free', destination)};")
            script.word(destination)

        script.word(done)
        scalars, made = script.run()

        if not scalars[-1]:
            return None

        if not movable:
            return SwiftValue._in_block(self, scalars[0], metadata)

        return SwiftValue._held(self, made[0][: metadata.size], metadata, owned=True)

    @while_stopped("client")
    def write(self, address: int, metadata: Union[Metadata, int, str], value: Any) -> None:
        """
        Store a Python value as the Swift value at an address. What was there is overwritten, not released.

        :param metadata: the metadata of the type of the value
        """
        metadata = self._as_metadata(metadata)
        type_ = lower(self, metadata)

        if isinstance(value, SwiftValue):
            # The memory gets a copy with references of its own.
            data = value._copy()
            if data:
                self.client.poke(address, data)

            return

        if type_.indirect:
            raise TypeError(f"{metadata.name} has no Python equivalent to store")

        if self.is_class_existential(metadata) and isinstance(value, int) and not isinstance(value, bool):
            # An object for a protocol type: it is stored with its witness tables.
            value = self.existential(value, metadata)
            value = value if len(value) > 1 else value[0]

        # The memory gets a reference of its own to an object.
        self.retain(value, metadata)
        self.client.poke(address, type_.pack(self, value))

    def symbol(self, address: int) -> SwiftSymbol:
        """
        :param address: an instance of a Swift class
        :return: a wrapper whose attributes are the properties and methods of the instance
        """
        return SwiftSymbol.create(int(address), self.client)

    # Images

    @staticmethod
    def _image_key(module: Any) -> str:
        return module.GetUUIDString() or module.file.fullpath

    @staticmethod
    def _image_path(module: Any) -> str:
        platform = module.GetPlatformFileSpec()
        return (platform.fullpath if platform.IsValid() else None) or module.file.fullpath or ""

    def image(self, name: Any) -> Any:
        """
        Get a loaded image by the name of its file or of its Swift module: ``Foundation``, ``Swift``,
        ``_Concurrency``, ``MyApp``.

        :return: lldb.SBModule
        :raise SymbolAbsentError: no such image is loaded
        """
        if isinstance(name, lldb.SBModule):
            return name

        names = {name, f"lib{name}.dylib", f"libswift{name}.dylib"}
        if name == "Swift":
            names.add("libswiftCore.dylib")

        for module in self.client.target.modules:
            if module.file.basename in names:
                return module

        raise SymbolAbsentError(f"no image named {name} is loaded")

    def _program_images(self) -> list[Any]:
        """The images that are not part of the system: the program and what it brings along."""
        return [m for m in self.client.target.modules if not self._image_path(m).startswith(SYSTEM_PREFIXES)]

    def _images(self, image: Any = None, module: Optional[str] = None) -> list[Any]:
        """The images to search: the one asked for, or that of a module and those of the program."""
        if image is not None:
            return [self.image(image)]

        images: list[Any] = []
        if module is not None:
            with contextlib.suppress(SymbolAbsentError):
                images.append(self.image(module))

        keys = {self._image_key(m) for m in images}
        images.extend(m for m in self._program_images() if self._image_key(m) not in keys)
        return images

    def _imported_images(self) -> list[Any]:
        """The images of the standard library and of ``extension_images`` that are loaded."""
        images: dict[str, Any] = {}
        for name in ("Swift", *self.extension_images):
            with contextlib.suppress(SymbolAbsentError):
                image = self.image(name)
                images.setdefault(self._image_key(image), image)

        return list(images.values())

    def _section(self, module: Any, name: str) -> Optional[tuple[int, int]]:
        """(address, size) of a section of an image, or None."""
        key = self._image_key(module)
        if key not in self._image_sections:
            sections: dict[str, tuple[int, int]] = {}
            pending = list(module.sections)

            while pending:
                section = pending.pop()
                pending.extend(section.GetSubSectionAtIndex(i) for i in range(section.GetNumSubSections()))
                address = section.GetLoadAddress(self.client.target)
                if section.GetName() and address != lldb.LLDB_INVALID_ADDRESS:
                    sections[section.GetName()] = (address, section.GetByteSize())

            self._image_sections[key] = sections

        return self._image_sections[key].get(name)

    def _records(self, module: Any, kind: str) -> list[Any]:
        """What an image lists in its ``types``, ``protocols`` or ``conformances`` sections."""
        key = (self._image_key(module), kind)
        if key not in self._image_records:
            names = {
                "types": TYPES_SECTIONS,
                "protocols": (PROTOCOLS_SECTION,),
                "conformances": (CONFORMANCES_SECTION,),
            }

            found: list[Any] = []
            for name in names[kind]:
                section = self._section(module, name)
                if section is not None:
                    found.extend((conformances if kind == "conformances" else records)(self, *section))

            self._image_records[key] = found

        return self._image_records[key]

    # Functions and types

    @while_stopped("client")
    def __getitem__(self, name: Union[str, int]) -> Union[SwiftNominal, SwiftFunction, SwiftMethodGroup]:
        """
        Get a Swift type or function by name: ``p.swift['Foundation.URL']``, ``p.swift['MyApp.addInts']``.

        A name is tried as a type first, the way :meth:`get_type` takes it, and then as a function, the way
        :meth:`function` does. A mangled symbol name (``$s...``), a name with argument labels and a name that
        ends in ``.getter`` or ``.setter`` are only ever functions.

        :param name: the name, as Swift writes it or mangled; or the Symbol or the address of a function
        :return: a SwiftNominal for a type; a SwiftFunction or a SwiftMethodGroup for a function
        :raise SymbolAbsentError: nothing has that name
        """
        if not isinstance(name, str):
            return self.function(name)

        key = (name, tuple(self.extension_images))
        cached = self._named.get(key)
        if cached is not None:
            return cached

        only_function = demangler.is_swift_symbol(name) or "(" in name or _parse_name(name)[2] is not None
        if only_function:
            found = self.function(name)
        else:
            # A generic type without its arguments raises TypeError: the name is right, so it is not a function.
            try:
                found = self.get_type(name)
            except (SymbolAbsentError, EvaluatingExpressionError) as no_type:
                try:
                    found = self.function(name)
                except SymbolAbsentError:
                    raise SymbolAbsentError(f"no Swift function is named {name}, and {no_type}") from None

        self._named[key] = found
        return found

    @while_stopped("client")
    def function(self, function: Address, image: Any = None) -> Union[SwiftFunction, SwiftMethodGroup]:
        """
        Get a Swift function that is called with Python values.

        :param function: the name of the function, mangled (``$s5MyApp7addIntsyS2i_SitF``) or as Swift writes
            it (``MyApp.addInts``, ``Foundation.URL.init(fileURLWithPath:)``, ``Counter.greet``); or its
            Symbol; or its address
        :param image: for a name as Swift writes it, the image to search; see :meth:`functions`
        :return: the SwiftFunction; a SwiftMethodGroup that picks by the arguments when the name fits several
        :raise SymbolAbsentError: nothing has that name
        :raise hilda.swift.signature.UnsupportedSymbolError: the symbol is not a function with a known signature
        """
        if isinstance(function, str) and not demangler.is_swift_symbol(function):
            found = self.functions(function, image)
            if not found:
                raise SymbolAbsentError(f"no Swift function is named {function}")

            return found[0] if len(found) == 1 else SwiftMethodGroup(function, found, None)

        if isinstance(function, str):
            mangled, address = function, self.address_of(function)
        else:
            address = self.address_of(function)
            lldb_symbol = self.client.symbol(address).lldb_symbol
            mangled = lldb_symbol.GetMangledName() if lldb_symbol is not None else None
            if not mangled:
                raise UnsupportedSymbolError(f"no symbol at 0x{address:x} to read a signature from")

        if self._functions.get(mangled) is None:
            (tree,) = demangler.demangle_trees([mangled])
            signature = parse_signature(tree)
            self._functions[mangled] = SwiftFunction(self, address, mangled, signature, self.demangle(mangled))

        return self._functions[mangled]

    @while_stopped("client")
    def functions(self, name: str, image: Any = None) -> list[SwiftFunction]:
        """
        Find Swift functions by name, as Swift writes it.

        The name is the end of the full name of the declaration: ``greet``, ``Counter.greet`` and
        ``MyApp.Counter.greet`` all find the method. Argument labels narrow it down to one overload,
        ``Foundation.URL.init(fileURLWithPath:)``; ``.getter`` or ``.setter`` to one accessor of a property.

        A member is looked for in the image that defines its type, in the images of the program, and in
        ``extension_images``. A global function is looked for in the image of its module and in the images
        of the program.

        :param image: the only image to search, by name
        :return: SwiftFunction of each function the symbol table has under that name
        """
        path, labels, accessor = _parse_name(name)
        candidates = None
        if image is None:
            # A member of a type the start of the name gives.
            for split in range(len(path) - 1, 0, -1):
                try:
                    nominal = self.get_type(".".join(path[:split]))
                except (SymbolAbsentError, TypeError):
                    continue

                candidates = self.members(nominal.metadata)
                break

        if candidates is None:
            candidates = self._functions_named(path[-1], self._images(image, path[0] if len(path) > 1 else None))

        found = [
            function
            for function in candidates
            if function.path[-len(path) :] == path
            and (labels is None or function.labels == labels)
            and (accessor is None or function.signature.kind == accessor)
        ]

        # A dispatch thunk finds the override of the class of the instance: leave out the body it stands for.
        thunks = {function.mangled_name[: -len("Tj")] for function in found if function.signature.dispatch_thunk}

        # A class has two symbols for an initializer: leave out the one that does not allocate the instance.
        allocators = {(function.path, function.labels) for function in found if function.signature.kind == "allocator"}

        found = [
            function
            for function in found
            if function.mangled_name not in thunks
            and not (function.signature.kind == "constructor" and (function.path, function.labels) in allocators)
        ]

        return sorted(found, key=lambda function: function.signature.kind == "setter")

    def _functions_named(self, name: str, images: list[Any]) -> list[SwiftFunction]:
        """The functions of some images whose demangled name mentions a name."""
        needle = name if name == "init" else f".{name}"
        found: dict[str, tuple[int, str]] = {}

        for image in images:
            for mangled, address, demangled in self._symbols_of_image(image):
                if needle in demangled or demangled.startswith(name):
                    found[mangled] = (address, demangled)

        return self._make_functions(found)

    def _make_functions(self, found: dict[str, tuple[int, str]]) -> list[SwiftFunction]:
        """SwiftFunction of each symbol that is a function with a signature: mangled name to (address, demangled)."""
        functions: list[SwiftFunction] = []
        unknown = [mangled for mangled in found if mangled not in self._functions]

        for mangled, tree in zip(unknown, demangler.demangle_trees(unknown)):
            try:
                signature = parse_signature(tree)
            except UnsupportedSymbolError:
                self._functions[mangled] = None
                continue

            address, demangled = found[mangled]
            self._functions[mangled] = SwiftFunction(self, address, mangled, signature, demangled)

        for mangled in found:
            if self._functions.get(mangled) is not None:
                functions.append(self._functions[mangled])

        return functions

    @while_stopped("client")
    def get_type(self, name: str) -> SwiftNominal:
        """
        Get a Swift type.

        :param name: the name of a class, struct or enum, qualified (``MyApp.Counter``,
            ``Foundation.URL``) or not (``Counter``, ``URL``); or a mangled type name (``5MyApp3BoxVySiG``
            for ``Box<Int>``, ``SaySiG`` for ``[Int]``). A name without its module is looked for in the
            program, and then in the standard library and in ``extension_images``.
        :raise SymbolAbsentError: no type has that name, or several have it
        """
        components = name.split(".")
        if len(components) < 2:
            try:
                return SwiftNominal(self, self._as_metadata(name))
            except (SymbolAbsentError, EvaluatingExpressionError):
                if not name.isidentifier():
                    raise
        else:
            for candidate in mangle_candidates(components):
                try:
                    return SwiftNominal(self, Metadata(self, self.metadata(candidate)))
                except SymbolAbsentError:
                    continue

        # A private type, or a name that leaves the module out: look in the lists of types of the images. The
        # program comes first, as what a Swift file declares comes before what it imports.
        module = components[0] if len(components) > 1 else None
        found: list[ContextDescriptor] = []
        for images in (self._images(module=module), self._imported_images()):
            found = self._types_named(name, images)
            if found:
                break

        if not found:
            raise SymbolAbsentError(f"no Swift class, struct or enum is named {name}")

        if len(found) > 1:
            names = ", ".join(sorted(descriptor.qualified_name for descriptor in found))
            raise SymbolAbsentError(f"several Swift types are named {name}: {names}")

        return SwiftNominal(self, self._metadata_of_descriptor(found[0]))

    def _types_named(self, name: str, images: list[Any]) -> list[ContextDescriptor]:
        """The types of some images that a name without its module fits, the least nested ones only."""
        suffix = f".{name}"
        found: list[ContextDescriptor] = []
        for image in images:
            for descriptor in self._records(image, "types"):
                qualified = descriptor.qualified_name
                if (qualified == name or qualified.endswith(suffix)) and descriptor not in found:
                    found.append(descriptor)

        # `Data` is Foundation.Data, and not a type that another one nests under that name.
        depth = min((descriptor.qualified_name.count(".") for descriptor in found), default=0)
        return [descriptor for descriptor in found if descriptor.qualified_name.count(".") == depth]

    def _metadata_of_descriptor(self, descriptor: ContextDescriptor) -> Metadata:
        """The metadata of a type that is not generic, from the function its descriptor has for that."""
        if descriptor.is_generic:
            raise TypeError(
                f"{descriptor.qualified_name} is generic: give its mangled name with the arguments, like 5MyApp3BoxVySiG"
            )

        if not descriptor.access_function:
            raise SymbolAbsentError(f"{descriptor.qualified_name} has no metadata")

        # The argument is the request: 0 for complete metadata, waiting for it.
        return Metadata(self, self.strip(int(self.client.symbol(descriptor.access_function)(0))))

    @while_stopped("client")
    def types(self, image: Any = None) -> list[str]:
        """
        List the classes, structs and enums an image declares, private ones included, the way
        ``objc_getClassList`` lists classes.

        :param image: the name of the image, ``Foundation``; the images of the program if not given
        :return: their qualified names, sorted. Pass one to :meth:`get_type`.
        """
        images = self._images(image)
        return sorted({d.qualified_name for m in images for d in self._records(m, "types") if d.is_type})

    @while_stopped("client")
    def protocols(self, image: Any = None) -> list[str]:
        """
        List the protocols an image declares.

        :param image: the name of the image; the images of the program if not given
        :return: their qualified names, sorted
        """
        images = self._images(image)
        return sorted({d.qualified_name for m in images for d in self._records(m, "protocols")})

    @while_stopped("client")
    def conformances(self, type_: Union[SwiftNominal, SwiftSymbol, SwiftValue, Metadata, int, str]) -> list[str]:
        """
        List the protocols a type is declared to conform to, in the image that defines the type, in the
        images of the program and in ``extension_images``. What it inherits from a superclass is not listed.

        :param type_: a type, an instance of a class or a value, for its type; or the metadata of a class,
            struct or enum
        :return: the qualified names of the protocols
        """
        if isinstance(type_, (SwiftNominal, SwiftSymbol, SwiftValue)):
            metadata = type_.metadata
        else:
            metadata = self._as_metadata(type_)

        descriptor = metadata.descriptor
        if descriptor is None:
            return []

        names: list[str] = []
        for image in self._images_of(descriptor):
            for conformance in self._records(image, "conformances"):
                if conformance.type == descriptor and conformance.protocol is not None:
                    name = conformance.protocol.qualified_name
                    if name not in names:
                        names.append(name)

        return names

    def _images_of(self, descriptor: ContextDescriptor) -> list[Any]:
        """The images that may add to a type: the one that defines it, those of the program, ``extension_images``."""
        images: list[Any] = []
        defining = self.client.target.ResolveLoadAddress(descriptor.address).module
        if defining is not None and defining.IsValid():
            images.append(defining)

        images.extend(self._program_images())
        for name in self.extension_images:
            with contextlib.suppress(SymbolAbsentError):
                images.append(self.image(name))

        unique: dict[str, Any] = {}
        for image in images:
            unique.setdefault(self._image_key(image), image)

        return list(unique.values())

    def symbol_name(self, address: int) -> Optional[str]:
        """The demangled name of the symbol that starts at an address, or None."""
        resolved = self.client.target.ResolveLoadAddress(int(address))
        symbol = resolved.symbol
        if symbol is None or not symbol.IsValid():
            return None

        if symbol.addr.GetLoadAddress(self.client.target) != int(address):
            return None

        return symbol.GetName()

    def _symbols_of_image(self, module: Any) -> list[tuple[str, int, str]]:
        """(mangled name, address, demangled name) of the Swift symbols an image defines."""
        key = self._image_key(module)
        if key not in self._image_symbols:
            symbols: list[tuple[str, int, str]] = []
            for symbol in module.symbols:
                mangled = symbol.GetMangledName()
                if not demangler.is_swift_symbol(mangled) or "." in mangled:
                    continue

                if symbol.GetType() == lldb.eSymbolTypeTrampoline:
                    # The stub of a function imported from another image.
                    continue

                address = symbol.addr.GetLoadAddress(self.client.target)
                if address != lldb.LLDB_INVALID_ADDRESS:
                    symbols.append((mangled, address, symbol.GetName() or ""))

            self._image_symbols[key] = symbols

        return self._image_symbols[key]

    @while_stopped("client")
    def members(self, metadata: Union[Metadata, int, str]) -> list[SwiftFunction]:
        """
        List the functions the symbol table has for a type: its methods, accessors and initializers, from the
        image that defines the type, from the images of the program and from ``extension_images``.

        :param metadata: the metadata of a class, struct or enum
        :return: SwiftFunction of each
        """
        metadata = self._as_metadata(metadata)
        descriptor = metadata.descriptor
        if descriptor is None:
            return []

        key = (descriptor.address, tuple(self.extension_images))
        if key in self._members:
            return self._members[key]

        functions: list[SwiftFunction] = []
        mangled_type = mangle_descriptor(descriptor)
        if mangled_type is not None:
            prefixes = ("$s" + mangled_type, "_$s" + mangled_type)
            found: dict[str, tuple[int, str]] = {}
            for image in self._images_of(descriptor):
                for mangled, address, demangled in self._symbols_of_image(image):
                    if mangled.startswith(prefixes):
                        found[mangled] = (address, demangled)

            for function in self._make_functions(found):
                context = function.signature.context
                if context is not None and qualified_name(context) == descriptor.qualified_name:
                    functions.append(function)

        self._members[key] = functions
        return functions

    # Names

    def demangle(self, name: str, simplified: bool = False) -> str:
        """
        Demangle a Swift symbol name.
        """
        return demangler.demangle([name], simplified=simplified)[0]
