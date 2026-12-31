# Swift

Guide: [Swift support](https://doronz88.github.io/hilda/latest/hilda-swift-support/index.md). Background: [The Swift ABI, for a debugger](https://doronz88.github.io/hilda/latest/swift-abi/index.md).

## SwiftSupport

## hilda.swift.client

Swift support for :class:`hilda.hilda_client.HildaClient`, exposed as `p.swift`.

`SwiftSupport` finds Swift types and functions by name, calls functions, and reads, makes and converts Swift values. Under the calls by name is :meth:`SwiftSupport.call`, which is given the address of a function and the ABI shape of its parameters and result; `docs/swift-abi/index.md` explains what its caller has to say and why.

### SwiftSupport

Calls Swift functions and converts Swift values in the debugged process.

Source code in `hilda/swift/client.py`

```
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
```

#### reload

```
reload() -> None
```

Forget what was read about the types, the functions and the images of the process, so that it is read again. An image the process loads may add types, and members and conformances to the types that were already looked at.

`extension_images` and what `resilience` was told are kept. So is what a SwiftSymbol has read about its class, which its own `reload()` forgets.

Source code in `hilda/swift/client.py`

```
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
```

#### call

```
call(function: Address, *args: Any, ret: Optional[SwiftType] = Pointer, context: Optional[Union[int, bytes, bytearray, Tagged, InOut]] = None, throws: bool = False) -> Any
```

Call a Swift function.

Arguments are given in the order of the lowered signature: the declared parameters, then the type metadata and the witness tables of a generic function. A Python value is passed as the Swift type it looks like (`bool` as Bool, `int` as Int, `float` as Double, `str` as String, a tuple as a struct of its items, `bytes` by address); tag it to say otherwise: `swift.Int32(5)`, `swift.Indirect(swift.Int)(5)`. A `swift.InOut` is passed by address too, and holds what the function left there once the call is over, also when the function threw.

Nothing stays allocated for the call, and a String result is released once it is decoded. Nothing else is released: a String made for an argument and an object the function returns stay allocated, which is harmless; releasing what the callee consumed would not be. A call is also when what the values Hilda held referred to is released, once their Python objects are gone.

Parameters:

| Name       | Type                                                    | Description                                                                                                                                                                                                                                            | Default    |
| ---------- | ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------- |
| `function` | `Address`                                               | address of the function, or its mangled name                                                                                                                                                                                                           | *required* |
| `args`     | `Any`                                                   | arguments                                                                                                                                                                                                                                              | `()`       |
| `ret`      | `Optional[SwiftType]`                                   | type of the result; None or swift.Void for none. By default one word, as a Symbol.                                                                                                                                                                     | `Pointer`  |
| `context`  | `Optional[Union[int, bytes, bytearray, Tagged, InOut]]` | value of the context register: self of a method on a class, the address of self for a method of a struct or an enum, the metatype for a class method. bytes are copied to a temporary and their address is passed; so is an InOut, which is read back. | `None`     |
| `throws`   | `bool`                                                  | whether the function is declared throws                                                                                                                                                                                                                | `False`    |

Returns:

| Type  | Description                  |
| ----- | ---------------------------- |
| `Any` | the result, converted by ret |

Raises:

| Type                          | Description        |
| ----------------------------- | ------------------ |
| `hilda.exceptions.SwiftError` | the function threw |

Source code in `hilda/swift/client.py`

```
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
```

#### address_of

```
address_of(function: Address) -> int
```

Parameters:

| Name       | Type      | Description                                                            | Default    |
| ---------- | --------- | ---------------------------------------------------------------------- | ---------- |
| `function` | `Address` | an address, or the name of a symbol (a mangled Swift name or a C name) | *required* |

Returns:

| Type  | Description |
| ----- | ----------- |
| `int` | the address |

Source code in `hilda/swift/client.py`

```
def address_of(self, function: Address) -> int:
    """
    :param function: an address, or the name of a symbol (a mangled Swift name or a C name)
    :return: the address
    """
    if isinstance(function, str):
        return int(self.client.symbols[function])

    return int(function) & 0xFFFFFFFFFFFFFFFF
```

#### new_string

```
new_string(value: str) -> tuple[int, int]
```

Make a `Swift.String`.

Returns:

| Type              | Description                                                                                 |
| ----------------- | ------------------------------------------------------------------------------------------- |
| `tuple[int, int]` | its two words. The string is owned by the caller unless it is small enough to be immediate. |

Source code in `hilda/swift/client.py`

```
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
```

#### decode_string

```
decode_string(word0: int, word1: int) -> str
```

Read a `Swift.String` given its two words. The string is not released.

Source code in `hilda/swift/client.py`

```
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
```

#### take_string

```
take_string(word0: int, word1: int) -> str
```

Read a `Swift.String` the caller owns, and release it.

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def take_string(self, word0: int, word1: int) -> str:
    """
    Read a ``Swift.String`` the caller owns, and release it.
    """
    value = self.decode_string(word0, word1)
    if not word1 & (STRING_SMALL | STRING_IMMORTAL) and word1 & STRING_ADDRESS_MASK:
        self.client.symbols.swift_bridgeObjectRelease(word1)

    return value
```

#### peek_string

```
peek_string(address: int) -> str
```

Read the `Swift.String` stored at an address.

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def peek_string(self, address: int) -> str:
    """
    Read the ``Swift.String`` stored at an address.
    """
    return self.decode_string(*struct.unpack("<QQ", self.client.peek(address, 16)))
```

#### metadata

```
metadata(mangled_type: str) -> Symbol
```

Get the metadata of a type by its mangled name, without the `$s` prefix: `Si` (Int), `SS` (String), `SaySiG` ([Int]), `yp` (Any), `5MyApp7CounterC`.

Returns:

| Type     | Description                 |
| -------- | --------------------------- |
| `Symbol` | Symbol of the type metadata |

Source code in `hilda/swift/client.py`

```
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
```

#### type_name

```
type_name(metadata: Union[Metadata, int, str], qualified: bool = True) -> str
```

Parameters:

| Name        | Type                        | Description                                                          | Default    |
| ----------- | --------------------------- | -------------------------------------------------------------------- | ---------- |
| `metadata`  | `Union[Metadata, int, str]` | the metadata of a type: Metadata, an address, or a mangled type name | *required* |
| `qualified` | `bool`                      | whether to include module names                                      | `True`     |

Returns:

| Type  | Description                              |
| ----- | ---------------------------------------- |
| `str` | the name of the type, as Swift prints it |

Source code in `hilda/swift/client.py`

```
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
```

#### dynamic_type

```
dynamic_type(obj: int) -> Symbol
```

Parameters:

| Name  | Type  | Description      | Default    |
| ----- | ----- | ---------------- | ---------- |
| `obj` | `int` | a class instance | *required* |

Returns:

| Type     | Description                                |
| -------- | ------------------------------------------ |
| `Symbol` | Symbol of the metadata of its dynamic type |

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def dynamic_type(self, obj: int) -> "Symbol":
    """
    :param obj: a class instance
    :return: Symbol of the metadata of its dynamic type
    """
    return self.client.symbols.swift_getObjectType(obj)
```

#### conformance

```
conformance(metadata: Union[Metadata, int, str], protocol: Address) -> Optional[Symbol]
```

Look up how a type conforms to a protocol, as needed to call a generic function with a constraint.

Parameters:

| Name       | Type                        | Description                                                           | Default    |
| ---------- | --------------------------- | --------------------------------------------------------------------- | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the type                                              | *required* |
| `protocol` | `Address`                   | address of the protocol descriptor, or its symbol: $sSHMp is Hashable | *required* |

Returns:

| Type               | Description                                                       |
| ------------------ | ----------------------------------------------------------------- |
| `Optional[Symbol]` | Symbol of the witness table, or None if the type does not conform |

Source code in `hilda/swift/client.py`

```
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
```

#### is_bridged

```
is_bridged(metadata: Union[Metadata, int, str]) -> bool
```

Whether a type has an Objective-C counterpart its values convert to, as `Date` has `NSDate` and `Array` has `NSArray`: the types that conform to `_ObjectiveCBridgeable`.

Parameters:

| Name       | Type                        | Description              | Default    |
| ---------- | --------------------------- | ------------------------ | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the type | *required* |

Source code in `hilda/swift/client.py`

```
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
```

#### describe

```
describe(address: int, metadata: Union[Metadata, int, str], reflecting: bool = False) -> str
```

Describe any Swift value, as `print` does.

Parameters:

| Name         | Type                        | Description                                 | Default    |
| ------------ | --------------------------- | ------------------------------------------- | ---------- |
| `address`    | `int`                       | where the value is in memory                | *required* |
| `metadata`   | `Union[Metadata, int, str]` | metadata of its type                        | *required* |
| `reflecting` | `bool`                      | use String(reflecting:), as debugPrint does | `False`    |

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def describe(self, address: int, metadata: Union[Metadata, int, str], reflecting: bool = False) -> str:
    """
    Describe any Swift value, as ``print`` does.

    :param address: where the value is in memory
    :param metadata: metadata of its type
    :param reflecting: use ``String(reflecting:)``, as ``debugPrint`` does
    """
    return self._describe(SwiftValue._at(self, address, self._as_metadata(metadata)), reflecting)
```

#### strip

```
strip(pointer: int) -> int
```

Remove the pointer authentication bits of a pointer read from memory.

Source code in `hilda/swift/client.py`

```
def strip(self, pointer: int) -> int:
    """Remove the pointer authentication bits of a pointer read from memory."""
    fix = getattr(self.client.process, "FixAddress", None)
    if fix is not None:
        return fix(pointer)

    return pointer & ADDRESS_MASK
```

#### type_by_mangled_name

```
type_by_mangled_name(name: Union[int, str], length: int, context: int = 0, generic_arguments: int = 0) -> Optional[Metadata]
```

Look a type up by a mangled name that may refer to the generic parameters of a type, as the names in reflection metadata do.

Parameters:

| Name                | Type              | Description                                                                                              | Default    |
| ------------------- | ----------------- | -------------------------------------------------------------------------------------------------------- | ---------- |
| `name`              | `Union[int, str]` | the mangled name, or the address of one in the memory of the process, which may hold symbolic references | *required* |
| `length`            | `int`             | the length of the name                                                                                   | *required* |
| `context`           | `int`             | descriptor of the type the name is relative to, for its generic parameters                               | `0`        |
| `generic_arguments` | `int`             | address of what those parameters are bound to                                                            | `0`        |

Returns:

| Type                 | Description                                             |
| -------------------- | ------------------------------------------------------- |
| `Optional[Metadata]` | Metadata, or None if the runtime does not know the type |

Source code in `hilda/swift/client.py`

```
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
```

#### value_at

```
value_at(address: int, metadata: Union[Metadata, int, str]) -> SwiftValue
```

Get a Swift value that is in the process: a global, a local, a part of something else.

Parameters:

| Name       | Type                        | Description                                                                                    | Default    |
| ---------- | --------------------------- | ---------------------------------------------------------------------------------------------- | ---------- |
| `address`  | `int`                       | where the value is                                                                             | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of its type: Metadata, an address, or a mangled type name such as '5MyApp5PointV' | *required* |

Returns:

| Type         | Description                                           |
| ------------ | ----------------------------------------------------- |
| `SwiftValue` | the value, whose members are read and set where it is |

Source code in `hilda/swift/client.py`

```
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
```

#### copy

```
copy(address: int, metadata: Union[Metadata, int, str]) -> SwiftValue
```

Copy a Swift value that is in the process, retaining what it refers to.

Parameters:

| Name       | Type                        | Description              | Default    |
| ---------- | --------------------------- | ------------------------ | ---------- |
| `address`  | `int`                       | where the value is       | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of its type | *required* |

Returns:

| Type         | Description                 |
| ------------ | --------------------------- |
| `SwiftValue` | the copy, which Hilda holds |

Source code in `hilda/swift/client.py`

```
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
```

#### destroy

```
destroy(address: int, metadata: Union[Metadata, int, str]) -> None
```

Destroy the Swift value at an address, releasing what it refers to. The memory itself is not freed.

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def destroy(self, address: int, metadata: Union[Metadata, int, str]) -> None:
    """
    Destroy the Swift value at an address, releasing what it refers to. The memory itself is not freed.
    """
    metadata = self._as_metadata(metadata)
    if not metadata.is_pod:
        self.client.symbol(metadata.value_witness(VWT_DESTROY))(int(address), metadata.address)
```

#### read

```
read(address: int, metadata: Union[Metadata, int, str]) -> Any
```

Convert the Swift value at an address to Python. The memory keeps the value: nothing is released.

Parameters:

| Name       | Type                        | Description              | Default    |
| ---------- | --------------------------- | ------------------------ | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of its type | *required* |

Returns:

| Type  | Description                                                                                                                                                        |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Any` | a Python value if the type has an equivalent: a number, a str, None for nil, a tuple, the wrapper of an object. A SwiftValue that is where the value is otherwise. |

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def read(self, address: int, metadata: Union[Metadata, int, str]) -> Any:
    """
    Convert the Swift value at an address to Python. The memory keeps the value: nothing is released.

    :param metadata: the metadata of its type
    :return: a Python value if the type has an equivalent: a number, a ``str``, None for nil, a tuple,
        the wrapper of an object. A SwiftValue that is where the value is otherwise.
    """
    return SwiftValue._at(self, address, self._as_metadata(metadata))._python()
```

#### is_class_existential

```
is_class_existential(metadata: Union[Metadata, int, str]) -> bool
```

Whether a type is a protocol type that only classes conform to, `AnyObject` included.

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def is_class_existential(self, metadata: Union[Metadata, int, str]) -> bool:
    """Whether a type is a protocol type that only classes conform to, ``AnyObject`` included."""
    return self._as_metadata(metadata).is_class_existential
```

#### holds_object

```
holds_object(metadata: Union[Metadata, int, str]) -> bool
```

Whether a value of a type is an instance of a Swift class, for all its declaration says.

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def holds_object(self, metadata: Union[Metadata, int, str]) -> bool:
    """Whether a value of a type is an instance of a Swift class, for all its declaration says."""
    metadata = self._as_metadata(metadata)
    if metadata.kind == MetadataKind.OPTIONAL:
        return self.holds_object(metadata.generic_argument(0))

    return metadata.kind == MetadataKind.CLASS or self.is_class_existential(metadata)
```

#### is_reference

```
is_reference(metadata: Union[Metadata, int, str]) -> bool
```

Whether a value of a type is a reference to an object, which whoever consumes the value releases: an instance of a class, Swift or not, an optional of one, a protocol type only classes conform to, an `Error`.

Source code in `hilda/swift/client.py`

```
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
```

#### retain

```
retain(value: Any, metadata: Union[Metadata, int, str]) -> None
```

Add a reference to the object a value is, when its type is a reference to one. A callee that consumes the value, or the memory the value is stored in, then has a reference of its own.

Parameters:

| Name       | Type                        | Description                                                           | Default    |
| ---------- | --------------------------- | --------------------------------------------------------------------- | ---------- |
| `value`    | `Any`                       | the object; with its witness tables for a protocol type; None for nil | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the type of the value                                 | *required* |

Source code in `hilda/swift/client.py`

```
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
```

#### wrap

```
wrap(value: Any, metadata: Union[Metadata, int, str]) -> Any
```

Give a value that was read out of registers or out of memory as the wrapper of an object, when its type says it is one: a Swift class, an optional of one, `AnyObject` or a protocol only classes conform to. A value of an Objective-C class stays a Symbol, as everything Objective-C returns in Hilda does.

Parameters:

| Name       | Type                        | Description                                                                        | Default    |
| ---------- | --------------------------- | ---------------------------------------------------------------------------------- | ---------- |
| `value`    | `Any`                       | what the type converts to: the object; with its witness tables for a protocol type | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the type of the value                                              | *required* |

Source code in `hilda/swift/client.py`

```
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
```

#### existential

```
existential(obj: int, metadata: Union[Metadata, int, str]) -> tuple[int, ...]
```

Parameters:

| Name       | Type                        | Description                                             | Default    |
| ---------- | --------------------------- | ------------------------------------------------------- | ---------- |
| `obj`      | `int`                       | an instance of a class                                  | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of a protocol type only classes conform to | *required* |

Returns:

| Type              | Description                                                                       |
| ----------------- | --------------------------------------------------------------------------------- |
| `tuple[int, ...]` | what a value of that type is: the object, and its witness table for each protocol |

Raises:

| Type        | Description                                                      |
| ----------- | ---------------------------------------------------------------- |
| `TypeError` | the class of the object does not conform to one of the protocols |

Source code in `hilda/swift/client.py`

```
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
```

#### enum_case

```
enum_case(address: Union[int, bytes], metadata: Union[Metadata, int, str]) -> str
```

Parameters:

| Name       | Type                        | Description                                      | Default    |
| ---------- | --------------------------- | ------------------------------------------------ | ---------- |
| `address`  | `Union[int, bytes]`         | where a value of an enum is, or the bytes of one | *required* |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the enum                         | *required* |

Returns:

| Type  | Description                                                        |
| ----- | ------------------------------------------------------------------ |
| `str` | the name of the case the value holds; some or none for an Optional |

Source code in `hilda/swift/client.py`

```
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
```

#### from_python

```
from_python(value: Any, metadata: Union[Metadata, int, str]) -> SwiftValue
```

Make a Swift value out of a Python one through its Objective-C counterpart: a list as an Array, a dict as a Dictionary, and whatever else `p.ns()` takes and the Swift type bridges from.

Parameters:

| Name       | Type                        | Description                                                                    | Default    |
| ---------- | --------------------------- | ------------------------------------------------------------------------------ | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the Swift type to make, or its mangled name: 'SaySiG' is [Int] | *required* |

Returns:

| Type         | Description                  |
| ------------ | ---------------------------- |
| `SwiftValue` | the value, which Hilda holds |

Raises:

| Type        | Description                                                           |
| ----------- | --------------------------------------------------------------------- |
| `TypeError` | the Swift type does not bridge from what the Python value converts to |

Source code in `hilda/swift/client.py`

```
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
```

#### cast

```
cast(value: Union[SwiftValue, SwiftSymbol], metadata: Union[Metadata, int, str]) -> SwiftValue
```

Convert a value to another type the way `as?` does. That is how a value becomes an `Any` or a value of a protocol type, which keep it in a box of their own.

Parameters:

| Name       | Type                             | Description                              | Default    |
| ---------- | -------------------------------- | ---------------------------------------- | ---------- |
| `value`    | `Union[SwiftValue, SwiftSymbol]` | a value, or an instance of a Swift class | *required* |
| `metadata` | `Union[Metadata, int, str]`      | the metadata of the type to convert to   | *required* |

Returns:

| Type         | Description                            |
| ------------ | -------------------------------------- |
| `SwiftValue` | the converted value, which Hilda holds |

Raises:

| Type        | Description                      |
| ----------- | -------------------------------- |
| `TypeError` | the value cannot be of that type |

Source code in `hilda/swift/client.py`

```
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
```

#### write

```
write(address: int, metadata: Union[Metadata, int, str], value: Any) -> None
```

Store a Python value as the Swift value at an address. What was there is overwritten, not released.

Parameters:

| Name       | Type                        | Description                           | Default    |
| ---------- | --------------------------- | ------------------------------------- | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of the type of the value | *required* |

Source code in `hilda/swift/client.py`

```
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
```

#### symbol

```
symbol(address: int) -> SwiftSymbol
```

Parameters:

| Name      | Type  | Description                  | Default    |
| --------- | ----- | ---------------------------- | ---------- |
| `address` | `int` | an instance of a Swift class | *required* |

Returns:

| Type          | Description                                                               |
| ------------- | ------------------------------------------------------------------------- |
| `SwiftSymbol` | a wrapper whose attributes are the properties and methods of the instance |

Source code in `hilda/swift/client.py`

```
def symbol(self, address: int) -> SwiftSymbol:
    """
    :param address: an instance of a Swift class
    :return: a wrapper whose attributes are the properties and methods of the instance
    """
    return SwiftSymbol.create(int(address), self.client)
```

#### image

```
image(name: Any) -> Any
```

Get a loaded image by the name of its file or of its Swift module: `Foundation`, `Swift`, `_Concurrency`, `MyApp`.

Returns:

| Type  | Description   |
| ----- | ------------- |
| `Any` | lldb.SBModule |

Raises:

| Type                | Description             |
| ------------------- | ----------------------- |
| `SymbolAbsentError` | no such image is loaded |

Source code in `hilda/swift/client.py`

```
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
```

#### function

```
function(function: Address, image: Any = None) -> Union[SwiftFunction, SwiftMethodGroup]
```

Get a Swift function that is called with Python values.

Parameters:

| Name       | Type      | Description                                                                                                                                                                              | Default    |
| ---------- | --------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| `function` | `Address` | the name of the function, mangled ($s5MyApp7addIntsyS2i_SitF) or as Swift writes it (MyApp.addInts, Foundation.URL.init(fileURLWithPath:), Counter.greet); or its Symbol; or its address | *required* |
| `image`    | `Any`     | for a name as Swift writes it, the image to search; see :meth:functions                                                                                                                  | `None`     |

Returns:

| Type                                     | Description                                                                                  |
| ---------------------------------------- | -------------------------------------------------------------------------------------------- |
| `Union[SwiftFunction, SwiftMethodGroup]` | the SwiftFunction; a SwiftMethodGroup that picks by the arguments when the name fits several |

Raises:

| Type                                           | Description                                         |
| ---------------------------------------------- | --------------------------------------------------- |
| `SymbolAbsentError`                            | nothing has that name                               |
| `hilda.swift.signature.UnsupportedSymbolError` | the symbol is not a function with a known signature |

Source code in `hilda/swift/client.py`

```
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
```

#### functions

```
functions(name: str, image: Any = None) -> list[SwiftFunction]
```

Find Swift functions by name, as Swift writes it.

The name is the end of the full name of the declaration: `greet`, `Counter.greet` and `MyApp.Counter.greet` all find the method. Argument labels narrow it down to one overload, `Foundation.URL.init(fileURLWithPath:)`; `.getter` or `.setter` to one accessor of a property.

A member is looked for in the image that defines its type, in the images of the program, and in `extension_images`. A global function is looked for in the image of its module and in the images of the program.

Parameters:

| Name    | Type  | Description                       | Default |
| ------- | ----- | --------------------------------- | ------- |
| `image` | `Any` | the only image to search, by name | `None`  |

Returns:

| Type                  | Description                                                         |
| --------------------- | ------------------------------------------------------------------- |
| `list[SwiftFunction]` | SwiftFunction of each function the symbol table has under that name |

Source code in `hilda/swift/client.py`

```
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
```

#### get_type

```
get_type(name: str) -> SwiftNominal
```

Get a Swift type.

Parameters:

| Name   | Type  | Description                                                                                                                                                                                                                                                                                      | Default    |
| ------ | ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------- |
| `name` | `str` | the name of a class, struct or enum, qualified (MyApp.Counter, Foundation.URL) or not (Counter, URL); or a mangled type name (5MyApp3BoxVySiG for Box<Int>, SaySiG for [Int]). A name without its module is looked for in the program, and then in the standard library and in extension_images. | *required* |

Raises:

| Type                | Description                               |
| ------------------- | ----------------------------------------- |
| `SymbolAbsentError` | no type has that name, or several have it |

Source code in `hilda/swift/client.py`

```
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
```

#### types

```
types(image: Any = None) -> list[str]
```

List the classes, structs and enums an image declares, private ones included, the way `objc_getClassList` lists classes.

Parameters:

| Name    | Type  | Description                                                               | Default |
| ------- | ----- | ------------------------------------------------------------------------- | ------- |
| `image` | `Any` | the name of the image, Foundation; the images of the program if not given | `None`  |

Returns:

| Type        | Description                                                |
| ----------- | ---------------------------------------------------------- |
| `list[str]` | their qualified names, sorted. Pass one to :meth:get_type. |

Source code in `hilda/swift/client.py`

```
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
```

#### protocols

```
protocols(image: Any = None) -> list[str]
```

List the protocols an image declares.

Parameters:

| Name    | Type  | Description                                                   | Default |
| ------- | ----- | ------------------------------------------------------------- | ------- |
| `image` | `Any` | the name of the image; the images of the program if not given | `None`  |

Returns:

| Type        | Description                   |
| ----------- | ----------------------------- |
| `list[str]` | their qualified names, sorted |

Source code in `hilda/swift/client.py`

```
@while_stopped("client")
def protocols(self, image: Any = None) -> list[str]:
    """
    List the protocols an image declares.

    :param image: the name of the image; the images of the program if not given
    :return: their qualified names, sorted
    """
    images = self._images(image)
    return sorted({d.qualified_name for m in images for d in self._records(m, "protocols")})
```

#### conformances

```
conformances(type_: Union[SwiftNominal, SwiftSymbol, SwiftValue, Metadata, int, str]) -> list[str]
```

List the protocols a type is declared to conform to, in the image that defines the type, in the images of the program and in `extension_images`. What it inherits from a superclass is not listed.

Parameters:

| Name    | Type                                                               | Description                                                                                         | Default    |
| ------- | ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------- | ---------- |
| `type_` | `Union[SwiftNominal, SwiftSymbol, SwiftValue, Metadata, int, str]` | a type, an instance of a class or a value, for its type; or the metadata of a class, struct or enum | *required* |

Returns:

| Type        | Description                          |
| ----------- | ------------------------------------ |
| `list[str]` | the qualified names of the protocols |

Source code in `hilda/swift/client.py`

```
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
```

#### symbol_name

```
symbol_name(address: int) -> Optional[str]
```

The demangled name of the symbol that starts at an address, or None.

Source code in `hilda/swift/client.py`

```
def symbol_name(self, address: int) -> Optional[str]:
    """The demangled name of the symbol that starts at an address, or None."""
    resolved = self.client.target.ResolveLoadAddress(int(address))
    symbol = resolved.symbol
    if symbol is None or not symbol.IsValid():
        return None

    if symbol.addr.GetLoadAddress(self.client.target) != int(address):
        return None

    return symbol.GetName()
```

#### members

```
members(metadata: Union[Metadata, int, str]) -> list[SwiftFunction]
```

List the functions the symbol table has for a type: its methods, accessors and initializers, from the image that defines the type, from the images of the program and from `extension_images`.

Parameters:

| Name       | Type                        | Description                             | Default    |
| ---------- | --------------------------- | --------------------------------------- | ---------- |
| `metadata` | `Union[Metadata, int, str]` | the metadata of a class, struct or enum | *required* |

Returns:

| Type                  | Description           |
| --------------------- | --------------------- |
| `list[SwiftFunction]` | SwiftFunction of each |

Source code in `hilda/swift/client.py`

```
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
```

#### demangle

```
demangle(name: str, simplified: bool = False) -> str
```

Demangle a Swift symbol name.

Source code in `hilda/swift/client.py`

```
def demangle(self, name: str, simplified: bool = False) -> str:
    """
    Demangle a Swift symbol name.
    """
    return demangler.demangle([name], simplified=simplified)[0]
```

## Objects, values and types

## hilda.swift.symbol

An instance of a Swift class as a Python object, the way `ObjectiveCSymbol` is one of an Objective-C class.

The stored properties come from the metadata of the class. The methods come from the symbol table: metadata does not name them, so a method whose symbol was stripped cannot be called by name.

### SwiftSymbol

Bases: `MemberAccess`, `Symbol`

An instance of a Swift class.

Stored properties, computed properties and methods are attributes: `counter.count`, `counter.greet('me')`, `counter.count = 5`. Labels are keywords: `pair.total(plus=3)`. A static member is a member of the type, and is reached through it: `p.swift['MyApp.Counter'].make(3)`.

Source code in `hilda/swift/symbol.py`

```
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
```

#### metadata

```
metadata: Metadata
```

The metadata of the class of the instance.

#### type_name

```
type_name: str
```

The name of the class of the instance, as Swift prints it.

#### classes

```
classes: list[Metadata]
```

The class of the instance and its Swift superclasses, the class itself first.

#### fields

```
fields: dict[str, tuple[int, Optional[Metadata]]]
```

The stored properties, inherited ones first: name to (offset, metadata of the type).

#### functions

```
functions: list[SwiftFunction]
```

The functions the symbol table has for the class and its superclasses, those of the class first.

#### create

```
create(value: int, client: HildaClient) -> SwiftSymbol
```

Parameters:

| Name     | Type          | Description             | Default    |
| -------- | ------------- | ----------------------- | ---------- |
| `value`  | `int`         | address of the instance | *required* |
| `client` | `HildaClient` | Hilda client            | *required* |

Source code in `hilda/swift/symbol.py`

```
@classmethod
def create(cls, value: int, client: "HildaClient") -> "SwiftSymbol":
    """
    :param value: address of the instance
    :param hilda.hilda_client.HildaClient client: Hilda client
    """
    symbol = super().create(value, client)
    symbol._swift_cache = {}
    return symbol
```

#### reload

```
reload() -> None
```

Forget what was read about the class of the instance.

Source code in `hilda/swift/symbol.py`

```
def reload(self) -> None:
    """Forget what was read about the class of the instance."""
    self._swift_cache.clear()
```

#### show

```
show() -> None
```

Print the stored properties with their values, and the functions of the class and of its superclasses.

Source code in `hilda/swift/symbol.py`

```
@while_stopped("_client")
def show(self) -> None:
    """Print the stored properties with their values, and the functions of the class and of its superclasses."""
    fields = self.fields
    listing = Listing(self, f"{' : '.join(metadata.name for metadata in self.classes)} {{")
    listing.add_fields(fields, int(self), fields)
    listing.add_functions(self.functions)
    print(listing)
```

#### member

```
member(name: str) -> Any
```

Get a stored property, a computed property or a method by name. `obj['name']` is the same, and is the only way to a member that has the name of an attribute of Symbol, such as `name`, `id` or `read`: the attribute is what `obj.name` gives and sets.

Returns:

| Type  | Description                                                                                                                                                    |
| ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Any` | the value of a property, or the methods of that name as a SwiftMethodGroup. A stored property whose type cannot be read is given as the Symbol of where it is. |

Raises:

| Type             | Description                             |
| ---------------- | --------------------------------------- |
| `AttributeError` | the instance has no member of that name |

Source code in `hilda/swift/symbol.py`

```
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
```

#### set_member

```
set_member(name: str, value: Any) -> None
```

Set a property: through its setter if the symbol table has it, in memory otherwise.

Raises:

| Type             | Description                                      |
| ---------------- | ------------------------------------------------ |
| `AttributeError` | the instance has no property of that name to set |

Source code in `hilda/swift/symbol.py`

```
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
```

## hilda.swift.value

A Swift value that is not an object: a struct, an enum, a collection, an `Any`.

### SwiftValue

Bases: `MemberAccess`

A value of a Swift struct or enum, or of anything else that is not an object and has no Python equivalent: an `Array`, an `Any`, a value of a generic type.

Hilda holds the value itself: its bytes are in Python, and nothing is allocated for it in the process. That is what a call returns. A value can also be one that is in the process, such as a global or a stored property of an object: it then has an `address`, and reading and setting its members goes there.

A value of one of the few types that cannot be moved, such as a struct with a `weak` reference, is both: Hilda holds it, at the address of the block of memory a call returned it in. The block is freed once the Python object is gone.

Stored properties, computed properties and methods are attributes: `point.x`, `url.path`, `point.move(dx=1.0)`. A `mutating` method changes the value it is called on. A member that has the name of an attribute of this class is reached with `value['name']`.

Source code in `hilda/swift/value.py`

```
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
```

#### address

```
address: Optional[Symbol]
```

Where the value is in the process, as a Symbol; None for a value Hilda holds.

#### type_name

```
type_name: str
```

The name of the type of the value, as Swift prints it.

#### case

```
case: Optional[str]
```

The name of the case an enum value holds; `some` or `none` for an Optional. None if not an enum.

#### fields

```
fields: dict[str, tuple[int, Optional[Metadata]]]
```

The stored properties of a struct: name to (offset, metadata of the type).

#### functions

```
functions: list[SwiftFunction]
```

The functions the symbol table has for the type of the value.

#### peek

```
peek() -> bytes
```

The bytes of the value.

Source code in `hilda/swift/value.py`

```
@while_stopped("_swift.client")
def peek(self) -> bytes:
    """The bytes of the value."""
    size = self.metadata.size
    if self._address is not None:
        return self._swift.client.peek(self._address, size)

    root, offset = self._root()
    return bytes(root._data[offset : offset + size])
```

#### py

```
py() -> Any
```

Convert the value to Python.

A value of a type that has an Objective-C counterpart is converted through it, nested as it comes: an `Array` to a list, a `Dictionary` to a dict, a `Date` to a datetime, a `Data` to bytes. The stored properties of such a type are how it is made, and not what it means.

Of the other types, a struct becomes a dict of its stored properties, and an enum the name of its case.

Raises:

| Type        | Description                                                                                                                                                                            |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TypeError` | the value has no Python equivalent: its type has no Objective-C counterpart, or one Hilda does not convert, and it is neither a struct whose stored properties can be read nor an enum |

Source code in `hilda/swift/value.py`

```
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
```

#### member

```
member(name: str) -> Any
```

Get a stored property, a computed property or a method by name. `value['name']` is the same, and is the only way to a member that has the name of an attribute of SwiftValue, such as `address` or `fields`.

Returns:

| Type  | Description                                                                                                                                                    |
| ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Any` | the value of a property, or the methods of that name as a SwiftMethodGroup. A stored property whose type cannot be read is given as the Symbol of where it is. |

Raises:

| Type             | Description                                                                                                                |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `AttributeError` | the value has no member of that name, or the member is a stored property whose type cannot be read, in a value Hilda holds |

Source code in `hilda/swift/value.py`

```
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
```

#### set_member

```
set_member(name: str, value: Any) -> None
```

Set a property: through its setter if the symbol table has it, in the value otherwise.

Raises:

| Type             | Description                                   |
| ---------------- | --------------------------------------------- |
| `AttributeError` | the value has no property of that name to set |

Source code in `hilda/swift/value.py`

```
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
```

#### show

```
show() -> None
```

Print the stored properties with their values, the case of an enum, and the functions of the type.

Source code in `hilda/swift/value.py`

```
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
```

## hilda.swift.nominal

A Swift type as a Python object, the way `Class` is an Objective-C class.

What the type is made of comes from its metadata. Its functions come from the symbol table: metadata does not name them, so a function whose symbol was stripped cannot be called by name.

### SwiftNominal

Bases: `MemberAccess`

A Swift type: a class, a struct or an enum.

Call it to make an instance with one of its initializers, labels as keywords: `Counter(start=5, name='x')`. Its static methods and static properties are attributes, those a class inherits from its Swift superclasses included: `Counter.make(3)`, `Settings.volume = 5`.

Source code in `hilda/swift/nominal.py`

```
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
```

#### name

```
name: str
```

The name of the type, as Swift prints it.

#### functions

```
functions: list[SwiftFunction]
```

The functions the symbol table has for the type: methods, accessors and initializers.

#### type_kind

```
type_kind: str
```

class, actor, struct or enum.

#### superclass

```
superclass: Optional[SwiftNominal]
```

The superclass of a class, if it is a Swift class.

#### fields

```
fields: dict[str, tuple[int, Optional[Metadata]]]
```

The stored properties a class or a struct declares: name to (offset, metadata of the type).

#### cases

```
cases: dict[str, Optional[Metadata]]
```

The cases of an enum: name to the metadata of the payload, None for a case without one.

#### protocols

```
protocols: list[str]
```

The protocols the type is declared to conform to, by name.

#### vtable

```
vtable: list[tuple[Method, Optional[str]]]
```

The methods a class adds to its superclass, in vtable order: (Method, name). They are there when the symbols are stripped; the name then is None.

#### iter_supers

```
iter_supers() -> Iterator[SwiftNominal]
```

The Swift superclasses of a class, nearest first.

Source code in `hilda/swift/nominal.py`

```
def iter_supers(self) -> Iterator["SwiftNominal"]:
    """The Swift superclasses of a class, nearest first."""
    superclass = self.superclass
    while superclass is not None:
        yield superclass
        superclass = superclass.superclass
```

#### member

```
member(name: str) -> Any
```

Get a static property or a static method by name. `Type['name']` is the same, and is the only way to a member that has the name of an attribute of SwiftNominal, such as `name` or `fields`.

Returns:

| Type  | Description                                                                |
| ----- | -------------------------------------------------------------------------- |
| `Any` | the value of a property, or the methods of that name as a SwiftMethodGroup |

Raises:

| Type             | Description                                |
| ---------------- | ------------------------------------------ |
| `AttributeError` | the type has no static member of that name |

Source code in `hilda/swift/nominal.py`

```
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
```

#### set_member

```
set_member(name: str, value: Any) -> None
```

Set a static property, through its setter.

Raises:

| Type             | Description                                         |
| ---------------- | --------------------------------------------------- |
| `AttributeError` | the type has no static property of that name to set |

Source code in `hilda/swift/nominal.py`

```
@while_stopped("_swift.client")
def set_member(self, name: str, value: Any) -> None:
    """
    Set a static property, through its setter.

    :raise AttributeError: the type has no static property of that name to set
    """
    if not assign_member(self._static_functions(), name, self._receiver, value, static=True):
        raise AttributeError(f"{self.name} has no settable static member {name!r}")
```

#### show

```
show() -> None
```

Print what the type declares: its stored properties, its cases and its functions.

Source code in `hilda/swift/nominal.py`

```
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
```

## hilda.swift.members

The members of a Swift type by name: picking the getter, the setter or the overload a use of the name means, and what the wrappers of an instance, of a value and of a type share to give their members as attributes.

### SwiftCallable

What a Swift function, the overloads of a name and a method of an instance have in common.

A keyword is always an argument label of the Swift declaration: `scale(point, by=2.0)`. What Hilda has to be told besides is said with :meth:`bind` and :meth:`generic`, so that no label is taken for an option.

Source code in `hilda/swift/members.py`

```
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
```

#### bind

```
bind(instance: Any) -> SwiftCallable
```

Parameters:

| Name       | Type  | Description                                                                         | Default    |
| ---------- | ----- | ----------------------------------------------------------------------------------- | ---------- |
| `instance` | `Any` | what the method is called on; the metatype, for a class method called on a subclass | *required* |

Returns:

| Type            | Description                                                  |
| --------------- | ------------------------------------------------------------ |
| `SwiftCallable` | the same, called on that instance: greet.bind(counter)('me') |

Source code in `hilda/swift/members.py`

```
def bind(self, instance: Any) -> "SwiftCallable":
    """
    :param instance: what the method is called on; the metatype, for a class method called on a subclass
    :return: the same, called on that instance: ``greet.bind(counter)('me')``
    """
    raise NotImplementedError
```

#### generic

```
generic(*types: Union[str, Metadata]) -> SwiftCallable
```

Parameters:

| Name    | Type                   | Description                                                                                                                   | Default |
| ------- | ---------------------- | ----------------------------------------------------------------------------------------------------------------------------- | ------- |
| `types` | `Union[str, Metadata]` | what the generic parameters of the function are, when the arguments do not tell: Metadata, or mangled type names such as 'Sf' | `()`    |

Returns:

| Type            | Description                                             |
| --------------- | ------------------------------------------------------- |
| `SwiftCallable` | the same, with those types: describe.generic('Sf')(1.5) |

Source code in `hilda/swift/members.py`

```
def generic(self, *types: Union[str, "Metadata"]) -> "SwiftCallable":
    """
    :param types: what the generic parameters of the function are, when the arguments do not tell:
        Metadata, or mangled type names such as ``'Sf'``
    :return: the same, with those types: ``describe.generic('Sf')(1.5)``
    """
    raise NotImplementedError
```

### SwiftMethodGroup

Bases: `SwiftCallable`

The functions of a type that share a name: overloads, and the same method up the class hierarchy.

Source code in `hilda/swift/members.py`

```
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
```

### MemberAccess

Gives the Swift members of what a wrapper stands for as attributes and by subscript: `wrapper.name` and `wrapper['name']` read a member, and assigning to either sets a property.

An attribute of the wrapper itself comes first: a Swift member of the same name is only reached by subscript.

Source code in `hilda/swift/members.py`

```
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
```

#### member

```
member(name: str) -> Any
```

Get a member by name.

Source code in `hilda/swift/members.py`

```
def member(self, name: str) -> Any:
    """Get a member by name."""
    raise NotImplementedError
```

#### set_member

```
set_member(name: str, value: Any) -> None
```

Set a property by name.

Source code in `hilda/swift/members.py`

```
def set_member(self, name: str, value: Any) -> None:
    """Set a property by name."""
    raise NotImplementedError
```

### Listing

What `show()` prints for a wrapper: a head, a line for each stored property, case and function, and a closing brace.

A line is marked when the wrapper reaches what it shows by a name that is also an attribute of Hilda's: `wrapper['name']` is then the only way to it. A note at the end says what the mark means.

Source code in `hilda/swift/members.py`

```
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
```

#### add

```
add(text: str, comment: Optional[str] = None, member: Optional[str] = None) -> None
```

Add a line.

Parameters:

| Name      | Type            | Description                                                               | Default    |
| --------- | --------------- | ------------------------------------------------------------------------- | ---------- |
| `text`    | `str`           | what the line shows                                                       | *required* |
| `comment` | `Optional[str]` | what to say of it at the end of the line, such as an offset or an address | `None`     |
| `member`  | `Optional[str]` | the name the wrapper reaches it by, if it does                            | `None`     |

Source code in `hilda/swift/members.py`

```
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
```

#### add_fields

```
add_fields(fields: dict[str, tuple[int, Optional[Metadata]]], address: Optional[int] = None, members: Collection[str] = ()) -> None
```

Add a line for each stored property.

Parameters:

| Name      | Type                                        | Description                                                                 | Default    |
| --------- | ------------------------------------------- | --------------------------------------------------------------------------- | ---------- |
| `fields`  | `dict[str, tuple[int, Optional[Metadata]]]` | name to (offset, metadata of the type)                                      | *required* |
| `address` | `Optional[int]`                             | where the instance or the value is, to show what each stored property holds | `None`     |
| `members` | `Collection[str]`                           | the names of the stored properties the wrapper gives by name                | `()`       |

Source code in `hilda/swift/members.py`

```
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
```

#### add_functions

```
add_functions(functions: list[SwiftFunction], static: bool = False) -> None
```

Add a line for each function.

Parameters:

| Name     | Type   | Description                                                   | Default |
| -------- | ------ | ------------------------------------------------------------- | ------- |
| `static` | `bool` | whether the wrapper is that of a type, as for :func:is_member | `False` |

Source code in `hilda/swift/members.py`

```
def add_functions(self, functions: list["SwiftFunction"], static: bool = False) -> None:
    """
    Add a line for each function.

    :param static: whether the wrapper is that of a type, as for :func:`is_member`
    """
    for function in functions:
        self.add(
            function.demangled, f"0x{function.address:x}", function.name if is_member(function, static) else None
        )
```

### is_hidden

```
is_hidden(wrapper: object, name: str) -> bool
```

Whether an attribute of a wrapper has the name of a Swift member. The attribute is what `wrapper.name` gives and sets, and the member is reached with `wrapper['name']`.

Source code in `hilda/swift/members.py`

```
def is_hidden(wrapper: object, name: str) -> bool:
    """
    Whether an attribute of a wrapper has the name of a Swift member. The attribute is what ``wrapper.name``
    gives and sets, and the member is reached with ``wrapper['name']``.
    """
    return name in getattr(wrapper, "__dict__", ()) or hasattr(type(wrapper), name)
```

### is_member

```
is_member(function: SwiftFunction, static: bool = False) -> bool
```

Whether a function is one a wrapper reaches by the name of a member: an accessor of a property, or a method. An initializer is not: a type is called to make an instance.

Parameters:

| Name     | Type   | Description                                                                                                                                 | Default |
| -------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| `static` | `bool` | whether the wrapper is that of a type, whose members are the static ones; the members of an instance or of a value are those that take self | `False` |

Source code in `hilda/swift/members.py`

```
def is_member(function: "SwiftFunction", static: bool = False) -> bool:
    """
    Whether a function is one a wrapper reaches by the name of a member: an accessor of a property, or a
    method. An initializer is not: a type is called to make an instance.

    :param static: whether the wrapper is that of a type, whose members are the static ones; the members
        of an instance or of a value are those that take ``self``
    """
    signature = function.signature
    return signature.kind in MEMBER_KINDS and signature.has_self != static
```

### member_names

```
member_names(functions: list[SwiftFunction], static: bool = False) -> set[str]
```

The names of the computed properties and of the methods among the functions of a type.

Source code in `hilda/swift/members.py`

```
def member_names(functions: list["SwiftFunction"], static: bool = False) -> set[str]:
    """The names of the computed properties and of the methods among the functions of a type."""
    return {function.name for function in functions if is_member(function, static)}
```

### lookup_member

```
lookup_member(functions: list[SwiftFunction], name: str, instance: Any, static: bool = False) -> Any
```

Get a computed property or a method out of the functions of a type.

Parameters:

| Name        | Type                  | Description                                                                                                                         | Default    |
| ----------- | --------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| `functions` | `list[SwiftFunction]` | the functions of the type; of those that fit as well, the first is preferred                                                        | *required* |
| `name`      | `str`                 | the name of the member                                                                                                              | *required* |
| `instance`  | `Any`                 | what the member is of: an instance or a value. For a static member, the metatype of a class or the metadata of a struct or an enum. | *required* |
| `static`    | `bool`                | whether to look for a static member                                                                                                 | `False`    |

Returns:

| Type  | Description                                                                |
| ----- | -------------------------------------------------------------------------- |
| `Any` | the value of a property, or the methods of that name as a SwiftMethodGroup |

Raises:

| Type             | Description                                             |
| ---------------- | ------------------------------------------------------- |
| `AttributeError` | the functions have no getter and no method of that name |

Source code in `hilda/swift/members.py`

```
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
```

### assign_member

```
assign_member(functions: list[SwiftFunction], name: str, instance: Any, value: Any, static: bool = False) -> bool
```

Set a property through its setter, out of the functions of a type.

Parameters:

| Name        | Type                  | Description                                         | Default    |
| ----------- | --------------------- | --------------------------------------------------- | ---------- |
| `functions` | `list[SwiftFunction]` | the functions of the type                           | *required* |
| `name`      | `str`                 | the name of the property                            | *required* |
| `instance`  | `Any`                 | what the property is of, as for :func:lookup_member | *required* |
| `value`     | `Any`                 | what to set it to                                   | *required* |
| `static`    | `bool`                | whether to look for a static property               | `False`    |

Returns:

| Type   | Description                                                             |
| ------ | ----------------------------------------------------------------------- |
| `bool` | False if the functions have no setter of that name, and nothing was set |

Source code in `hilda/swift/members.py`

```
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
```

### stored_properties

```
stored_properties(metadata: Metadata) -> dict[str, tuple[int, Optional[Metadata]]]
```

The stored properties a struct or a Swift class declares, in the order of the declaration.

Returns:

| Type                                        | Description                                                                                                                                                                     |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dict[str, tuple[int, Optional[Metadata]]]` | name to (offset, metadata of the type). The offset is from the start of a value of a struct, or of an instance of a class. The metadata is None for a type that cannot be read. |

Source code in `hilda/swift/members.py`

```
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
```

## Functions

## hilda.swift.function

A Swift function that is called with Python values: the signature in its mangled name says how each one is passed.

### SwiftFunction

Bases: `SwiftCallable`

A Swift function, callable from Python.

`function(*arguments)` passes each argument the way the signature says. `bind(instance)` gives the instance for a method, and may be left out for a static method or an initializer.

Source code in `hilda/swift/function.py`

```
class SwiftFunction(SwiftCallable):
    """
    A Swift function, callable from Python.

    ``function(*arguments)`` passes each argument the way the signature says. ``bind(instance)`` gives the
    instance for a method, and may be left out for a static method or an initializer.
    """

    def __init__(
        self,
        swift: "SwiftSupport",
        address: int,
        mangled_name: str,
        signature: Signature,
        demangled: str,
    ) -> None:
        self.swift = swift
        self.address = address
        self.mangled_name = mangled_name
        self.signature = signature
        self.demangled = demangled

    @property
    def name(self) -> str:
        return self.signature.name

    @property
    def path(self) -> tuple[str, ...]:
        """The components of the name of the declaration: ``('Foundation', 'URL', 'path')``."""
        signature = self.signature
        if signature.context is not None:
            context = qualified_name(signature.context).split(".")
        else:
            context = [signature.module] if signature.module else []

        return (*context, signature.name)

    @property
    def labels(self) -> tuple[str, ...]:
        """The argument labels of the declaration, ``'_'`` for a parameter without one."""
        signature = self.signature
        parameters = signature.parameters[1:] if signature.kind == "setter" else signature.parameters
        return tuple(parameter.label or "_" for parameter in parameters)

    @property
    def decl_name(self) -> str:
        """The name of the declaration, as Swift writes it: ``Foundation.URL.init(fileURLWithPath:)``."""
        name = ".".join(self.path)
        if self.signature.kind in ("getter", "setter") and self.signature.name != "subscript":
            return name
        return f"{name}({''.join(f'{label}:' for label in self.labels)})"

    @property
    def symbol(self) -> "Symbol":
        """The Symbol of the function, to set a breakpoint on it or to monitor it."""
        return self.swift.client.symbol(self.address)

    def __repr__(self) -> str:
        return f"<SwiftFunction {self.demangled or self.mangled_name} 0x{self.address:x}>"

    # Types

    def _metadata(
        self,
        node: Node,
        self_metadata: Optional[Metadata],
        bindings: dict[tuple[int, int], Metadata],
    ) -> Metadata:
        """The metadata of a type of the signature, with the generic parameters replaced by what they are bound to."""
        node = node.unwrap()
        if node.kind == "DependentGenericParamType":
            depth, index = node.children[0].index, node.children[1].index
            if self._context_is_generic(self_metadata) and depth == 0:
                return self_metadata.generic_argument(index)

            bound = bindings.get((depth, index))
            if bound is None:
                raise abi.ArgumentError(
                    f"cannot tell what the generic parameter {index} of {self.demangled} is; say it with generic()"
                )

            return bound

        if _contains_generic_parameter(node):
            return self._metadata_in_context(node, self_metadata)

        return Metadata(self.swift, self.swift.metadata(mangle_type(node)))

    def _metadata_in_context(self, node: Node, self_metadata: Optional[Metadata]) -> Metadata:
        """The metadata of a type built from the generic parameters of the type the function is a member of."""
        found: Optional[Metadata] = None
        descriptor = self_metadata.descriptor if self_metadata is not None else None
        if self_metadata is not None and descriptor is not None and descriptor.is_generic:
            # The runtime replaces the parameters by what the type of the instance binds them to.
            mangled = mangle_type(node)
            found = self.swift.type_by_mangled_name(
                mangled, len(mangled), descriptor.address, self_metadata.generic_arguments
            )

        if found is None:
            raise NotImplementedError(f"a type built from a generic parameter is not supported: {self.demangled}")

        return found

    @staticmethod
    def _context_is_generic(self_metadata: Optional[Metadata]) -> bool:
        descriptor = self_metadata.descriptor if self_metadata is not None else None
        return descriptor is not None and descriptor.is_generic

    def _metadata_of_value(self, value: Any) -> Metadata:
        """The metadata of the Swift type a Python value is passed as."""
        swift = self.swift
        if isinstance(value, SwiftValue):
            return value.metadata

        if isinstance(value, abi.Tagged):
            inner = value.type.inner if isinstance(value.type, abi.Indirect) else value.type
            mangled = ABI_TYPES.get(id(inner))
        elif isinstance(value, SwiftSymbol):
            return value.metadata
        else:
            mangled = PYTHON_TYPES.get(type(value))

        if mangled is None:
            raise abi.ArgumentError(f"cannot tell the Swift type of {value!r}; say it with generic()")

        return Metadata(swift, swift.metadata(mangled))

    def _convert(
        self,
        kept: list[SwiftValue],
        value: Any,
        metadata: Metadata,
        by_address: bool,
        owned: bool = False,
    ) -> abi.Tagged:
        """
        Turn an argument into what the raw call takes.

        :param kept: what has to stay alive until the call is over is added to it
        :param owned: whether the callee consumes the argument, as an initializer and a setter do. It is then
            given a copy of a value that belongs to the program, or it would release what it does not own.
        """
        swift = self.swift
        type_ = lower(swift, metadata)

        if isinstance(value, abi.Tagged):
            value = value.value

        if metadata.kind == MetadataKind.EXISTENTIAL:
            value = self._existential(value, metadata)

        if isinstance(value, (list, dict)) and is_collection(metadata):
            value = swift.from_python(value, metadata)

        value = self._struct_in_memory(value, metadata)
        if isinstance(value, SwiftValue):
            # A value made here is released once nothing refers to it, which must not be before the call.
            kept.append(value)
            passed_by_address = type_.indirect or by_address
            if passed_by_address and value._address is not None and not owned:
                return abi.Pointer(value._address)

            data = value._copy() if owned else value.peek()
            if passed_by_address:
                return abi.Indirect(size=max(len(data), 1))(data)

            return abi.Raw(type_)(type_.unpack_scalars(data))

        if owned:
            # The callee releases the object it consumes: it is given a reference of its own.
            swift.retain(value, metadata)

        if type_.indirect or by_address:
            if isinstance(value, (bytes, bytearray)):
                return abi.Indirect(size=max(len(value), 1))(bytes(value))

            if type_.indirect:
                if isinstance(value, int):
                    return abi.Pointer(int(value))

                raise abi.ArgumentError(
                    f"{metadata.name} is passed by address: give a SwiftValue, an address or bytes, got {value!r}"
                )

            return abi.Indirect(type_)(value)

        return type_(value)

    def _existential(self, value: Any, metadata: Metadata) -> Any:
        """
        Turn a value whose type conforms into what a parameter of a protocol type, or an ``Any``, takes.

        :raise TypeError: the type of the value does not conform
        """
        swift = self.swift
        if isinstance(value, SwiftValue):
            # The protocol type keeps a value of another type in a box of its own, which a cast makes.
            return value if value.metadata == metadata else swift.cast(value, metadata)

        is_object = isinstance(value, int) and not isinstance(value, bool)
        if swift.is_class_existential(metadata):
            if not is_object:
                return value

            # A protocol only classes conform to: the object is passed with its witness tables.
            value = swift.existential(value, metadata)
            return value if len(value) > 1 else value[0]

        # An instance of a class is boxed like any other value. A plain address is that of the box.
        return swift.cast(value, metadata) if isinstance(value, SwiftSymbol) else value

    def _struct_in_memory(self, value: Any, metadata: Metadata) -> Any:
        """
        A struct that travels in registers, given the way one passed by address is: by its bytes, or by where
        it is in the process. It becomes a SwiftValue; anything else is returned as it is.
        """
        if not isinstance(value, (bytes, bytearray, int)) or isinstance(value, bool):
            return value

        if not isinstance(lower(self.swift, metadata), Aggregate):
            return value

        if isinstance(value, int):
            return SwiftValue._at(self.swift, value, metadata)

        if len(value) < metadata.size:
            raise abi.ArgumentError(f"{metadata.name} is {metadata.size} bytes, got {len(value)}")

        return SwiftValue._held(self.swift, bytes(value[: metadata.size]), metadata)

    # Calling

    def arguments(self, args: Sequence[Any], labelled: dict[str, Any]) -> Optional[list[Any]]:
        """Order positional and labelled arguments as the function declares them, or None if they do not fit."""
        positional = list(args)
        remaining = dict(labelled)
        ordered: list[Any] = []

        for parameter in self.signature.parameters:
            if parameter.label is not None and parameter.label in remaining:
                ordered.append(remaining.pop(parameter.label))
            elif positional:
                ordered.append(positional.pop(0))
            else:
                return None

        return None if positional or remaining else ordered

    def _fit_one(self, value: Any, parameter: "Parameter") -> int:
        ranked = fit(value, parameter.type)
        if parameter.inout and isinstance(value, int) and not isinstance(value, bool):
            # The address of the variable.
            ranked = max(ranked, WEAK)

        return ranked

    def fit(self, args: Sequence[Any]) -> int:
        """
        Rank how well values fit the parameters, to choose between overloads.

        :param args: one value for each parameter, in order
        :return: 0 when a value is clearly not what its parameter takes; more, the closer the values are
        """
        total = 1
        for value, parameter in zip(args, self.signature.parameters):
            ranked = self._fit_one(value, parameter)
            if ranked == NO:
                return 0
            total += ranked

        return total

    def bind(self, instance: Any) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self, instance)

    def generic(self, *types: Union[str, Metadata]) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self, None, types)

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        return self.invoke(args, labelled)

    @while_stopped("swift.client")
    def invoke(
        self,
        args: Sequence[Any],
        labelled: Optional[dict[str, Any]] = None,
        instance: Any = None,
        generics: Sequence[Union[str, Metadata]] = (),
    ) -> Any:
        """
        Call the function, saying everything: this is what calling it, a group or a bound method comes to.

        :param args: the arguments, in the order of the declaration
        :param labelled: arguments by their label, in any order
        :param instance: what a method is called on; a SwiftValue a ``mutating`` method is called on is
            changed in place. For a static method or an initializer, the type it is called on: the metatype
            of a class, or the Metadata of a struct or an enum, which says what its generic arguments are.
        :param generics: metadata bound to the generic parameters of the function, when the arguments do not
            tell: Metadata, or mangled type names such as ``'Si'``
        :raise TypeError: the arguments are not what the function takes
        :raise hilda.exceptions.SwiftError: the function threw
        """
        with contextlib.ExitStack() as stack:
            return self._call(stack, args, labelled, instance, generics)

    def _call(
        self,
        stack: contextlib.ExitStack,
        args: Any,
        labelled: Optional[dict[str, Any]],
        instance: Any,
        generics: Sequence[Union[str, Metadata]],
    ) -> Any:
        # What is made for the call and must outlive it.
        kept: list[SwiftValue] = []
        stack.callback(kept.clear)
        swift = self.swift
        signature = self.signature

        if signature.is_async:
            raise NotImplementedError(f"{self.demangled} is async: it cannot be called synchronously")
        if signature.typed_throws:
            raise NotImplementedError(f"{self.demangled} has typed throws, which is not supported")
        if signature.in_protocol:
            raise NotImplementedError(f"{self.demangled} is a member of a protocol; call it with swift_call")

        self._check_bound(instance, generics)

        if labelled:
            args = self.arguments(args, labelled)
            if args is None:
                raise abi.ArgumentError(f"{self.demangled} does not take the arguments {', '.join(labelled)}")

        if len(args) != len(signature.parameters):
            raise abi.ArgumentError(f"{self.demangled} takes {len(signature.parameters)} arguments, got {len(args)}")

        for index, (value, parameter) in enumerate(zip(args, signature.parameters)):
            if self._fit_one(value, parameter) == NO:
                taken = describe(parameter.type)
                raise abi.ArgumentError(f"{self.demangled} takes a {taken} as argument {index + 1}, got {value!r}")

        bindings: dict[tuple[int, int], Metadata] = {}
        for index, bound in enumerate(generics or []):
            if isinstance(bound, str):
                bound = Metadata(swift, swift.metadata(bound))
            bindings[(0, index)] = bound

        # Instance
        self_metadata: Optional[Metadata] = None
        context: Any = None
        trailing: list[abi.Tagged] = []
        polymorphic: list[abi.Tagged] = []

        if signature.is_member:
            is_class = signature.is_class_member
            if signature.has_self and instance is None:
                raise TypeError(f"{self.demangled} is a method: call it on an instance, or bind() one")

            if is_class:
                if signature.has_self:
                    context = int(instance)
                else:
                    context = (
                        int(instance) if instance is not None else int(swift.metadata(mangle_type(signature.context)))
                    )
            else:
                if isinstance(instance, SwiftValue):
                    # The value knows its type, generic arguments included.
                    self_metadata = instance.metadata
                elif isinstance(instance, Metadata):
                    self_metadata = instance
                else:
                    self_metadata = Metadata(swift, swift.metadata(mangle_type(signature.context)))

                generic_context = self._context_is_generic(self_metadata)
                if generic_context and signature.generic_parameter_counts:
                    raise NotImplementedError(f"a generic method of a generic type is not supported: {self.demangled}")

                # The metadata of each generic argument of the type, then the witness tables, as they are
                # in the metadata of the type.
                key_arguments = [
                    abi.Pointer(self_metadata.generic_argument(index).address)
                    for index in range(self_metadata.descriptor.generic_key_arguments if generic_context else 0)
                ]

                if not signature.has_self:
                    # A thin metatype is not passed; the generic arguments are.
                    polymorphic.extend(key_arguments)
                else:
                    self_type = lower(swift, self_metadata)
                    by_address = (
                        signature.kind == "setter"
                        or self_type.indirect
                        or register_units(self_type) > MAX_REGISTER_UNITS
                        or has_dependent_layout(swift, self_metadata)
                    )

                    # The context register is the address of self whatever the method is. A mutating method
                    # takes self there and nowhere else, and the mangled name does not say that it is one.
                    if by_address:
                        if isinstance(instance, SwiftValue):
                            context = self._lend(stack, instance)
                        elif isinstance(instance, (bytes, bytearray, int)):
                            context = instance
                        elif self_type.indirect:
                            raise TypeError(f"{self_metadata.name} is passed by address: call it on a SwiftValue")
                        else:
                            context = self_type(instance)

                        if generic_context:
                            # One argument stands for all the generic arguments: the metadata of Self.
                            polymorphic.append(abi.Pointer(int(self_metadata.address)))
                    else:
                        # A method that is not mutating takes self in registers, after its parameters, and
                        # has no use for the context register. A mutating one has no use for these registers.
                        passed, context = self._self_in_registers(stack, kept, instance, self_metadata)
                        trailing.append(passed)

                        # Known limit: a mutating method takes the metadata of Self here, as a method that
                        # is given self by address does, and not the generic arguments one by one. Which of
                        # the two a method is cannot be told, so a mutating method of a generic struct or
                        # enum that travels in registers, whose layout does not depend on its generic
                        # parameters, is given the wrong metadata.
                        polymorphic.extend(key_arguments)

        # Parameters
        call_args: list[abi.Tagged] = []

        for parameter, value in zip(signature.parameters, args):
            node = parameter.type.unwrap()

            if parameter.inout:
                lent = self._lend(stack, value) if isinstance(value, SwiftValue) else int(value)
                call_args.append(lent if isinstance(lent, InOut) else abi.Pointer(lent))
                continue

            if node.kind == "Metatype" and node.children[-1].unwrap().kind in THIN_METATYPE_KINDS:
                continue

            if node.kind == "DependentGenericParamType":
                key = (node.children[0].index, node.children[1].index)
                if not (self._context_is_generic(self_metadata) and key[0] == 0) and key not in bindings:
                    bindings[key] = self._metadata_of_value(value)

            if node.kind == "Tuple" and node.children:
                # A tuple parameter is passed as its elements.
                if _contains_generic_parameter(node):
                    raise NotImplementedError(f"a generic tuple parameter is not supported: {self.demangled}")

                for element, item in zip(node.children, value):
                    metadata = self._metadata(element.child("Type"), self_metadata, bindings)
                    call_args.append(self._convert(kept, item, metadata, False, parameter.owned))
                continue

            if _is_dependent_layout(node) and node.kind != "DependentGenericParamType":
                raise NotImplementedError(
                    f"a parameter built from a generic parameter is not supported: {self.demangled}"
                )

            metadata = self._metadata(node, self_metadata, bindings)
            by_address = node.kind == "DependentGenericParamType"
            call_args.append(self._convert(kept, value, metadata, by_address, parameter.owned))

        # Generic parameters of the function itself: metadata, then witness tables.
        for count in signature.generic_parameter_counts:
            for index in range(count):
                if (0, index) not in bindings:
                    raise abi.ArgumentError(
                        f"the generic parameter {index} of {self.demangled} is not bound; say what it is with generic()"
                    )
                polymorphic.append(abi.Pointer(int(bindings[(0, index)].address)))

        for requirement in signature.requirements:
            existential = Metadata(swift, swift.metadata(_protocol(requirement.protocol) + "_p"))
            if not existential.existential_witness_tables:
                # A marker or an Objective-C protocol has no witness table.
                continue

            bound = bindings[(requirement.depth, requirement.index)]
            table = swift.conformance(bound.address, existential.existential_protocols[0])
            if table is None:
                raise abi.ArgumentError(f"{bound.name} does not conform to {qualified_name(requirement.protocol)}")
            polymorphic.append(abi.Pointer(int(table)))

        # Result
        result_metadata: Optional[Metadata] = None
        ret: abi.SwiftType = abi.Void

        if signature.result is not None:
            result_node = signature.result.unwrap()
            result_metadata = self._metadata(result_node, self_metadata, bindings)
            result_type = lower(swift, result_metadata)

            if result_type.indirect or self._returned_by_address(result_node, result_metadata):
                if result_node.kind == "Tuple":
                    raise NotImplementedError(f"a tuple result with elements returned by address: {self.demangled}")
                stride = max(result_metadata.stride, 1)
                # A value that can be moved comes back with the call. Another stays in a block of its own.
                movable = result_metadata.is_bitwise_takable
                ret = abi.Indirect(abi.Bytes(stride)) if movable else abi.Indirect(size=stride)
            elif is_wrapped_value(result_type):
                # A struct, an enum, a tuple, a collection: its bytes become a value Hilda holds.
                ret = abi.Raw(result_type)
            else:
                ret = result_type

        value = swift.call(
            self.address, *call_args, *trailing, *polymorphic, ret=ret, context=context, throws=signature.throws
        )

        if result_metadata is None:
            return None

        if isinstance(ret, abi.Indirect):
            # The callee wrote the result where it was told to, and the value owns what it refers to.
            if ret.inner is None:
                return SwiftValue._in_block(swift, value, result_metadata)._python()

            return SwiftValue._held(swift, value[: result_metadata.size], result_metadata, owned=True)._python()

        if isinstance(ret, abi.Raw):
            data = result_type.pack_scalars(value).ljust(result_metadata.size, b"\0")[: result_metadata.size]
            # The callee returned it owned: so does the value own what it refers to.
            return SwiftValue._held(swift, data, result_metadata, owned=True)._python()

        return swift.wrap(value, result_metadata)

    @staticmethod
    def _lend(stack: contextlib.ExitStack, value: SwiftValue) -> Union[int, InOut]:
        """
        What a call that may change a value is given for its address: where the value is in the process, or
        a copy of a value Hilda holds, which takes what the call left of it once the call is over.

        :param stack: what is done once the call is over, also when the function threw, is added to it
        """
        if value._address is not None:
            return value._address

        buffer = InOut(value.peek())
        stack.callback(lambda: value._assign(buffer.data))
        return buffer

    def _self_in_registers(
        self, stack: contextlib.ExitStack, kept: list[SwiftValue], instance: Any, metadata: Metadata
    ) -> tuple[abi.Tagged, Union[int, bytes, InOut]]:
        """
        Give ``self`` to a method of a struct or an enum that travels in registers.

        :param stack: what is done once the call is over is added to it
        :param kept: what has to stay alive until the call is over is added to it
        :return: the scalars of ``self``, and what the context register is: the address of ``self``, or the
            bytes of a copy of it
        """
        instance = self._struct_in_memory(instance, metadata)
        passed = self._convert(kept, instance, metadata, False)
        if isinstance(instance, SwiftValue):
            return passed, self._lend(stack, instance)

        # A Python value is nowhere a mutating method could change it: the method is given a temporary.
        scalars = passed.type.lower(self.swift, passed.value)
        return abi.Raw(passed.type)(scalars), passed.type.pack_scalars(scalars)

    def _check_bound(self, instance: Any, generics: Sequence[Union[str, Metadata]]) -> None:
        """
        Refuse what ``bind()`` and ``generic()`` gave when the function has no use for it.

        :raise TypeError: an instance for a function that is not a member of a type, or types for a function
            that has no generic parameters
        """
        if instance is not None and not self.signature.is_member:
            raise abi.ArgumentError(f"{self.demangled} is not a member of a type: there is nothing to bind() it to")

        if generics and not self.signature.generic_parameter_counts:
            raise abi.ArgumentError(f"{self.demangled} has no generic parameters to give with generic()")

    def _returned_by_address(self, node: Node, metadata: Metadata) -> bool:
        """
        Whether a result is returned by address though the type at hand fits in registers: code written for
        a generic type returns that way what it cannot know the layout of.

        :param node: the type of the result as the signature writes it, generic parameters included
        :param metadata: the metadata of the type that is for this call
        """
        if node.kind == "DependentGenericParamType":
            return True

        if not _is_dependent_layout(node):
            return False

        # A generic struct or enum may still be laid out the same whatever its arguments are.
        return has_dependent_layout(self.swift, metadata) if node.kind in BOUND_GENERIC_KINDS else True
