# Memory layout of Swift values

This page describes how Swift values are laid out in memory on 64-bit arm64 Apple platforms: structs and tuples, class instances, enums, `String` and the collections, existential containers, function values and weak references. A word is 8 bytes. Offsets are hexadecimal and sizes are decimal. The layouts are those of the Swift main branch at the commit listed under Sources, and the runtime on a given device can be older.

## Size, stride and alignment

Every type has a size, an alignment and a stride. The size is the number of bytes a value occupies. The alignment is a power of two. The stride is the size rounded up to the alignment, and is at least 1 even for a type of size 0. Array elements are spaced by the stride. Fields inside a struct are packed by size.

At run time the numbers are in the type's value witness table, whose address is in the word before the type metadata. The size is at `+0x40`, the stride at `+0x48` and a 32-bit flags word at `+0x50`. The low byte of the flags is the alignment minus one. [Metadata](https://doronz88.github.io/hilda/latest/swift-abi/metadata/index.md) describes the rest of the table.

## Structs and tuples

A struct stores its properties in declaration order, and a tuple stores its elements in order. Both use the same algorithm.

```
size = 0
align = 1
for field in fields:
    size = roundUp(size, field.align)
    field.offset = size
    size += field.size
    align = max(align, field.align)
stride = max(1, roundUp(size, align))
```

Swift differs from C in one way: the size is not rounded up to the alignment. An enclosing aggregate can therefore place its next field in what C leaves as tail padding of an inner struct.

```
struct S  { var a: Int; var b: UInt8 }               // a at 0, b at 8: size 9, stride 16
struct S2 { var x: UInt8; var s: S; var y: UInt8 }   // x at 0, s at 8, y at 17: size 18
```

## Scalar types

The standard library's scalar types are structs with a single field, so each has the layout of the machine value it wraps. `Int`, `UInt` and `Double` are 8 bytes, aligned to 8. The sized integers and `Float` have their width as size and alignment. `Bool` is one byte that holds 0 or 1. `UnsafePointer<T>` and the other unsafe pointer types are 8 bytes and hold an address that is never null.

## Class instances

A class reference is one word, a pointer to a heap object. The object starts with a 16-byte header.

```
+0x00  metadata pointer (the ObjC isa)
+0x08  reference counts
+0x10  stored properties
```

The stored properties of a root class start at `+0x10`. Each subclass adds its properties after those of its superclass, laid out by the struct algorithm. A class that derives from an ObjC class, such as `class Foo: NSObject`, has no Swift reference count word. Its header is the isa alone, the ObjC runtime counts its references, and its stored properties start at the instance size of the ObjC superclass (8 for `NSObject`).

Read the class as `*(uintptr_t *)object & swift_isaMask`, where `swift_isaMask` is a variable the runtime exports. On arm64e the metadata pointer is signed.

Property offsets come from metadata. A class with a fixed layout has one global variable per property that holds its offset, with a mangled name that ends in `Wvd`. Any other class keeps a field offset vector in its class metadata. In both cases `swift_reflectionMirror_recursiveChildOffset(type, index)` returns it.

The reference count word holds the strong count minus one in bits 33-62 and the unowned count in bits 1-31. When the low 32 bits are all ones the object is immortal, and retain and release do nothing to it. Test only those bits, because the upper bits of the immortal pattern differ between runtime versions. When bit 63 is set on an object that is not immortal, the counts are in a side table, which the runtime creates with the first weak reference to the object. `swift_retainCount(object)` is a C function that returns the strong count in every case.

## Enums

An enum whose cases have no payloads stores a tag, and its cases are numbered from 0 in declaration order. The tag is 1 byte for up to 256 cases, 2 bytes for up to 65536, and 4 bytes beyond that. The raw values of `enum E: Int` are not stored. An enum with a single case has the layout of that case's payload.

A single-payload enum has one case with a payload and any number without. It uses the payload's extra inhabitants, which are bit patterns that are not valid values of the payload type. When the payload type has enough of them, the enum has the size of the payload, and the cases without payloads take the extra inhabitants in ascending order. Otherwise a tag follows the payload: 0 for the payload case and 1 or more for the others, whose index is then in the payload bytes.

