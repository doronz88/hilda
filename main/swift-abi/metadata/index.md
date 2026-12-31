# Swift type metadata

The Swift runtime describes every type with a type metadata record. A debugger reads it to learn the size of a value, the names, types and offsets of stored properties, the cases of an enum and the vtable of a class. This page covers how to get the metadata of a type, the layout of each kind of metadata, and the records that metadata leads to. Offsets are in bytes, for 64-bit Apple platforms.

## Getting metadata

A metadata pointer points into the middle of the record. The word at offset 0 is the kind, and the word at `-0x08` points to the value witness table. On arm64e, strip these pointers before use: the value witness table pointer and its functions, `Description` and `Superclass`, vtable entries and witness table functions.

Every struct, enum and class has a metadata accessor function. Its symbol ends in `Ma`, and the type context descriptor points to it. It takes a request, then the generic arguments of the type: up to three as separate arguments, more than three as one pointer to an array. A request of 0 waits until the metadata is complete. The accessor returns the metadata in `x0`. It uses the Swift calling convention, but it takes only integers and pointers and no context, so a C call works. It may run initialization code, such as realizing a class, so call it only when the process can safely run code.

`swift_getTypeByMangledNameInContext` returns the metadata of any type from its mangled name, or null. The name is a type mangling without the `$s` prefix, such as `Si`, `SaySSG` or `4main5KlassC`, passed with its length. The context is a type context descriptor, and `genericArgs` points to the generic arguments of that type. Pass null for both when the name mentions no generic parameter. `swift_getTypeByMangledNameInEnvironment` takes a generic environment in place of the context.

The first word of an object is its isa pointer. Masked with the exported variable `swift_isaMask`, it is the class metadata. The mask is `0x007ffffffffffff8` on arm64e, `0x0000000ffffffff8` on arm64 iOS and `0x00007ffffffffff8` on arm64 macOS. A tagged pointer has its top bit set and no isa word. `swift_getObjectType(object)` returns the type of an object. It accepts a tagged pointer but not null.

## Metadata kinds

A kind above `0x7FF` is an isa pointer, which makes the record class metadata. Otherwise it is one of these.