```

#### path

```
path: tuple[str, ...]
```

The components of the name of the declaration: `('Foundation', 'URL', 'path')`.

#### labels

```
labels: tuple[str, ...]
```

The argument labels of the declaration, `'_'` for a parameter without one.

#### decl_name

```
decl_name: str
```

The name of the declaration, as Swift writes it: `Foundation.URL.init(fileURLWithPath:)`.

#### symbol

```
symbol: Symbol
```

The Symbol of the function, to set a breakpoint on it or to monitor it.

#### arguments

```
arguments(args: Sequence[Any], labelled: dict[str, Any]) -> Optional[list[Any]]
```

Order positional and labelled arguments as the function declares them, or None if they do not fit.

Source code in `hilda/swift/function.py`

```
def arguments(self, args: Sequence[Any], labelled: dict[str, Any]) -> Optional[list[Any]]:
    """Order positional and labelled arguments as the function declares them, or None if they do not fit."""
    positional = list(args)
    remaining = dict(labelled)
    ordered: list[Any] = []

    for parameter in self.signature.parameters:
        if parameter.label is not None and parameter.label in remaining:
            ordered.append(remaining.pop(parameter.label))
        elif positional:
            ordered.append(positional.pop(0))
        else:
            return None

    return None if positional or remaining else ordered