| Payload type                              | Extra inhabitants                                                      |
| ----------------------------------------- | ---------------------------------------------------------------------- |
| Class reference, `AnyObject`, `any Error` | Values below `0x1_0000_0000`, from 0 up                                |
| `String`, `Array`, `Dictionary`, `Set`    | The same, in the word that holds the storage object                    |
| `Any`, `any P`, function value            | The same, in the metadata word at `+0x18` or the function pointer word |
| `UnsafePointer` family                    | 0 only                                                                 |
| `Bool`                                    | 2 to 255                                                               |
| Enum without payloads                     | Values from the case count up that fit the tag                         |
| Integer and floating-point types          | None                                                                   |
| Struct, tuple                             | Those of the field that has the most                                   |

`Optional` is a single-payload enum with `some` as the payload case, so a pointer and an integer give the two layouts.

```
let p: UnsafeRawPointer? = nil   // 8 bytes: 0
let n: Int? = nil                // 9 bytes: payload 0, then tag byte 1. The tag is 0 for a value.
```

A multi-payload enum has a payload area the size of its largest payload. The tag goes into the spare bits that all the payloads have in common when there are enough of them. Otherwise tag bytes follow the payload area. A reference to a Swift class has the spare bits `0xF000_0000_0000_0007`. A reference that can be an ObjC object has none, because it can be a tagged pointer. Clear the spare bits of a payload before using it as a pointer. An enum with a generic payload, or with one from another module, never uses spare bits. This page does not say which tag bit goes to which spare bit.

The payload of an `indirect` case is one strong pointer to a box. `swift_projectBox(box)` returns the address of the value inside it.

## Reading an enum's case at run time

Given the address of an enum value and its type metadata, the runtime decodes the case for every layout above. The value witness table of an enum has the entry `getEnumTag(value, metadata)` at `+0x58`. It returns the case index: payload cases first, in declaration order, then the cases without payloads. For `Optional<T>`, call `getEnumTagSinglePayload(value, 1, T)` at `+0x30` in the value witness table of `T`. It returns 0 for `some` and 1 for `none`. On arm64e these function pointers are signed. `swift_EnumCaseName(value, metadata)` returns the name of the case as a C string, or null.

## String

A `String` is two words, and is passed and returned in two consecutive integer registers. Word 0 holds a count and flags. The top four bits of word 1 give the form of the string, and the rest is an address.

| Top four bits of word 1 | Form                            | Where the UTF-8 is                                                          |
| ----------------------- | ------------------------------- | --------------------------------------------------------------------------- |
| `0xE`, `0xA`            | Small, ASCII or not             | In the 16 bytes of the value                                                |
| `0x8`                   | Literal                         | In the constant data of the binary, at address + 32                         |
| `0x0`                   | Native or shared storage object | In the object at address + 32, or at the pointer stored at address + `0x10` |
| `0xC`                   | Constant `CFString`             | At the pointer stored at address + `0x10`                                   |
| `0x4`, `0x5`            | Bridged `NSString`              | Owned by the `NSString`                                                     |

A small string holds up to 15 bytes of UTF-8 in bytes 0 to 14 of the value, in memory order. Byte 15 holds the form and the count. `"abc"` is the words `0x0000_0000_0063_6261` and `0xE300_0000_0000_0000`.

In every other form the low 48 bits of word 0 are the count in UTF-8 code units. Bit 60 of word 0 says the bytes are tail allocated: they start 32 bytes after the address and end with a NUL. That holds for native storage, whose object has a 32-byte header, and for a literal, whose address is biased by 32 to match. In form `0x5` the count is in UTF-16 units. An older runtime may not have the `0xC` form.

```
w0 = u64(addr)
w1 = u64(addr + 8)
if w1 & 0x2000_0000_0000_0000:             # small
    return bytes(addr, (w1 >> 56) & 0xF)
count = w0 & 0x0000_FFFF_FFFF_FFFF
ptr = w1 & 0x0FFF_FFFF_FFFF_FFFF
if w0 & 0x1000_0000_0000_0000:             # tail allocated
    return bytes(ptr + 32, count)
if w1 >> 60 in (0x0, 0xC):
    return bytes(u64(ptr + 0x10), count)
return objc_call(ptr, "UTF8String")
```