| Kind             | Value                      | After the kind word                                        |
| ---------------- | -------------------------- | ---------------------------------------------------------- |
| Class            | `0x000`, or an isa pointer | See [Class metadata](#class-metadata)                      |
| Struct           | `0x200`                    | Descriptor, generic arguments, field offsets               |
| Enum             | `0x201`                    | Descriptor, generic arguments                              |
| Optional         | `0x202`                    | The same as an enum                                        |
| Tuple            | `0x301`                    | Elements                                                   |
| Function         | `0x302`                    | Flags, result type, parameter types                        |
| Existential      | `0x303`                    | Flags, protocols                                           |
| Metatype         | `0x304`                    | Metadata of the instance type at `0x08`                    |
| ObjCClassWrapper | `0x305`                    | At `0x08`, an Objective-C class that is not Swift metadata |

The rarer kinds are `0x203` foreign class, `0x300` builtin type, `0x306` existential metatype and `0x307` constrained existential. Kinds from `0x400` up describe heap objects such as boxes, and are not types. Only the kinds below `0x300` have a type context descriptor.

## Struct, enum and optional metadata

All three have `Description`, a pointer to the type context descriptor, at `0x08`, and the generic arguments from `0x10` when the type is generic. A struct also has a field offset vector. It starts at word `FieldOffsetVectorOffset`, a field of the descriptor, and holds one `uint32_t` per stored property in declaration order. An offset of 0 in the descriptor means the struct has no vector.

## Class metadata

Class metadata is also an Objective-C class: five words of Objective-C, then the Swift part from `0x28`.

| Offset | Field                                                                                            |
| ------ | ------------------------------------------------------------------------------------------------ |
| `0x00` | isa, the Objective-C metaclass                                                                   |
| `0x08` | `Superclass`, null for a root class                                                              |
| `0x10` | Cache of the Objective-C runtime, two words                                                      |
| `0x20` | `Data`, the Objective-C class data with flags in the low bits                                    |
| `0x28` | `Flags`, a `uint32_t`                                                                            |
| `0x2C` | `InstanceAddressPoint` and `InstanceSize`, `uint32_t` each, then `InstanceAlignMask`, `uint16_t` |
| `0x38` | `ClassSize` and `ClassAddressPoint`, `uint32_t` each                                             |
| `0x40` | `Description`, the type context descriptor, then `IVarDestroyer` at `0x48`                       |
| `0x50` | Members of each class in the hierarchy                                                           |

`Data & 2` is not zero for a Swift class, and only then are the fields from `0x28` valid. A Swift class with a null `Description` is an artificial subclass, as key-value observing makes. Follow `Superclass` until `Description` is not null. Bit `0x2` of `Flags` means the class uses Swift reference counting: its instances start with a metadata pointer and a word of reference counts. A subclass of `NSObject` does not set it.

The members at `0x50` are in hierarchy order, root class first. An Objective-C ancestor adds nothing. Each Swift class adds its generic arguments, then its field offset vector, then its vtable entries. The vector holds one `size_t` per stored property, the offset from the instance pointer. The descriptor gives the position of the vector (`FieldOffsetVectorOffset`) and of the vtable (`VTableOffset`), in words from the metadata address. When the superclass is resilient, descriptor flag `0x20000000` is set and both positions count from `ImmediateMembersOffset` instead. That offset, in bytes, is the first word of a bounds record that the descriptor points to with a relative pointer at `0x18`. It is 0 until the runtime computes it.

## Tuple, function and existential metadata

A tuple has `NumElements` at `0x08` and `Labels` at `0x10`, a C string with a space after each label, or null. Element `i` has the metadata of its type at `0x18 + 16 * i` and its offset, a `size_t`, at `0x20 + 16 * i`.

A function type has `Flags` at `0x08`, the metadata of the result type at `0x10` and one metadata pointer per parameter from `0x18`. The low 16 bits of `Flags` are the number of parameters. Bits `0x00FF0000` are the convention: 0 Swift, 1 block, 2 thin, 3 C function pointer. `0x01000000` is set for `throws`, `0x04000000` for `@escaping` and `0x20000000` for `async`.

An existential type, such as `any P & Q`, `Any` or `AnyObject`, has a `uint32_t` of flags at `0x08` and `NumProtocols`, also a `uint32_t`, at `0x0C`. The low 24 bits of the flags are the number of witness tables. Bits `0x3F000000` are 1 for `Error`. `0x40000000` is set when there is a superclass constraint, which is then at `0x10`. `0x80000000` is set when the type is not class-constrained. One pointer per protocol follows. It points to a Swift protocol descriptor, or with its low bit set to an Objective-C `Protocol`.

## The value witness table

| Offset | Entry                                          | Type                                                                |
| ------ | ---------------------------------------------- | ------------------------------------------------------------------- |
| `0x00` | `initializeBufferWithCopyOfBuffer`             | `T *(B *dest, B *src, M *self)`                                     |
| `0x08` | `destroy`                                      | `void (T *value, M *self)`                                          |
| `0x10` | `initializeWithCopy`                           | `T *(T *dest, T *src, M *self)`                                     |
| `0x18` | `assignWithCopy`                               | `T *(T *dest, T *src, M *self)`                                     |
| `0x20` | `initializeWithTake`                           | `T *(T *dest, T *src, M *self)`                                     |
| `0x28` | `assignWithTake`                               | `T *(T *dest, T *src, M *self)`                                     |
| `0x30` | `getEnumTagSinglePayload`                      | `unsigned (const T *value, unsigned emptyCases, M *self)`           |
| `0x38` | `storeEnumTagSinglePayload`                    | `void (T *value, unsigned whichCase, unsigned emptyCases, M *self)` |
| `0x40` | `size`                                         | `size_t`, without padding at the end                                |
| `0x48` | `stride`                                       | `size_t`, at least 1                                                |
| `0x50` | `flags`, then `extraInhabitantCount` at `0x54` | `uint32_t` each                                                     |
| `0x58` | `getEnumTag`                                   | `unsigned (const T *value, M *self)`                                |
| `0x60` | `destructiveProjectEnumData`                   | `void (T *value, M *self)`                                          |
| `0x68` | `destructiveInjectEnumTag`                     | `void (T *value, unsigned tag, M *self)`                            |

`T *` is the address of a value, `B *` the address of a three-word buffer and `M *` the metadata of the type. The functions use the C calling convention and take the metadata as their last argument. The low byte of `flags` is the alignment minus 1. `0x00010000` (IsNonPOD) means that copying and destroying need the witnesses. `0x00100000` (IsNonBitwiseTakable) means that moving the value needs `initializeWithTake`. `0x00200000` (HasEnumWitnesses) means that the type is an enum and the entries from `0x58` are present.

To copy a value, allocate `size` aligned bytes and call `initializeWithCopy(dest, src, metadata)`. Destroy it with `destroy(value, metadata)`. When IsNonPOD is clear, `memcpy` does the same and nothing needs destroying. `getEnumTag` returns the index of the current case, in field record order. For `Optional<T>`, `getEnumTagSinglePayload(value, 1, T)` from the witness table of `T` returns 0 for a payload and 1 for `nil`.

## Relative pointers

Descriptors and reflection records hold no absolute addresses. A reference is a signed 32-bit offset `off`, relative to the address `A` of the offset itself. One that may be null is null when `off` is 0. A pointer that an indirectable reference finds in memory is signed on arm64e when it leads to a context descriptor.

- A direct pointer leads to `A + off`.
- An indirectable pointer leads to `A + off`, or with bit 0 set to the pointer stored at `A + (off & ~1)`.
- A direct pointer with an integer leads to `A + (off & ~3)` and carries `off & 3`.

## The type context descriptor

Every context descriptor starts with `Flags` and `Parent`. The descriptors of a class, a struct and an enum, whose symbols end in `Mn`, share the fields up to `0x14`. A module descriptor has only `Name`, so walking `Parent` up to the module gives the qualified name of a type.

| Offset | Field                                                                           |
| ------ | ------------------------------------------------------------------------------- |
| `0x00` | `Flags`, a `uint32_t`                                                           |
| `0x04` | `Parent`, an indirectable relative pointer to the enclosing context             |
| `0x08` | `Name`, a relative pointer to a C string, without the module or enclosing types |
| `0x0C` | `AccessFunctionPtr`, a relative pointer to the metadata accessor, may be null   |
| `0x10` | `Fields`, a relative pointer to the field descriptor, may be null               |

| Offset | Class                                                | Struct                    | Enum                       |
| ------ | ---------------------------------------------------- | ------------------------- | -------------------------- |
| `0x14` | `SuperclassType`, relative pointer to a mangled name | `NumFields`               | Payload cases, low 24 bits |
| `0x18` | `MetadataNegativeSizeInWords`                        | `FieldOffsetVectorOffset` | `NumEmptyCases`            |
| `0x1C` | `MetadataPositiveSizeInWords`                        |                           |                            |
| `0x20` | `NumImmediateMembers`                                |                           |                            |
| `0x24` | `NumFields`                                          |                           |                            |
| `0x28` | `FieldOffsetVectorOffset`                            |                           |                            |

The low five bits of `Flags` are the kind: 0 module, 1 extension, 2 anonymous, 3 protocol, 4 opaque type, 16 class, 17 struct, 18 enum. Bit `0x80` is set for a generic declaration. Bits `0x00030000` say how the metadata is initialized: 0 no initialization, 1 singleton, 2 foreign. The top bits describe a class: `0x20000000` a resilient superclass, `0x40000000` an override table, `0x80000000` a vtable.

## The vtable of a class

Records follow the class descriptor at `0x2C`, each present only under the condition shown.

```
generic context                    when Flags & 0x80
    +0   InstantiationCache, DefaultInstantiationPattern      two relative pointers
    +8   NumParams, NumRequirements, NumKeyArguments, Flags   four uint16_t
    +16  NumParams parameter descriptors of 1 byte, padded to a multiple of 4 bytes
         NumRequirements requirement descriptors of 12 bytes
         more records when the Flags above are not 0, which this page does not describe
resilient superclass               when Flags & 0x20000000, 4 bytes
metadata initialization            4 bytes when it is foreign, 12 bytes when it is singleton
vtable header                      when Flags & 0x80000000: VTableOffset and VTableSize, two uint32_t
method descriptors                 VTableSize of them: Flags, a uint32_t, then Impl, a relative pointer
```

| Bits of the method `Flags` | Meaning                                                                                           |
| -------------------------- | ------------------------------------------------------------------------------------------------- |
| `0x0F`                     | Kind: 0 method, 1 `init`, 2 getter, 3 setter, 4 modify coroutine, 5 read coroutine                |
| `0x10`                     | Instance member. An `init` does not set it                                                        |
| `0x40`                     | Async, or a coroutine that the callee allocates. `Impl` then points to a data record, not to code |
| `0xFFFF0000`               | Discriminator that signs the vtable slot on arm64e                                                |

Class metadata `K` holds the implementation of method `i` at `K + 8 * (VTableOffset + i)`, and `swift_lookUpClassMethod(K, methodDescriptor, classDescriptor)` returns that entry. A subclass lists its overrides in an override table after its method descriptors. A method descriptor has no name, so names come from the symbol of `Impl`. A `final` method may have no entry, and `@objc dynamic` members use Objective-C.

## Field descriptors

`Fields` of a type context descriptor points to a field descriptor. It names stored properties or enum cases.

| Offset | Field                                                                        |
| ------ | ---------------------------------------------------------------------------- |
| `0x00` | `MangledTypeName`, a relative pointer to the mangled name of the type        |
| `0x04` | `Superclass`, a relative pointer to the mangled name of the superclass, or 0 |
| `0x08` | `Kind`, a `uint16_t`: 0 struct, 1 class, 2 enum, 3 multi-payload enum        |
| `0x0A` | `FieldRecordSize`, a `uint16_t`, always 12                                   |
| `0x0C` | `NumFields`, a `uint32_t`, then the field records from `0x10`                |

A field record is three 4-byte fields: `Flags`, then the relative pointers `MangledTypeName` and `FieldName`. In `Flags`, `0x1` marks an `indirect` case and `0x2` a `var`. A case without a payload has no type. The records of a struct or a class are in declaration order, as in the field offset vector. A class lists only its own properties. An enum lists its payload cases, then the cases without a payload, in `getEnumTag` order.

A type name here is a mangling without the `$s` prefix, and it may contain symbolic references. A byte from `0x01` to `0x17` is followed by a 4-byte relative pointer, and a byte from `0x18` to `0x1F` by an 8-byte absolute pointer. A zero inside those bytes does not end the name. `swift_getTypeByMangledNameInContext` resolves the name, given the descriptor of the type and the address of its generic arguments.

For `struct Point { var x: Int; let y: Int }`, the field descriptor has two records: `x` with flags 2 and type `Si`, and `y` with flags 0 and type `Si`. The metadata has kind `0x200` and the field offsets 0 and 8.

## Generic arguments

Metadata of a generic type holds its generic arguments as an array of `NumKeyArguments` words. The array is at `0x10` in a struct or an enum. In a class it is the first of the members that the class adds, at word `MetadataPositiveSizeInWords - NumImmediateMembers`, or at the byte offset `ImmediateMembersOffset` when the superclass is resilient. The array holds one metadata pointer per generic parameter, then one witness table pointer per protocol requirement, in the order of the declaration. Parameters of enclosing types come first. For `Dictionary<String, Int>` the array is the metadata of `String`, the metadata of `Int` and the witness table of `String: Hashable`. A metadata accessor takes its arguments in the same order.

## Protocols and conformances

A protocol descriptor is a context descriptor of kind 3, and its symbol ends in `Mp`. Bit `0x10000` of its `Flags` is clear when only classes may conform. After `Parent` it has `Name` at `0x08`, `NumRequirementsInSignature` at `0x0C`, `NumRequirements` at `0x10` and `AssociatedTypeNames` at `0x14`, a relative pointer to the names separated by spaces. From `0x18` come the generic requirements of the signature, 12 bytes each, then the requirements. An `@objc` protocol has no descriptor.

A requirement is 8 bytes: a `uint32_t` of flags, then a relative pointer to the default implementation or 0. The low four bits of the flags are the kind: 0 base protocol, 1 method, 2 `init`, 3 getter, 4 setter, 5 read coroutine, 6 modify coroutine, 7 associated type, 8 associated conformance. A witness table is an array of words. Word 0 points to the conformance descriptor, and word `1 + i` is the witness of requirement `i`.

A conformance descriptor is four 4-byte fields: `Protocol`, `TypeRef`, `WitnessTablePattern` and `Flags`. `Protocol` is an indirectable pointer to the protocol descriptor. `WitnessTablePattern` leads to the witness table or a pattern for it. Bits 3 to 5 of `Flags` say what `TypeRef` leads to: 0 a type context descriptor, 1 a slot that holds the address of one, 2 an Objective-C class name, 3 a slot that holds an Objective-C class.

## Image sections

| Section of `__TEXT`                                        | Content                                                                            |
| ---------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `__swift5_types`                                           | 4-byte relative pointers to type context descriptors, indirect when `off & 3` is 1 |
| `__swift5_types2`                                          | The same, for noncopyable types                                                    |
| `__swift5_protos`                                          | 4-byte indirectable relative pointers to protocol descriptors                      |
| `__swift5_proto`                                           | 4-byte relative pointers to conformance descriptors                                |
| `__swift5_fieldmd`                                         | Field descriptors, one after another, each `16 + 12 * NumFields` bytes             |
| `__swift5_assocty`, `__swift5_builtin`, `__swift5_capture` | Associated types, builtin types, captures                                          |
| `__swift5_typeref`, `__swift5_reflstr`                     | The mangled type names and the field names that records point to                   |

Symbols end in `N` for metadata, `Mc` for a conformance, `WP` for a witness table, `WV` for value witnesses.

## Runtime functions

```
const Metadata *swift_getTypeByMangledNameInContext(const char *name, size_t length,
                                                    const void *context, const void *const *genericArgs);
const WitnessTable *swift_conformsToProtocol(const Metadata *type, const void *protocol);
TypeNamePair swift_getTypeName(const Metadata *type, bool qualified);  // x0: pointer, x1: length. Do not free
bool swift_dynamicCast(OpaqueValue *dest, OpaqueValue *src,
                       const Metadata *srcType, const Metadata *targetType, size_t flags);
```

All take integers and pointers only, so a C call works for each. `swift_conformsToProtocol` takes the unsigned address of a protocol descriptor and returns the witness table, or null when the type does not conform. `swift_dynamicCast` casts the value at `src` to `targetType` and returns whether it succeeded. `dest` is uninitialized storage for a value of the target type. With `flags` of 0 the cast copies the source.

`swift_retain(object)` and `swift_release(object)` work on objects with Swift reference counting only. `swift_retain` returns its argument, and `swift_release` may run `deinit` and free the object. For an object whose class may derive from `NSObject`, call `swift_unknownObjectRetain` and `swift_unknownObjectRelease`.

## Sources

Files of [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce):

- [`include/swift/ABI/Metadata.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/Metadata.h)
- [`include/swift/ABI/MetadataValues.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/MetadataValues.h)
- [`include/swift/ABI/ValueWitness.def`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/ValueWitness.def)
- [`include/swift/Basic/RelativePointer.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Basic/RelativePointer.h)
- [`include/swift/RemoteInspection/Records.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/RemoteInspection/Records.h)
- [`include/swift/Runtime/Casting.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Runtime/Casting.h)
- [`stdlib/public/runtime/MetadataLookup.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/runtime/MetadataLookup.cpp)