```

#### fit

```
fit(args: Sequence[Any]) -> int
```

Rank how well values fit the parameters, to choose between overloads.

Parameters:

| Name   | Type            | Description                            | Default    |
| ------ | --------------- | -------------------------------------- | ---------- |
| `args` | `Sequence[Any]` | one value for each parameter, in order | *required* |

Returns:

| Type  | Description                                                                             |
| ----- | --------------------------------------------------------------------------------------- |
| `int` | 0 when a value is clearly not what its parameter takes; more, the closer the values are |

Source code in `hilda/swift/function.py`

```
def fit(self, args: Sequence[Any]) -> int:
    """
    Rank how well values fit the parameters, to choose between overloads.

    :param args: one value for each parameter, in order
    :return: 0 when a value is clearly not what its parameter takes; more, the closer the values are
    """
    total = 1
    for value, parameter in zip(args, self.signature.parameters):
        ranked = self._fit_one(value, parameter)
        if ranked == NO:
            return 0
        total += ranked

    return total
```

#### invoke

```
invoke(args: Sequence[Any], labelled: Optional[dict[str, Any]] = None, instance: Any = None, generics: Sequence[Union[str, Metadata]] = ()) -> Any
```

Call the function, saying everything: this is what calling it, a group or a bound method comes to.

Parameters:

| Name       | Type                             | Description                                                                                                                                                                                                                                                               | Default    |
| ---------- | -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| `args`     | `Sequence[Any]`                  | the arguments, in the order of the declaration                                                                                                                                                                                                                            | *required* |
| `labelled` | `Optional[dict[str, Any]]`       | arguments by their label, in any order                                                                                                                                                                                                                                    | `None`     |
| `instance` | `Any`                            | what a method is called on; a SwiftValue a mutating method is called on is changed in place. For a static method or an initializer, the type it is called on: the metatype of a class, or the Metadata of a struct or an enum, which says what its generic arguments are. | `None`     |
| `generics` | `Sequence[Union[str, Metadata]]` | metadata bound to the generic parameters of the function, when the arguments do not tell: Metadata, or mangled type names such as 'Si'                                                                                                                                    | `()`       |

Raises:

| Type                          | Description                                   |
| ----------------------------- | --------------------------------------------- |
| `TypeError`                   | the arguments are not what the function takes |
| `hilda.exceptions.SwiftError` | the function threw                            |

Source code in `hilda/swift/function.py`

```
@while_stopped("swift.client")
def invoke(
    self,
    args: Sequence[Any],
    labelled: Optional[dict[str, Any]] = None,
    instance: Any = None,
    generics: Sequence[Union[str, Metadata]] = (),
) -> Any:
    """
    Call the function, saying everything: this is what calling it, a group or a bound method comes to.

    :param args: the arguments, in the order of the declaration
    :param labelled: arguments by their label, in any order
    :param instance: what a method is called on; a SwiftValue a ``mutating`` method is called on is
        changed in place. For a static method or an initializer, the type it is called on: the metatype
        of a class, or the Metadata of a struct or an enum, which says what its generic arguments are.
    :param generics: metadata bound to the generic parameters of the function, when the arguments do not
        tell: Metadata, or mangled type names such as ``'Si'``
    :raise TypeError: the arguments are not what the function takes
    :raise hilda.exceptions.SwiftError: the function threw
    """
    with contextlib.ExitStack() as stack:
        return self._call(stack, args, labelled, instance, generics)