To avoid decoding, call the getter of `String.utf8CString`, `$sSS11utf8CStrings15ContiguousArrayVys4Int8VGvg`. It takes the string in `x0` and `x1` and returns an array buffer in `x0`, for every form of string. The bytes are at `+0x20` and end with a NUL. The caller owns the buffer and frees it with `swift_release`.

## Array, Dictionary and Set

Each of the three is one word that points to a heap buffer. The buffer is a Swift object, unless the collection came from ObjC and still wraps an `NSArray`, `NSDictionary` or `NSSet`. That can only happen when the element, key or value type is a class or an `@objc` protocol type. Bit 62 of the word is then set, and clearing the bits `0x7000_0000_0000_0007` gives the object. Otherwise the buffer is at `word & 0x0FFF_FFFF_FFFF_FFF8`.

```
+0x00  object header
+0x10  count
+0x18  capacity and flags (capacity = value >> 1)
+0x20  elements
```

This is the buffer of an array. Element `i` is at `buffer + 0x20 + i * stride`. An empty array usually points to the shared object `_swiftEmptyArrayStorage`, whose count is 0.

The buffer of a dictionary or a set is a hash table with its count at `+0x10`. Finding the entries means reading an occupancy bitmap and the key and value arrays, with the strides of both types. Bridge the collection to ObjC instead: `_bridgeAnythingToObjectiveC`, `$ss27_bridgeAnythingToObjectiveCyyXlxlF`, takes the address of a value in `x0` and its type metadata in `x1`. It borrows the value and returns an owned `NSDictionary`, `NSSet` or `NSArray`.

## Optional

`nil` is the first extra inhabitant of the wrapped type, or a tag byte when the type has none.

| Type                                                    | Size   | `nil` is                          |
| ------------------------------------------------------- | ------ | --------------------------------- |
| `C?` for a class `C`, `AnyObject?`, `UnsafeRawPointer?` | 8      | 0                                 |
| `Int?`, `Double?`                                       | 9      | Tag byte 1 at `+0x08`             |
| `Bool?`                                                 | 1      | 2                                 |
| `String?`                                               | 16     | Word 1 is 0                       |
| `[T]?`, `[K: V]?`, `Set<E>?`                            | 8      | 0                                 |
| `Any?`, `(any P)?`                                      | 32, 40 | The metadata word at `+0x18` is 0 |

## Existential containers

A value of type `Any` or of a protocol type is a container that holds the value and its type. `Any` is 32 bytes, `any P` is 40 and `any P & Q` is 48. `Sendable`, `AnyObject` and ObjC protocols add no witness table.

```
+0x00  value buffer, three words
+0x18  type metadata of the stored value
+0x20  witness tables, one per protocol
```

The value is stored in the buffer when its size is at most 24, its alignment is at most 8 and its type is bitwise takable. A class reference qualifies, so the first word is then the reference. Otherwise the first word is a strong reference to a heap box, and the value is in the box at `(16 + mask) & ~mask`, where `mask` is the alignment mask. Bit `0x0002_0000` of the flags in the value witness table is set when the value is boxed. Copies of the container share the box.

A class-constrained existential, such as `any P & AnyObject`, is the reference followed by the witness tables, so 16 bytes for one protocol. It has no metadata word. `swift_getObjectType(object)` returns the type. `AnyObject` and an `@objc` protocol type have no witness table and are one word.

`any Error` is one word, a strong pointer to an error box. The box is an `NSError` object of the class `__SwiftNativeNSError`, and the ObjC runtime counts its references. The type metadata of the value is at `+0x28`, the witness table for its conformance to `Error` at `+0x30`, and the value at `+0x48` rounded up to its alignment. The pointer can also be an ordinary `NSError` of another class. Such an object has none of these fields, and the object itself is the value. `swift_getErrorValue` handles both. Its `scratch` argument is one word of storage that the function can use to hold the value.