```

### BoundSwiftFunction

Bases: `SwiftCallable`

A function with the instance it is called on, or the types of its generic parameters, already given.

Source code in `hilda/swift/function.py`

```
class BoundSwiftFunction(SwiftCallable):
    """A function with the instance it is called on, or the types of its generic parameters, already given."""

    def __init__(self, function: SwiftFunction, instance: Any, generics: tuple[Union[str, Metadata], ...] = ()) -> None:
        self.function = function
        self.instance = instance
        self.generics = generics

    def bind(self, instance: Any) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self.function, instance, self.generics)

    def generic(self, *types: Union[str, Metadata]) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self.function, self.instance, types)

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        return self.function.invoke(args, labelled, self.instance, self.generics)

    def __repr__(self) -> str:
        return f"<bound {self.function!r}>"
```

## hilda.swift.overload

Whether a Python value can be what a parameter of a Swift function takes, which is what picks an overload.

A rank of `NO` is only given to a value that is clearly of another type, such as a `str` for an `Int`. A value this module cannot tell about is ranked `WEAK`, and the call is left to fail or not.

### describe

```
describe(node: Node) -> str
```

The type of a parameter, for a message.

Source code in `hilda/swift/overload.py`

```
def describe(node: Node) -> str:
    """The type of a parameter, for a message."""
    node = node.unwrap()
    if node.kind == "Tuple":
        return f"tuple of {len(node.children)}"

    if not _is_nominal(node):
        return node.kind

    name = qualified_name(node)
    if name == "Swift.Optional" and _arguments(node):
        return f"{describe(_arguments(node)[0])}?"

    return name
```

### fit

```
fit(value: Any, node: Node) -> int
```

Rank how well a Python value fits the type of a parameter.

Parameters:

| Name   | Type   | Description                                   | Default    |
| ------ | ------ | --------------------------------------------- | ---------- |
| `node` | `Node` | the type, from the demangling of the function | *required* |

Returns:

| Type  | Description             |
| ----- | ----------------------- |
| `int` | NO, WEAK, GOOD or EXACT |

Source code in `hilda/swift/overload.py`

```
def fit(value: Any, node: Node) -> int:
    """
    Rank how well a Python value fits the type of a parameter.

    :param node: the type, from the demangling of the function
    :return: ``NO``, ``WEAK``, ``GOOD`` or ``EXACT``
    """
    node = node.unwrap()
    if node.kind == "Tuple":
        if isinstance(value, (tuple, list)):
            return GOOD if len(value) == len(node.children) else NO
        return WEAK if isinstance(value, (SwiftValue, bytes, bytearray, abi.Tagged)) else NO

    if not _is_nominal(node):
        # A generic parameter, an existential, a function, a metatype: nothing to tell by.
        return WEAK

    name = qualified_name(node)

    if isinstance(value, SwiftValue):
        ranked = _fit_named(value.metadata, name)
        if ranked or name != "Swift.Optional":
            return ranked

    if name == "Swift.Optional" and _arguments(node):
        if value is None or (isinstance(value, abi.Tagged) and isinstance(value.type, abi.Optional)):
            return GOOD
        return fit(value, _arguments(node)[0])

    if isinstance(value, abi.Tagged):
        # A value tagged with a scalar type is of that type and of no other.
        if any(value.type is KNOWN_TYPES.get(scalar) for scalar in SCALARS):
            return EXACT if KNOWN_TYPES.get(name) is value.type else NO
        return WEAK

    if value is None:
        return NO

    if isinstance(value, SwiftSymbol):
        return _fit_object(value, node, name)

    if isinstance(value, bool):
        return EXACT if name == "Swift.Bool" else WEAK if name in INTEGERS else NO

    if isinstance(value, int):
        if name == "Swift.Int":
            return EXACT
        if name in INTEGERS or name in POINTERS:
            return GOOD
        # Anything else that is not a String may be given by its address; an enum, by its bits as a number.
        return NO if name == "Swift.String" else WEAK

    if isinstance(value, float):
        if name == "Swift.Double":
            return EXACT
        return GOOD if name in FLOATS or _last(name) == "CGFloat" else NO

    if isinstance(value, str):
        return EXACT if name == "Swift.String" else NO

    plain = name not in SCALARS and name not in POINTERS and name not in COLLECTIONS and node.kind not in CLASS_KINDS

    if isinstance(value, (bytes, bytearray)):
        # The bytes of a value passed by address, or of an enum.
        return WEAK if plain else NO

    if isinstance(value, dict):
        if name == "Swift.Dictionary":
            return GOOD
        return WEAK if plain and node.kind in STRUCT_KINDS else NO

    if isinstance(value, (list, tuple)):
        if name in SEQUENCES and isinstance(value, list):
            return GOOD
        # The stored properties of a struct, in order.
        return WEAK if plain and node.kind in STRUCT_KINDS else NO

    return WEAK
```

## How a value is passed

## hilda.swift.abi

ABI-level descriptions of Swift types.

A :class:`SwiftType` does not describe a Swift type in full. It only says how a value of the type crosses a function boundary (which machine scalars it is made of, or that it is passed by address) and how to convert it from and to a Python value. That is all the raw calling layer needs; see `docs/swift-abi/calling-convention.md`.

The scalars of a type are its *leaves*: the primitive fields left after flattening every struct and tuple. A value made of several leaves is handed to clang as a C struct with one field per leaf, and clang's `swiftcall` lowering, which is the one the Swift compiler itself uses, decides the registers.

### ArgumentError

Bases: `TypeError`

Raise when a Python value is not what a parameter of a Swift function takes.

Source code in `hilda/swift/abi.py`

```
class ArgumentError(TypeError):
    """Raise when a Python value is not what a parameter of a Swift function takes."""

    pass
```

### CScalar

A machine scalar: the C type that names it in an expression, and how to (un)pack it.

Source code in `hilda/swift/abi.py`

```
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
```

#### literal

```
literal(value: Union[int, float]) -> str
```

The C expression for a Python value of this scalar.

Source code in `hilda/swift/abi.py`

```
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
```

### SwiftType

How a Swift type is passed and returned, and how it converts from and to Python.

Source code in `hilda/swift/abi.py`

```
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
```

#### leaves

```
leaves: tuple[CScalar, ...]
```

The scalars of a directly passed value, in memory order.

#### lower

```
lower(swift: SwiftSupport, value: Any) -> tuple[Any, ...]
```

Convert a Python value into one Python number for each leaf.

Source code in `hilda/swift/abi.py`

```
def lower(self, swift: "SwiftSupport", value: Any) -> tuple[Any, ...]:
    """Convert a Python value into one Python number for each leaf."""
    raise NotImplementedError
```

#### lift

```
lift(swift: SwiftSupport, scalars: tuple[Any, ...], borrowed: bool = False) -> Any
```

Convert the numbers of the leaves into a Python value.

Parameters:

| Name       | Type   | Description                                                                                                                                                                                                                          | Default |
| ---------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| `borrowed` | `bool` | whether what the numbers were read from keeps the value. A String that is not borrowed is released once it is decoded. Nothing else is released either way: an object comes back as its address, with the reference the numbers had. | `False` |

Source code in `hilda/swift/abi.py`

```
def lift(self, swift: "SwiftSupport", scalars: tuple[Any, ...], borrowed: bool = False) -> Any:
    """
    Convert the numbers of the leaves into a Python value.

    :param borrowed: whether what the numbers were read from keeps the value. A String that is not
        borrowed is released once it is decoded. Nothing else is released either way: an object comes
        back as its address, with the reference the numbers had.
    """
    raise NotImplementedError
```

#### layout

```
layout() -> tuple[tuple[int, ...], int, int]
```

Returns:

| Type                               | Description                                                           |
| ---------------------------------- | --------------------------------------------------------------------- |
| `tuple[tuple[int, ...], int, int]` | (offset of each leaf, size, alignment), the size without tail padding |

Source code in `hilda/swift/abi.py`

```
def layout(self) -> tuple[tuple[int, ...], int, int]:
    """
    :return: (offset of each leaf, size, alignment), the size without tail padding
    """
    return natural_layout(self.leaves)
```

#### pack

```
pack(swift: SwiftSupport, value: Any) -> bytes
```

The in-memory representation of a Python value.

Source code in `hilda/swift/abi.py`

```
def pack(self, swift: "SwiftSupport", value: Any) -> bytes:
    """The in-memory representation of a Python value."""
    return self.pack_scalars(self.lower(swift, value))
```

#### pack_scalars

```
pack_scalars(scalars: tuple[Any, ...]) -> bytes
```

Put the numbers of the leaves where they are in memory.

Source code in `hilda/swift/abi.py`

```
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
```

#### unpack_scalars

```
unpack_scalars(data: bytes) -> tuple[Any, ...]
```

Read the numbers of the leaves out of memory.

Source code in `hilda/swift/abi.py`

```
def unpack_scalars(self, data: bytes) -> tuple[Any, ...]:
    """Read the numbers of the leaves out of memory."""
    leaves = self.leaves
    offsets, _, _ = self.layout()
    return tuple(struct.unpack_from("<" + leaf.fmt, data, offset)[0] for leaf, offset in zip(leaves, offsets))
```

#### unpack

```
unpack(swift: SwiftSupport, data: bytes) -> Any
```

Convert the in-memory representation into a Python value.

Source code in `hilda/swift/abi.py`

```
def unpack(self, swift: "SwiftSupport", data: bytes) -> Any:
    """Convert the in-memory representation into a Python value."""
    return self.lift(swift, self.unpack_scalars(data))
```

### Tagged

A Python value with the Swift type it is to be passed as.

Source code in `hilda/swift/abi.py`

```
@dataclass(frozen=True)
class Tagged:
    """A Python value with the Swift type it is to be passed as."""

    type: SwiftType
    value: Any