```
struct ErrorValueResult { const void *value; const void *type; const void *errorConformance; };
void swift_getErrorValue(const void *error, void *scratch[1], struct ErrorValueResult *out);
```

## Function values

| Swift type                     | Stored as                                                             | Size |
| ------------------------------ | --------------------------------------------------------------------- | ---- |
| `(A) -> B`                     | Function pointer, then a strong reference to a context object or null | 16   |
| Non-escaping closure parameter | Function pointer, then a context pointer that is not owned            | 16   |
| `@convention(c)`               | C function pointer                                                    | 8    |
| `@convention(block)`           | Pointer to an ObjC block                                              | 8    |

Call the function pointer with the Swift calling convention and the context in `x20` (see [Calling convention](https://doronz88.github.io/hilda/latest/swift-abi/calling-convention/index.md)). A null context means the function needs none. On arm64e the function pointer is signed. A context is a heap object: the 16-byte header, then the captured values laid out as a struct. A captured `var` is a pointer to a box. The context of a non-escaping closure can be on the caller's stack, so never retain it or keep it.

## Weak and unowned references

Every kind of reference is one word. The load functions below take the address of the variable and return an owned reference or null.

| Declaration                       | Stored word                                                             | Read with                               |
| --------------------------------- | ----------------------------------------------------------------------- | --------------------------------------- |
| `var x: C`                        | The object                                                              | Read the word                           |
| `weak var x: C?`                  | 0 for `nil`, otherwise the address of a side table entry with bit 0 set | `swift_weakLoadStrong(&x)`              |
| `weak var x: AnyObject?`          | The same, or a weak reference of the ObjC runtime                       | `swift_unknownObjectWeakLoadStrong(&x)` |
| `unowned let x: C`                | The object, which can already be deinitialized                          | Read the word                           |
| `unowned(unsafe)`, `Unmanaged<C>` | The object, not counted                                                 | Read the word                           |

## Copying and destroying a value

A type is plain data when its values hold no references: integers, floats, `Bool`, unsafe pointers, and the structs, tuples and enums built from them. Copy such a value with `memcpy`. Destroying it does nothing.

Any other value owns the references inside it. A copy retains each of them and a destroy releases each of them. The value witness table does both for any type through its `initializeWithCopy` and `destroy` entries. For a single word, the C function to call depends on what the word is. The bridge object functions accept every form of the word, including a small string and a tagged pointer.

| Word                                                   | Retain and release with                                   |
| ------------------------------------------------------ | --------------------------------------------------------- |
| Reference to a Swift class                             | `swift_retain`, `swift_release`                           |
| Reference that can be an ObjC object                   | `swift_unknownObjectRetain`, `swift_unknownObjectRelease` |
| Storage word of `String`, `Array`, `Dictionary`, `Set` | `swift_bridgeObjectRetain`, `swift_bridgeObjectRelease`   |

A type is bitwise takable when a value can move to a new address with `memcpy`, after which the old bytes are dead. Almost every type is, including those that hold strong references. A weak reference is not, because the runtime functions work on the address of the variable. Copy one with `swift_weakCopyInit` and move one with `swift_weakTakeInit`. A struct that holds a weak reference is not bitwise takable either, so an existential always boxes it.

## Sources

Files of [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce):

- [`docs/ABI/TypeLayout.rst`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/ABI/TypeLayout.rst)
- [`include/swift/ABI/ValueWitness.def`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/ValueWitness.def)
- [`include/swift/Runtime/HeapObject.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Runtime/HeapObject.h)
- [`include/swift/Runtime/ExistentialContainer.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Runtime/ExistentialContainer.h)
- [`stdlib/public/SwiftShims/swift/shims/RefCount.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/SwiftShims/swift/shims/RefCount.h)
- [`stdlib/public/core/StringObject.swift`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/core/StringObject.swift)
- [`stdlib/public/core/ContiguousArrayBuffer.swift`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/core/ContiguousArrayBuffer.swift)
- [`stdlib/public/runtime/ErrorObject.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/runtime/ErrorObject.h)