```

### Tuple

Bases: `SwiftType`

A tuple, or a struct given by its stored properties: `Tuple(Int, Double)`. The Python value is a tuple.

The fields are laid out one after the other at their natural alignment, which is the Swift layout unless a nested struct is more aligned than its own first field.

Source code in `hilda/swift/abi.py`

```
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
```

### Optional

Bases: `SwiftType`

`Optional<T>` of a directly passed type; `None` is `nil`.

Where the payload has a spare bit pattern, `nil` uses it: a null pointer, two zero words for a String, `2` for a Bool. Otherwise the payload is passed as integers and a tag byte follows, set to 1 for `nil`.

Source code in `hilda/swift/abi.py`

```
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
```

### Indirect

Bases: `SwiftType`

A value passed or returned by address: a generic parameter, an existential such as `Any`, a type of a library built with library evolution that is not `@frozen`, an `inout` parameter, or an aggregate too big for registers.

`Indirect(Int)` converts the value in memory from and to Python. `Indirect(size=24)` leaves it alone: as an argument the value is an address or `bytes`, and as a result it is the address of a `malloc` block the caller frees.

Source code in `hilda/swift/abi.py`

```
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
```

#### stride

```
stride: int
```

How much memory a value takes, which is what is allocated for a result.

### Bytes

Bases: `SwiftType`

A value given as the bytes it is in memory, with no conversion and no ownership: `Indirect(Bytes(24))`.

Source code in `hilda/swift/abi.py`

```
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
```

### Raw

Bases: `SwiftType`

A value of another type given as the numbers of its leaves, with no conversion and no ownership.

Source code in `hilda/swift/abi.py`

```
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
```

### natural_layout

```
natural_layout(leaves: tuple[CScalar, ...]) -> tuple[tuple[int, ...], int, int]
```

Lay scalars out one after the other, each at its natural alignment, as C and Swift both do for a flat struct.

Returns:

| Type                               | Description                                                        |
| ---------------------------------- | ------------------------------------------------------------------ |
| `tuple[tuple[int, ...], int, int]` | (offsets, size, alignment); size has no tail padding, as in Swift. |

Source code in `hilda/swift/abi.py`

```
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
```

### infer_type

```
infer_type(value: Any) -> SwiftType
```

The Swift type a bare Python value is passed as.

Source code in `hilda/swift/abi.py`

```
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
```

## hilda.swift.lowering

Decide how a value is passed, from the metadata of its type.

The registers a struct takes follow from the scalars it is made of and their offsets, which the metadata gives. Whether it is passed in registers at all does not: a struct of a library built with library evolution is passed by address unless it is `@frozen`, and nothing in the binary says which it is. `Resilience` answers that from the interface files of the SDK, and takes a guess without them.

### Aggregate

Bases: `SwiftType`

A struct or a tuple, with its fields where Swift puts them. It is given as a tuple or a dict.

Source code in `hilda/swift/lowering.py`

```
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
```

### Bits

Bases: `SwiftType`

A value whose bytes travel as integers, whatever they mean: an enum with a fixed layout, an optional that has no simpler form, a value of an opaque type. It is given as its `bytes`, or as an `int` that has the same bits, which for an enum without payloads is the number of the case.

Source code in `hilda/swift/lowering.py`

```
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
```

### Resilience

Tells whether a struct or an enum is resilient, that is, passed by address whatever it is made of.

`fixed` and `resilient` hold the qualified names of types to answer for without looking: `p.swift.resilience.fixed.add('MyKit.Point')`. A change to either applies from the next call on.

Source code in `hilda/swift/lowering.py`

```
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
```

#### overrides

```
overrides: tuple[frozenset[str], frozenset[str]]
```

What `fixed` and `resilient` hold. How a type is passed is only known for as long as this is the same.

#### sdk

```
sdk: Optional[str]
```

The path of the SDK whose interface files say which types are `@frozen`; None without Xcode.

#### reload

```
reload() -> None
```

Forget what was read about the modules and the images. `fixed` and `resilient` are kept.

Source code in `hilda/swift/lowering.py`

```
def reload(self) -> None:
    """Forget what was read about the modules and the images. ``fixed`` and ``resilient`` are kept."""
    self._modules.clear()
    self._images.clear()
```

### is_collection

```
is_collection(metadata: Metadata) -> bool
```

Whether a type is an Array, a Dictionary or a Set.

Source code in `hilda/swift/lowering.py`

```
def is_collection(metadata: Metadata) -> bool:
    """Whether a type is an Array, a Dictionary or a Set."""
    if metadata.kind != MetadataKind.STRUCT or metadata.descriptor is None:
        return False

    return metadata.descriptor.qualified_name in COLLECTIONS
```

### is_wrapped_value

```
is_wrapped_value(type_: SwiftType) -> bool
```

Whether a value that is passed this way has no Python equivalent, and is given as a SwiftValue: a struct, an enum, a collection, and whatever is passed by address.

Parameters:

| Name    | Type        | Description                                                | Default    |
| ------- | ----------- | ---------------------------------------------------------- | ---------- |
| `type_` | `SwiftType` | how values of the type are passed, as :func:lower gives it | *required* |

Source code in `hilda/swift/lowering.py`

```
def is_wrapped_value(type_: abi.SwiftType) -> bool:
    """
    Whether a value that is passed this way has no Python equivalent, and is given as a SwiftValue: a
    struct, an enum, a collection, and whatever is passed by address.

    :param type_: how values of the type are passed, as :func:`lower` gives it
    """
    return type_.indirect or type_ is abi.Collection or isinstance(type_, (Aggregate, Bits))
```

### has_dependent_layout

```
has_dependent_layout(swift: SwiftSupport, metadata: Metadata) -> bool
```

Whether the layout of a generic struct or enum depends on its generic arguments.

If it does, code written for the type in general cannot know the layout, and a method takes `self` by address even when the instance at hand would fit in registers. `Array<T>` does not depend on `T`: it is one pointer. `Optional<T>` does.

Source code in `hilda/swift/lowering.py`

```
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
```

### register_units

```
register_units(type_: SwiftType) -> int
```

How many registers a directly passed value takes: one for each floating point scalar, and one for each 8-byte chunk that holds integers, which are merged.

Source code in `hilda/swift/lowering.py`

```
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
```

### lower

```
lower(swift: SwiftSupport, metadata: Metadata) -> abi.SwiftType
```

Parameters:

| Name       | Type           | Description        | Default    |
| ---------- | -------------- | ------------------ | ---------- |
| `swift`    | `SwiftSupport` | Swift support      | *required* |
| `metadata` | `Metadata`     | metadata of a type | *required* |

Returns:

| Type        | Description                                                               |
| ----------- | ------------------------------------------------------------------------- |
| `SwiftType` | how a value of the type is passed. An Indirect type is passed by address. |

Source code in `hilda/swift/lowering.py`

```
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
```

## hilda.swift.call

Add the call of a Swift function to a script.

LLDB's clang knows the Swift calling convention: a function pointer type marked `swiftcall` puts the parameter marked `swift_context` in the context register (`self`), `swift_error_result` in the error register and `swift_indirect_result` in the indirect result register, and passes and returns structs the way the Swift compiler does. So a call is one C statement and no register is set by hand.

### InOut

Bytes a call is given the address of and may change, as the context register or as an argument: a `self` or an `inout` argument that is not in the memory of the process. `data` is what the call left there once it is over, also when the function threw.

Source code in `hilda/swift/call.py`

```
class InOut:
    """
    Bytes a call is given the address of and may change, as the context register or as an argument: a
    ``self`` or an ``inout`` argument that is not in the memory of the process. ``data`` is what the call
    left there once it is over, also when the function threw.
    """

    def __init__(self, data: bytes) -> None:
        self.data = bytes(data)

    def __repr__(self) -> str:
        return f"<InOut {len(self.data)} bytes>"
```

### CallBuilder

Collects the parameters of one call of a Swift function, and adds the call to a script.

Source code in `hilda/swift/call.py`

```
class CallBuilder:
    """Collects the parameters of one call of a Swift function, and adds the call to a script."""

    def __init__(self, script: Script, function: Address) -> None:
        """
        :param script: the script the call is added to
        :param function: the address of the function, or its mangled name
        """
        self._script = script
        self._function = function
        self._params: list[str] = []
        self._args: list[str] = []

    def _struct(self, leaves: tuple[CScalar, ...], offsets: Optional[tuple[int, ...]] = None) -> str:
        """
        Declare a struct with one field for each leaf and return its type.

        :param offsets: where Swift puts each leaf, if not at its natural offset. clang lowers a struct by the
            offsets of its fields, so they have to be the Swift ones.
        """
        name = self._script.name("s")
        fields: list[str] = []
        end = 0

        for i, leaf in enumerate(leaves):
            natural = (end + leaf.size - 1) & ~(leaf.size - 1)
            wanted = natural if offsets is None else offsets[i]
            attribute = ""

            if wanted != natural:
                # A nested struct is more aligned than its first field: say so, or the field lands too early.
                alignment = min(wanted & -wanted, 16) if wanted else 1
                if wanted < natural or (end + alignment - 1) & ~(alignment - 1) != wanted:
                    raise NotImplementedError(f"cannot give a C struct a field at offset {wanted}")

                attribute = f" __attribute__((aligned({alignment})))"

            fields.append(f"{leaf.c_type} f{i}{attribute};")
            end = wanted + leaf.size

        self._script.do(f"struct {name} {{ {' '.join(fields)} }};")
        return f"struct {name}"

    def add_direct(
        self, leaves: tuple[CScalar, ...], scalars: tuple[Any, ...], offsets: Optional[tuple[int, ...]] = None
    ) -> None:
        """Pass a value in registers."""
        if not leaves:
            return

        if len(leaves) == 1:
            self._params.append(leaves[0].c_type)
            self._args.append(leaves[0].literal(scalars[0]))
            return

        c_type = self._struct(leaves, offsets)
        variable = self._script.name("a")

        # One assignment for each field: see hilda.swift.script.WORD for why there is no initializer.
        self._script.do(f"{c_type} {variable};")
        for i, (leaf, scalar) in enumerate(zip(leaves, scalars)):
            self._script.do(f"{variable}.f{i} = {leaf.literal(scalar)};")

        self._params.append(c_type)
        self._args.append(variable)

    def add_address(self, address: int) -> None:
        """Pass the address of a value that already is in memory."""
        self._params.append(C_PTR.c_type)
        self._args.append(C_PTR.literal(address))

    def add_pointer(self, expression: str) -> None:
        """Pass a pointer given as a C expression, such as a buffer of the script."""
        self._params.append(C_PTR.c_type)
        self._args.append(f"(void *){expression}")

    def finish(
        self,
        result_leaves: tuple[CScalar, ...],
        context: Optional[str] = None,
        throws: bool = False,
        indirect_result: Optional[str] = None,
        result_offsets: Optional[tuple[int, ...]] = None,
    ) -> str:
        """
        Add the call to the script. The script then gives the scalars of the result, followed by the error
        the function threw, which is null if it did not.

        :param result_leaves: scalars of a result returned in registers; empty for none
        :param context: C expression for the context register, if the function takes one
        :param throws: whether the function has an error result
        :param indirect_result: C expression for the address the result is written to, if it is returned so
        :param result_offsets: where Swift puts each scalar of the result, if not at its natural offset
        :return: the name of the variable that holds the error, for the statements that follow the call
        """
        script = self._script
        params = list(self._params)
        args = list(self._args)
        error = script.name("error")

        if indirect_result is not None:
            params.insert(0, "__attribute__((swift_indirect_result)) void *")
            args.insert(0, f"(void *){indirect_result}")

        if context is not None or throws:
            # clang requires the error result to follow a context parameter.
            params.append("__attribute__((swift_context)) void *")
            args.append(f"(void *){context}" if context is not None else "(void *)0")

        if throws:
            params.append("__attribute__((swift_error_result)) void **")
            args.append(f"&{error}")

        if not result_leaves:
            return_type = "void"
        elif len(result_leaves) == 1:
            return_type = result_leaves[0].c_type
        else:
            return_type = self._struct(result_leaves, result_offsets)

        function_type = script.name("fn")
        script.do(
            f"typedef __attribute__((swiftcall)) {return_type} (*{function_type})({', '.join(params) or 'void'});"
        )
        script.do(f"void *{error} = 0;")
        call = f"(({function_type})({script.function(self._function)}))({', '.join(args)})"

        if not result_leaves:
            script.do(f"{call};")
        else:
            result = script.name("r")
            script.do(f"{return_type} {result} = {call};")
            if len(result_leaves) == 1:
                script.scalar(result, result_leaves[0])
            else:
                for i, leaf in enumerate(result_leaves):
                    script.scalar(f"{result}.f{i}", leaf)

        script.scalar(error, C_PTR)
        return error
```

#### add_direct

```
add_direct(leaves: tuple[CScalar, ...], scalars: tuple[Any, ...], offsets: Optional[tuple[int, ...]] = None) -> None
```

Pass a value in registers.

Source code in `hilda/swift/call.py`

```
def add_direct(
    self, leaves: tuple[CScalar, ...], scalars: tuple[Any, ...], offsets: Optional[tuple[int, ...]] = None
) -> None:
    """Pass a value in registers."""
    if not leaves:
        return

    if len(leaves) == 1:
        self._params.append(leaves[0].c_type)
        self._args.append(leaves[0].literal(scalars[0]))
        return

    c_type = self._struct(leaves, offsets)
    variable = self._script.name("a")

    # One assignment for each field: see hilda.swift.script.WORD for why there is no initializer.
    self._script.do(f"{c_type} {variable};")
    for i, (leaf, scalar) in enumerate(zip(leaves, scalars)):
        self._script.do(f"{variable}.f{i} = {leaf.literal(scalar)};")

    self._params.append(c_type)
    self._args.append(variable)
```

#### add_address

```
add_address(address: int) -> None
```

Pass the address of a value that already is in memory.

Source code in `hilda/swift/call.py`

```
def add_address(self, address: int) -> None:
    """Pass the address of a value that already is in memory."""
    self._params.append(C_PTR.c_type)
    self._args.append(C_PTR.literal(address))
```

#### add_pointer

```
add_pointer(expression: str) -> None
```

Pass a pointer given as a C expression, such as a buffer of the script.

Source code in `hilda/swift/call.py`

```
def add_pointer(self, expression: str) -> None:
    """Pass a pointer given as a C expression, such as a buffer of the script."""
    self._params.append(C_PTR.c_type)
    self._args.append(f"(void *){expression}")
```

#### finish

```
finish(result_leaves: tuple[CScalar, ...], context: Optional[str] = None, throws: bool = False, indirect_result: Optional[str] = None, result_offsets: Optional[tuple[int, ...]] = None) -> str
```

Add the call to the script. The script then gives the scalars of the result, followed by the error the function threw, which is null if it did not.

Parameters:

| Name              | Type                        | Description                                                                 | Default    |
| ----------------- | --------------------------- | --------------------------------------------------------------------------- | ---------- |
| `result_leaves`   | `tuple[CScalar, ...]`       | scalars of a result returned in registers; empty for none                   | *required* |
| `context`         | `Optional[str]`             | C expression for the context register, if the function takes one            | `None`     |
| `throws`          | `bool`                      | whether the function has an error result                                    | `False`    |
| `indirect_result` | `Optional[str]`             | C expression for the address the result is written to, if it is returned so | `None`     |
| `result_offsets`  | `Optional[tuple[int, ...]]` | where Swift puts each scalar of the result, if not at its natural offset    | `None`     |

Returns:

| Type  | Description                                                                            |
| ----- | -------------------------------------------------------------------------------------- |
| `str` | the name of the variable that holds the error, for the statements that follow the call |

Source code in `hilda/swift/call.py`

```
def finish(
    self,
    result_leaves: tuple[CScalar, ...],
    context: Optional[str] = None,
    throws: bool = False,
    indirect_result: Optional[str] = None,
    result_offsets: Optional[tuple[int, ...]] = None,
) -> str:
    """
    Add the call to the script. The script then gives the scalars of the result, followed by the error
    the function threw, which is null if it did not.

    :param result_leaves: scalars of a result returned in registers; empty for none
    :param context: C expression for the context register, if the function takes one
    :param throws: whether the function has an error result
    :param indirect_result: C expression for the address the result is written to, if it is returned so
    :param result_offsets: where Swift puts each scalar of the result, if not at its natural offset
    :return: the name of the variable that holds the error, for the statements that follow the call
    """
    script = self._script
    params = list(self._params)
    args = list(self._args)
    error = script.name("error")

    if indirect_result is not None:
        params.insert(0, "__attribute__((swift_indirect_result)) void *")
        args.insert(0, f"(void *){indirect_result}")

    if context is not None or throws:
        # clang requires the error result to follow a context parameter.
        params.append("__attribute__((swift_context)) void *")
        args.append(f"(void *){context}" if context is not None else "(void *)0")

    if throws:
        params.append("__attribute__((swift_error_result)) void **")
        args.append(f"&{error}")

    if not result_leaves:
        return_type = "void"
    elif len(result_leaves) == 1:
        return_type = result_leaves[0].c_type
    else:
        return_type = self._struct(result_leaves, result_offsets)

    function_type = script.name("fn")
    script.do(
        f"typedef __attribute__((swiftcall)) {return_type} (*{function_type})({', '.join(params) or 'void'});"
    )
    script.do(f"void *{error} = 0;")
    call = f"(({function_type})({script.function(self._function)}))({', '.join(args)})"

    if not result_leaves:
        script.do(f"{call};")
    else:
        result = script.name("r")
        script.do(f"{return_type} {result} = {call};")
        if len(result_leaves) == 1:
            script.scalar(result, result_leaves[0])
        else:
            for i, leaf in enumerate(result_leaves):
                script.scalar(f"{result}.f{i}", leaf)

    script.scalar(error, C_PTR)
    return error
```

### direct_leaves

```
direct_leaves(type_: SwiftType) -> tuple[CScalar, ...]
```

The scalars a result of this type comes back in, or none if it is returned by address.

Source code in `hilda/swift/call.py`

```
def direct_leaves(type_: SwiftType) -> tuple[CScalar, ...]:
    """The scalars a result of this type comes back in, or none if it is returned by address."""
    return () if type_.indirect else type_.leaves
```

## hilda.swift.script

Run C and Objective-C in the process as one LLDB expression.

Each evaluation is a compilation and a round trip to the process, so what belongs together goes in one :class:`Script`: the calls, the bytes they are given the address of, and what is wanted back. A call of a Swift function is added to a script by :class:`hilda.swift.call.CallBuilder`.

### Script

C and Objective-C statements that the process runs as one LLDB expression, and what they leave.

What a method returns as a `str` is a C expression, to use in what is added next: the name of a variable or of a buffer, or a call.

Source code in `hilda/swift/script.py`

```
class Script:
    """
    C and Objective-C statements that the process runs as one LLDB expression, and what they leave.

    What a method returns as a ``str`` is a C expression, to use in what is added next: the name of a
    variable or of a buffer, or a call.
    """

    def __init__(self, swift: "SwiftSupport") -> None:
        self._swift = swift
        self._statements: list[str] = []
        self._names = 0
        #: (expression, scalar) of each value the script evaluates to.
        self._scalars: list[tuple[str, CScalar]] = []
        #: The bytes of each buffer that is too long to be spelled out, by its name.
        self._blocks: dict[str, bytes] = {}
        #: (name, size) of each buffer whose content comes back once the script has run.
        self._read_back: list[tuple[str, int]] = []

    def name(self, stem: str) -> str:
        """A name no other declaration of the script has."""
        self._names += 1
        return f"{PREFIX}{stem}{self._names}"

    def do(self, statement: str) -> None:
        """Add a statement or a declaration."""
        self._statements.append(statement)

    def variable(self, expression: str) -> str:
        """Keep the word an expression evaluates to in a variable, and return its name."""
        name = self.name("v")
        self.do(f"intptr_t {name} = (intptr_t)({expression});")
        return name

    def function(self, function: Address) -> str:
        """A pointer through which a function of the process can be called."""
        return self._swift.client._function_pointer_expression(f"0x{self._swift.address_of(function):x}")

    def call(self, function: Address, *arguments: Union[int, str]) -> str:
        """
        Call a C function with words. The call evaluates to the word the function returns.

        :param arguments: a word, or a C expression for one
        """
        parameters = ", ".join(["intptr_t"] * len(arguments))
        words = ", ".join(f"(intptr_t)({self._word(argument)})" for argument in arguments)
        return f"((intptr_t (*)({parameters}))({self.function(function)}))({words})"

    def message(self, receiver: Union[int, str], selector: str, *arguments: Union[int, str]) -> str:
        """Send an Objective-C message. The call evaluates to the word the method returns."""
        return self.call("objc_msgSend", receiver, self.call("sel_getUid", f'"{selector}"'), *arguments)

    def buffer(self, data: bytes, read_back: bool = False) -> str:
        """
        Put bytes where the statements can read and change them for as long as the script runs, and return
        a pointer to them.

        :param read_back: whether :meth:`run` gives what the statements left there
        """
        variable = self.name("b")
        size = max(len(data), 1)

        if size <= MAX_INLINE_BUFFER:
            self._declare_buffer(variable, data.ljust(size, b"\0"))
        else:
            self._blocks[variable] = data

        if read_back:
            self._read_back.append((variable, len(data)))

        return variable

    def scalar(self, expression: str, scalar: CScalar) -> None:
        """Have :meth:`run` give the value of an expression."""
        self._scalars.append((expression, scalar))

    def word(self, expression: Union[int, str]) -> None:
        """Have :meth:`run` give the value of an expression, as an unsigned word."""
        self.scalar(self._word(expression), C_U64)

    def run(self) -> tuple[list[Any], list[bytes]]:
        """
        Evaluate the script in the process.

        :return: the scalars and the words, then what was left in each buffer that is read back, both in
            the order they were asked for
        """
        client = self._swift.client
        offsets, size, alignment = natural_layout(tuple(scalar for _, scalar in self._scalars))
        inline: dict[str, int] = {}

        for variable, length in self._read_back:
            if variable not in self._blocks and length:
                # An array of bytes has no alignment: each one follows what is before it.
                inline[variable] = size
                size += length

        size = max((size + alignment - 1) & ~(alignment - 1), 1)

        with contextlib.ExitStack() as stack:
            # The longer buffers are in memory LLDB allocates, which takes no evaluation.
            blocks = {
                variable: stack.enter_context(self._swift._scratch(data)) for variable, data in self._blocks.items()
            }
            value = client._evaluate_expression_value(
                self._expression(blocks, inline), lldb.eLanguageTypeObjC_plus_plus
            )
            raw = value.GetData().ReadRawData(lldb.SBError(), 0, size)
            if raw is None or len(raw) < size:
                raise EvaluatingExpressionError("failed to read what the expression evaluated to")

            scalars = [
                struct.unpack_from("<" + scalar.fmt, raw, offset)[0]
                for (_, scalar), offset in zip(self._scalars, offsets)
            ]
            buffers: list[bytes] = []
            for variable, length in self._read_back:
                if variable in blocks:
                    buffers.append(client.peek(blocks[variable], length))
                else:
                    buffers.append(bytes(raw[inline[variable] : inline[variable] + length]) if length else b"")

        return scalars, buffers

    @staticmethod
    def _word(value: Union[int, str]) -> str:
        return f"0x{int(value) & 0xFFFFFFFFFFFFFFFF:x}ULL" if isinstance(value, int) else value

    def _declare_buffer(self, variable: str, data: bytes) -> None:
        self.do(f"__attribute__((aligned({BUFFER_ALIGNMENT}))) unsigned char {variable}[{len(data)}];")

        # Whole words first, then the bytes that are left.
        words = len(data) // 8
        for index in range(words):
            word = int.from_bytes(data[index * 8 : index * 8 + 8], "little")
            self.do(f"(({WORD} *){variable})[{index}] = 0x{word:x}ULL;")

        for index in range(words * 8, len(data)):
            self.do(f"{variable}[{index}] = 0x{data[index]:02x};")

    def _expression(self, blocks: dict[str, int], inline: dict[str, int]) -> str:
        """
        :param blocks: where each of the longer buffers is in the memory of the process
        :param inline: the buffers that come back with what the expression evaluates to
        """
        fields = [
            *(f"{scalar.c_type} f{index};" for index, (_, scalar) in enumerate(self._scalars)),
            *(f"unsigned char {variable}[{length}];" for variable, length in self._read_back if variable in inline),
        ]
        return "\n".join([
            f"typedef unsigned long long __attribute__((may_alias)) {WORD};",
            *(
                f"unsigned char *{variable} = (unsigned char *)0x{address:x}ULL;"
                for variable, address in blocks.items()
            ),
            *self._statements,
            f"struct {{ {' '.join(fields) or 'unsigned char unused;'} }} {PREFIX}out;",
            *(
                f"{PREFIX}out.f{index} = ({scalar.c_type})({expression});"
                for index, (expression, scalar) in enumerate(self._scalars)
            ),
            *(
                f"for (volatile unsigned long i = 0; i < {length}; i++) {PREFIX}out.{variable}[i] = {variable}[i];"
                for variable, length in self._read_back
                if variable in inline
            ),
            f"{PREFIX}out",
        ])
```

#### name

```
name(stem: str) -> str
```

A name no other declaration of the script has.

Source code in `hilda/swift/script.py`

```
def name(self, stem: str) -> str:
    """A name no other declaration of the script has."""
    self._names += 1
    return f"{PREFIX}{stem}{self._names}"
```

#### do

```
do(statement: str) -> None
```

Add a statement or a declaration.

Source code in `hilda/swift/script.py`

```
def do(self, statement: str) -> None:
    """Add a statement or a declaration."""
    self._statements.append(statement)
```

#### variable

```
variable(expression: str) -> str
```

Keep the word an expression evaluates to in a variable, and return its name.

Source code in `hilda/swift/script.py`

```
def variable(self, expression: str) -> str:
    """Keep the word an expression evaluates to in a variable, and return its name."""
    name = self.name("v")
    self.do(f"intptr_t {name} = (intptr_t)({expression});")
    return name
```

#### function

```
function(function: Address) -> str
```

A pointer through which a function of the process can be called.

Source code in `hilda/swift/script.py`

```
def function(self, function: Address) -> str:
    """A pointer through which a function of the process can be called."""
    return self._swift.client._function_pointer_expression(f"0x{self._swift.address_of(function):x}")
```

#### call

```
call(function: Address, *arguments: Union[int, str]) -> str
```

Call a C function with words. The call evaluates to the word the function returns.

Parameters:

| Name        | Type              | Description                       | Default |
| ----------- | ----------------- | --------------------------------- | ------- |
| `arguments` | `Union[int, str]` | a word, or a C expression for one | `()`    |

Source code in `hilda/swift/script.py`

```
def call(self, function: Address, *arguments: Union[int, str]) -> str:
    """
    Call a C function with words. The call evaluates to the word the function returns.

    :param arguments: a word, or a C expression for one
    """
    parameters = ", ".join(["intptr_t"] * len(arguments))
    words = ", ".join(f"(intptr_t)({self._word(argument)})" for argument in arguments)
    return f"((intptr_t (*)({parameters}))({self.function(function)}))({words})"
```

#### message

```
message(receiver: Union[int, str], selector: str, *arguments: Union[int, str]) -> str
```

Send an Objective-C message. The call evaluates to the word the method returns.

Source code in `hilda/swift/script.py`

```
def message(self, receiver: Union[int, str], selector: str, *arguments: Union[int, str]) -> str:
    """Send an Objective-C message. The call evaluates to the word the method returns."""
    return self.call("objc_msgSend", receiver, self.call("sel_getUid", f'"{selector}"'), *arguments)
```

#### buffer

```
buffer(data: bytes, read_back: bool = False) -> str
```

Put bytes where the statements can read and change them for as long as the script runs, and return a pointer to them.

Parameters:

| Name        | Type   | Description                                            | Default |
| ----------- | ------ | ------------------------------------------------------ | ------- |
| `read_back` | `bool` | whether :meth:run gives what the statements left there | `False` |

Source code in `hilda/swift/script.py`

```
def buffer(self, data: bytes, read_back: bool = False) -> str:
    """
    Put bytes where the statements can read and change them for as long as the script runs, and return
    a pointer to them.

    :param read_back: whether :meth:`run` gives what the statements left there
    """
    variable = self.name("b")
    size = max(len(data), 1)

    if size <= MAX_INLINE_BUFFER:
        self._declare_buffer(variable, data.ljust(size, b"\0"))
    else:
        self._blocks[variable] = data

    if read_back:
        self._read_back.append((variable, len(data)))

    return variable
```

#### scalar

```
scalar(expression: str, scalar: CScalar) -> None
```

Have :meth:`run` give the value of an expression.

Source code in `hilda/swift/script.py`

```
def scalar(self, expression: str, scalar: CScalar) -> None:
    """Have :meth:`run` give the value of an expression."""
    self._scalars.append((expression, scalar))
```

#### word

```
word(expression: Union[int, str]) -> None
```

Have :meth:`run` give the value of an expression, as an unsigned word.

Source code in `hilda/swift/script.py`

```
def word(self, expression: Union[int, str]) -> None:
    """Have :meth:`run` give the value of an expression, as an unsigned word."""
    self.scalar(self._word(expression), C_U64)
```

#### run

```
run() -> tuple[list[Any], list[bytes]]
```

Evaluate the script in the process.

Returns:

| Type                            | Description                                                                                                           |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `tuple[list[Any], list[bytes]]` | the scalars and the words, then what was left in each buffer that is read back, both in the order they were asked for |

Source code in `hilda/swift/script.py`

```
def run(self) -> tuple[list[Any], list[bytes]]:
    """
    Evaluate the script in the process.

    :return: the scalars and the words, then what was left in each buffer that is read back, both in
        the order they were asked for
    """
    client = self._swift.client
    offsets, size, alignment = natural_layout(tuple(scalar for _, scalar in self._scalars))
    inline: dict[str, int] = {}

    for variable, length in self._read_back:
        if variable not in self._blocks and length:
            # An array of bytes has no alignment: each one follows what is before it.
            inline[variable] = size
            size += length

    size = max((size + alignment - 1) & ~(alignment - 1), 1)

    with contextlib.ExitStack() as stack:
        # The longer buffers are in memory LLDB allocates, which takes no evaluation.
        blocks = {
            variable: stack.enter_context(self._swift._scratch(data)) for variable, data in self._blocks.items()
        }
        value = client._evaluate_expression_value(
            self._expression(blocks, inline), lldb.eLanguageTypeObjC_plus_plus
        )
        raw = value.GetData().ReadRawData(lldb.SBError(), 0, size)
        if raw is None or len(raw) < size:
            raise EvaluatingExpressionError("failed to read what the expression evaluated to")

        scalars = [
            struct.unpack_from("<" + scalar.fmt, raw, offset)[0]
            for (_, scalar), offset in zip(self._scalars, offsets)
        ]
        buffers: list[bytes] = []
        for variable, length in self._read_back:
            if variable in blocks:
                buffers.append(client.peek(blocks[variable], length))
            else:
                buffers.append(bytes(raw[inline[variable] : inline[variable] + length]) if length else b"")

    return scalars, buffers
```

## hilda.swift.process

Running a piece of Swift support with the debugged process stopped.

### while_stopped

```
while_stopped(client: str) -> Callable[[Method], Method]
```

Make a method run with the process stopped, the way `p.call()` does. The memory of a running process cannot be read, and what a method reads in several steps has to be of one moment anyway.

A process that was running goes on when the method returns. Methods that call each other stop it once.

Parameters:

| Name     | Type  | Description                                                                                                                        | Default    |
| -------- | ----- | ---------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| `client` | `str` | where the object of the method keeps its Hilda client: the name of an attribute, or a dotted path to one, such as '\_swift.client' | *required* |

Source code in `hilda/swift/process.py`

```
def while_stopped(client: str) -> Callable[[Method], Method]:
    """
    Make a method run with the process stopped, the way ``p.call()`` does. The memory of a running process
    cannot be read, and what a method reads in several steps has to be of one moment anyway.

    A process that was running goes on when the method returns. Methods that call each other stop it once.

    :param client: where the object of the method keeps its Hilda client: the name of an attribute, or a
        dotted path to one, such as ``'_swift.client'``
    """
    get_client = operator.attrgetter(client)

    def decorate(method: Method) -> Method:
        @functools.wraps(method)
        def wrapper(self: Any, /, *args: Any, **kwargs: Any) -> Any:
            hilda: HildaClient = get_client(self)
            process: Any = hilda.process
            if process.GetState() != lldb.eStateRunning:
                return method(self, *args, **kwargs)

            hilda.stop()
            try:
                return method(self, *args, **kwargs)
            finally:
                _resume(hilda)

        return cast(Method, wrapper)

    return decorate
```

## Signatures and names

## hilda.swift.signature

Read the signature of a Swift function out of the demangling tree of its symbol.

The mangled name records the declared signature: the type the function is a member of, the labels, the type of each parameter and of the result, `throws` and `async`, and the generic parameters with their constraints. It does not record `mutating`.

### UnsupportedSymbolError

Bases: `NotImplementedError`

Raise for a symbol that is not a function this module can describe.

Source code in `hilda/swift/signature.py`

```
class UnsupportedSymbolError(NotImplementedError):
    """Raise for a symbol that is not a function this module can describe."""

    pass
```

### Requirement

`T: P`: a generic parameter of the function, by depth and index, and a protocol.

Source code in `hilda/swift/signature.py`

```
@dataclass
class Requirement:
    """``T: P``: a generic parameter of the function, by depth and index, and a protocol."""

    depth: int
    index: int
    protocol: Node
```

### Signature

Source code in `hilda/swift/signature.py`

```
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
```

#### has_self

```
has_self: bool
```

Whether a call takes an instance.

### parse_signature

```
parse_signature(tree: Optional[Node]) -> Signature
```

Parameters:

| Name   | Type             | Description                 | Default    |
| ------ | ---------------- | --------------------------- | ---------- |
| `tree` | `Optional[Node]` | demangling tree of a symbol | *required* |

Raises:

| Type                     | Description                                                             |
| ------------------------ | ----------------------------------------------------------------------- |
| `UnsupportedSymbolError` | the symbol is not a function, or is of a kind this module does not know |

Source code in `hilda/swift/signature.py`

```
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
```

## hilda.swift.demangle

Demangle Swift symbols on the host, with the `swift-demangle` of the Xcode toolchain.

The tool prints the parse tree of a symbol, which names the kind of every type in a signature (struct, class, enum, protocol). The demangled text does not, and the kind decides how a value is passed.

### SwiftDemangleError

Bases: `HildaException`

Raise when swift-demangle is missing or its output cannot be read.

Source code in `hilda/swift/demangle.py`

```
class SwiftDemangleError(HildaException):
    """Raise when swift-demangle is missing or its output cannot be read."""

    pass
```

### Node

A node of a demangling tree.

Source code in `hilda/swift/demangle.py`

```
@dataclass
class Node:
    """A node of a demangling tree."""

    kind: str
    text: Optional[str] = None
    index: Optional[int] = None
    children: list["Node"] = field(default_factory=list)

    def child(self, *kinds: str) -> Optional["Node"]:
        """The first child of one of the given kinds."""
        for child in self.children:
            if child.kind in kinds:
                return child

        return None

    def unwrap(self) -> "Node":
        """The node itself, out of the ``Type`` nodes a tree wraps a type in."""
        node = self
        while node.kind == "Type" and node.children:
            node = node.children[0]

        return node

    def __repr__(self) -> str:
        text = f" {self.text!r}" if self.text is not None else ""
        index = f" #{self.index}" if self.index is not None else ""
        return f"<Node {self.kind}{text}{index} children={len(self.children)}>"
```

#### child

```
child(*kinds: str) -> Optional[Node]
```

The first child of one of the given kinds.

Source code in `hilda/swift/demangle.py`

```
def child(self, *kinds: str) -> Optional["Node"]:
    """The first child of one of the given kinds."""
    for child in self.children:
        if child.kind in kinds:
            return child

    return None
```

#### unwrap

```
unwrap() -> Node
```

The node itself, out of the `Type` nodes a tree wraps a type in.

Source code in `hilda/swift/demangle.py`

```
def unwrap(self) -> "Node":
    """The node itself, out of the ``Type`` nodes a tree wraps a type in."""
    node = self
    while node.kind == "Type" and node.children:
        node = node.children[0]

    return node
```

### is_swift_symbol

```
is_swift_symbol(name: Optional[str]) -> bool
```

Whether a symbol name is a Swift mangled name.

Source code in `hilda/swift/demangle.py`

```
def is_swift_symbol(name: Optional[str]) -> bool:
    """Whether a symbol name is a Swift mangled name."""
    return bool(name) and name.startswith(SWIFT_PREFIXES)
```

### demangle

```
demangle(names: list[str], simplified: bool = False) -> list[str]
```

Demangle symbol names.

Parameters:

| Name         | Type        | Description                                                           | Default    |
| ------------ | ----------- | --------------------------------------------------------------------- | ---------- |
| `names`      | `list[str]` | mangled names; a name that is not a Swift symbol comes back unchanged | *required* |
| `simplified` | `bool`      | leave module names and other noise out                                | `False`    |

Returns:

| Type        | Description              |
| ----------- | ------------------------ |
| `list[str]` | one string for each name |

Source code in `hilda/swift/demangle.py`

```
def demangle(names: list[str], simplified: bool = False) -> list[str]:
    """
    Demangle symbol names.

    :param names: mangled names; a name that is not a Swift symbol comes back unchanged
    :param simplified: leave module names and other noise out
    :return: one string for each name
    """
    if not names:
        return []

    arguments = ["--compact"]
    if simplified:
        arguments.append("--simplified")

    lines = _run(arguments, names).split("\n")[: len(names)]
    if len(lines) != len(names):
        raise SwiftDemangleError("swift-demangle did not answer for every name")

    return lines
```

### demangle_trees

```
demangle_trees(names: list[str]) -> list[Optional[Node]]
```

Parse symbol names.

Parameters:

| Name    | Type        | Description   | Default    |
| ------- | ----------- | ------------- | ---------- |
| `names` | `list[str]` | mangled names | *required* |

Returns:

| Type                   | Description                                                                  |
| ---------------------- | ---------------------------------------------------------------------------- |
| `list[Optional[Node]]` | the root :class:Node of each name, or None for a name that does not demangle |

Source code in `hilda/swift/demangle.py`

```
def demangle_trees(names: list[str]) -> list[Optional[Node]]:
    """
    Parse symbol names.

    :param names: mangled names
    :return: the root :class:`Node` of each name, or None for a name that does not demangle
    """
    if not names:
        return []

    trees: dict[str, Node] = {}
    current: Optional[str] = None
    stack: list[Node] = []

    for line in _run(["--expand"], names).split("\n"):
        if line.startswith(_HEADER):
            current = line[len(_HEADER) :]
            stack = []
            continue

        match = _NODE.match(line)
        if match is None or current is None:
            # The demangled text follows each tree and ends it.
            continue

        indent, kind, text, index = match.groups()
        depth = len(indent) // 2
        node = Node(kind=kind, text=text, index=int(index) if index is not None else None)

        if depth == 0:
            trees[current] = node
            stack = [node]
            continue

        del stack[depth:]
        if not stack:
            continue

        stack[-1].children.append(node)
        stack.append(node)

    return [trees.get(name) for name in names]
```

## hilda.swift.mangle

Mangle the name of a type into the string the Swift runtime looks the type up by, which is also what the symbols of its members start with.

A type inside a symbol cannot be cut out of the symbol name, because it may be written as a substitution of something earlier in the name. So the type is mangled again, from its tree, in the long form: no substitutions, which the runtime accepts as well. A type that is known by its descriptor, or by its name as Swift writes it, is mangled the same way.

### UnsupportedTypeError

Bases: `NotImplementedError`

Raise for a type this module cannot mangle.

Source code in `hilda/swift/mangle.py`

```
class UnsupportedTypeError(NotImplementedError):
    """Raise for a type this module cannot mangle."""

    pass
```

### mangle_type

```
mangle_type(node: Node) -> str
```

Parameters:

| Name   | Type   | Description                 | Default    |
| ------ | ------ | --------------------------- | ---------- |
| `node` | `Node` | a type of a demangling tree | *required* |

Returns:

| Type  | Description                                                                                                                 |
| ----- | --------------------------------------------------------------------------------------------------------------------------- |
| `str` | its mangled name, without a $s prefix. A generic parameter stays one: the name is then looked up in the type that binds it. |

Raises:

| Type                   | Description                                       |
| ---------------------- | ------------------------------------------------- |
| `UnsupportedTypeError` | the type is of a kind this function does not know |

Source code in `hilda/swift/mangle.py`

```
def mangle_type(node: Node) -> str:
    """
    :param node: a type of a demangling tree
    :return: its mangled name, without a ``$s`` prefix. A generic parameter stays one: the name is then
        looked up in the type that binds it.
    :raise UnsupportedTypeError: the type is of a kind this function does not know
    """
    node = node.unwrap()
    kind = node.kind

    if kind == "DependentGenericParamType":
        depth, index = node.children[0].index or 0, node.children[1].index or 0
        if depth == 0:
            return "x" if index == 0 else "q" + _index(index - 1)

        return "qd" + _index(depth - 1) + _index(index)

    if kind in NOMINAL_KINDS or kind in BOUND_GENERIC_KINDS:
        arguments: list[list[str]] = []
        mangled = _nominal(node, arguments)
        if any(arguments):
            mangled += "y" + "_".join("".join(level) for level in arguments) + "G"

        return mangled

    if kind == "Tuple":
        if not node.children:
            return "yt"

        elements: list[str] = []
        for element in node.children:
            label = element.child("TupleElementName")
            mangled = mangle_type(element.child("Type"))
            elements.append(mangled + (_identifier(label.text) if label is not None else ""))

        return _type_list(elements) + "t"

    if kind in ("FunctionType", "NoEscapeFunctionType"):
        if node.child("AsyncAnnotation", "TypedThrowsAnnotation", "GlobalActorFunctionType") is not None:
            raise UnsupportedTypeError("cannot mangle this function type")

        parameters = node.child("ArgumentTuple").children[0].unwrap()
        if parameters.kind == "Tuple":
            parameters_mangled = _type_list([mangle_type(e.child("Type")) for e in parameters.children])
        else:
            parameters_mangled = mangle_type(parameters)

        result = mangle_type(node.child("ReturnType").children[0])
        throws = "K" if node.child("ThrowsAnnotation") is not None else ""
        return result + parameters_mangled + throws + ("XE" if kind == "NoEscapeFunctionType" else "c")

    if kind == "Metatype":
        return mangle_type(node.children[-1]) + "m"

    if kind == "ExistentialMetatype":
        return mangle_type(node.children[-1]) + "Xp"

    if kind == "ProtocolList":
        protocols = [_protocol(protocol) for protocol in node.children[0].children]
        return _type_list(protocols) + "p"

    if kind == "ProtocolListWithAnyObject":
        protocols = [_protocol(protocol) for protocol in node.children[0].children[0].children]
        return _type_list(protocols) + "Xl"

    if kind == "ProtocolListWithClass":
        protocols = [_protocol(protocol) for protocol in node.children[0].children[0].children]
        return _type_list(protocols) + mangle_type(node.children[1]) + "Xc"

    if kind == "ExistentialType" or kind == "ConstrainedExistential":
        return mangle_type(node.children[0])

    raise UnsupportedTypeError(f"cannot mangle a {kind}")
```

### qualified_name

```
qualified_name(node: Node) -> str
```

`Module.Outer.Name` of a nominal type of a demangling tree, without generic arguments.

Source code in `hilda/swift/mangle.py`

```
def qualified_name(node: Node) -> str:
    """``Module.Outer.Name`` of a nominal type of a demangling tree, without generic arguments."""
    node = node.unwrap()

    if node.kind in BOUND_GENERIC_KINDS:
        return qualified_name(node.children[0])

    if node.kind == "Module":
        return node.text

    if node.kind == "Extension":
        return qualified_name(node.children[1])

    if node.kind in NOMINAL_KINDS:
        name = node.children[1]
        text = name.children[1].text if name.kind == "PrivateDeclName" else name.text
        return f"{qualified_name(node.children[0])}.{text}"

    raise UnsupportedTypeError(f"a {node.kind} has no qualified name")
```

### mangle_descriptor

```
mangle_descriptor(descriptor: ContextDescriptor) -> Optional[str]
```

Parameters:

| Name         | Type                | Description                                      | Default    |
| ------------ | ------------------- | ------------------------------------------------ | ---------- |
| `descriptor` | `ContextDescriptor` | the descriptor of a nominal type, or of a module | *required* |

Returns:

| Type            | Description                                                                                                                                                |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Optional[str]` | its mangled name, without generic arguments and without a $s prefix; None for a type that has no name of this form, such as one declared inside a function |

Source code in `hilda/swift/mangle.py`

```
def mangle_descriptor(descriptor: "ContextDescriptor") -> Optional[str]:
    """
    :param descriptor: the descriptor of a nominal type, or of a module
    :return: its mangled name, without generic arguments and without a ``$s`` prefix; None for a type that
        has no name of this form, such as one declared inside a function
    """
    standard = STANDARD_TYPES.get(descriptor.qualified_name)
    if standard is not None:
        return standard

    try:
        if descriptor.kind == CONTEXT_MODULE:
            return _module(descriptor.name)

        letter = DESCRIPTOR_KINDS.get(descriptor.kind)
        parent = mangle_descriptor(descriptor.parent) if descriptor.parent is not None else None
        if letter is None or parent is None:
            return None

        return parent + _identifier(descriptor.name) + letter
    except UnsupportedTypeError:
        return None
```

### mangle_candidates

```
mangle_candidates(path: Sequence[str]) -> list[str]
```

Parameters:

| Name   | Type            | Description                                                              | Default    |
| ------ | --------------- | ------------------------------------------------------------------------ | ---------- |
| `path` | `Sequence[str]` | the components of the qualified name of a nominal type, its module first | *required* |

Returns:

| Type        | Description                                                                                                                                                                                                                                         |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `list[str]` | the mangled names the type may have, without a $s prefix: a name as Swift writes it does not say whether the type, and each type it is nested in, is a class, a struct or an enum. None if a component is not an identifier this module can mangle. |

Source code in `hilda/swift/mangle.py`

```
def mangle_candidates(path: Sequence[str]) -> list[str]:
    """
    :param path: the components of the qualified name of a nominal type, its module first
    :return: the mangled names the type may have, without a ``$s`` prefix: a name as Swift writes it does
        not say whether the type, and each type it is nested in, is a class, a struct or an enum. None if a
        component is not an identifier this module can mangle.
    """
    try:
        candidates = [_module(path[0])]
        for component in path[1:]:
            identifier = _identifier(component)
            candidates = [
                candidate + identifier + letter for candidate in candidates for letter in DESCRIPTOR_KINDS.values()
            ]
    except UnsupportedTypeError:
        return []

    return candidates
```

## Metadata

## hilda.swift.metadata

Read Swift type metadata out of the debugged process.

Nearly everything here is memory reads. Two things are asked of the runtime instead: the name of a type, and the type of a field, which reflection metadata gives as a mangled name. The layouts are those of 64-bit Apple platforms, described in `docs/swift-abi/metadata.md`.

### MetadataKind

Values of the kind word of type metadata. Anything above `LAST_ENUMERATED` is an isa: a class.

Source code in `hilda/swift/metadata.py`

```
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
```

### Field

A stored property, or an enum case.

Source code in `hilda/swift/metadata.py`

```
@dataclass(frozen=True)
class Field:
    """A stored property, or an enum case."""

    name: str
    #: Address and length of the mangled name of its type, which may hold symbolic references. 0 for none.
    type_name: int
    type_name_length: int
    is_var: bool
    is_indirect_case: bool
```

### Method

An entry of the vtable of a class. The descriptor does not name it; the symbol table may.

Source code in `hilda/swift/metadata.py`

```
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
```

### ContextDescriptor

Bases: `_Reader`

A context descriptor: a module, an extension, or a nominal type.

Source code in `hilda/swift/metadata.py`

```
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
```

#### kind_name

```
kind_name: str
```

class, struct, enum or protocol; actor for a class that is one.

#### name

```
name: str
```

The unqualified name of a module, a protocol or a type.

#### module

```
module: str
```

The name of the module the context is in.

#### qualified_name

```
qualified_name: str
```

`Module.Outer.Name`.

#### access_function

```
access_function: int
```

The address of the function that returns the metadata of a type that is not generic; 0 for none.

#### field_offset_vector_offset

```
field_offset_vector_offset: int
```

Where the field offsets are in the metadata, in words; 0 for none. Structs and classes only.

#### generic_key_arguments

```
generic_key_arguments: int
```

How many words the generic arguments of the type take in its metadata: metadata, then witness tables.

#### fields

```
fields: list[Field]
```

The stored properties of a struct or class in declaration order; the cases of an enum, payload cases first.

#### vtable

```
vtable: Optional[list[Method]]
```

The methods a class adds to its superclass, in vtable order: what it overrides is not here. None if the descriptor has more after its generic signature than this reads.

### Metadata

Bases: `_Reader`

Type metadata.

Source code in `hilda/swift/metadata.py`

```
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
```

#### is_swift_class

```
is_swift_class: bool
```

Whether a class is a Swift one, with a descriptor and Swift fields, and not a plain Objective-C class.

#### kind_name

```
kind_name: str
```

class, actor, struct or enum for a type that has a descriptor; `type` for any other.

#### descriptor

```
descriptor: Optional[ContextDescriptor]
```

The descriptor of a struct, an enum or a Swift class.

#### generic_arguments

```
generic_arguments: int
```

Address of the generic arguments: metadata of each parameter, then witness tables.

#### field_offsets

```
field_offsets: list[int]
```

The offset of each stored property of a struct or of a Swift class, in the order of the descriptor.

#### tuple_elements

```
tuple_elements: list[tuple[Metadata, int]]
```

(metadata, offset) of each element of a tuple.

#### existential_witness_tables

```
existential_witness_tables: int
```

How many witness tables a value of a protocol type carries: one for each protocol that has one.

#### is_error_existential

```
is_error_existential: bool
```

Whether a protocol type is `Error`, whose values are one pointer to a box.

#### is_class_existential

```
is_class_existential: bool
```

Whether the type is a protocol type that only classes conform to, `AnyObject` included.

#### existential_protocols

```
existential_protocols: list[int]
```

Addresses of the protocol descriptors of an existential type; the low bit marks an Objective-C protocol.

#### name

```
name: str
```

The name of the type, as Swift prints it.

#### value_witness

```
value_witness(offset: int) -> int
```

The address of a function of the value witness table, by its offset in the table.

Source code in `hilda/swift/metadata.py`

```
def value_witness(self, offset: int) -> int:
    """The address of a function of the value witness table, by its offset in the table."""
    table = self._pointer(-8)
    return self.swift.strip(struct.unpack("<Q", self.client.peek(table + offset, 8))[0])
```

#### generic_argument

```
generic_argument(index: int) -> Metadata
```

The metadata bound to a generic parameter of the type.

Source code in `hilda/swift/metadata.py`

```
def generic_argument(self, index: int) -> "Metadata":
    """The metadata bound to a generic parameter of the type."""
    return Metadata(
        self.swift, self.swift.strip(self._read(self.generic_arguments - self.address + 8 * index, "Q"))
    )
```

#### field_type

```
field_type(field: Field) -> Optional[Metadata]
```

The metadata of the type of a field, with the generic parameters of this type substituted.

Source code in `hilda/swift/metadata.py`

```
def field_type(self, field: Field) -> Optional["Metadata"]:
    """The metadata of the type of a field, with the generic parameters of this type substituted."""
    if not field.type_name:
        return None

    return self.swift.type_by_mangled_name(
        field.type_name, field.type_name_length, self.descriptor.address, self.generic_arguments
    )
```

### Conformance

Bases: `_Reader`

A record that says a type conforms to a protocol.

Source code in `hilda/swift/metadata.py`

```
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
```

#### type

```
type: Optional[ContextDescriptor]
```

The descriptor of the conforming type, or None for an Objective-C class.

#### protocol

```
protocol: Optional[ContextDescriptor]
```

The descriptor of the protocol.

### records

```
records(swift: SwiftSupport, address: int, size: int) -> list[ContextDescriptor]
```

Read a section of relative pointers to descriptors: `__swift5_types` or `__swift5_protos`.

Returns:

| Type                      | Description                                 |
| ------------------------- | ------------------------------------------- |
| `list[ContextDescriptor]` | the ContextDescriptor each record refers to |

Source code in `hilda/swift/metadata.py`

```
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
```

### conformances

```
conformances(swift: SwiftSupport, address: int, size: int) -> list[Conformance]
```

Read a `__swift5_proto` section.

Returns:

| Type                | Description                           |
| ------------------- | ------------------------------------- |
| `list[Conformance]` | the :class:Conformance of each record |

Source code in `hilda/swift/metadata.py`

```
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
```
