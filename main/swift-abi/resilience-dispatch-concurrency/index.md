# Resilience, dispatch and concurrency

This page covers three things that decide which symbol a debugger calls and how it calls it. Library evolution changes how the values of a library's types are passed and where their layout is found. Method dispatch decides which symbol reaches the implementation that the program itself would run. An `async` function has a calling convention of its own, which an ordinary injected call cannot satisfy.

## Library evolution

A module built with `-enable-library-evolution` can ship a new version without its clients being recompiled. The system frameworks are built this way. The modules of an application normally are not.

In exchange, the next version of the library may change its public types. It may add and reorder the stored properties of a struct, remove those that are not public, turn a stored property into a computed one, and add and reorder the cases of an enum. A type that may change like this is **resilient**. A struct, enum or class is resilient when all of these hold:

- its module is built with library evolution
- it is `public` or `@usableFromInline`
- it is not declared `@frozen`
- it is not imported from C and is not an `@objc` enum

## Resilient structs and enums

A resilient struct or enum is handled by address wherever it appears in a signature. The rule does not depend on the caller: the library's own functions follow it too, so an exported function can be called without knowing the layout of the type.

| Position           | How it travels                                                  |
| ------------------ | --------------------------------------------------------------- |
| Argument           | The address of the value, in the next integer argument register |
| Result             | The caller passes the address of a buffer in `x8`               |
| `self` of a method | The address of the value, in `x20`                              |

The size, alignment and stride of the type are known only at run time, from its value witness table. The symbol of that table (`WV`) is not exported. Call the metadata accessor (`Ma`) with request 0 and read the word before the address it returns: that word points to the table. A caller sizes the result buffer from it, and copies and destroys values with its `initializeWithCopy` and `destroy` functions. [Metadata](https://doronz88.github.io/hilda/latest/swift-abi/metadata/index.md) gives the layout of the table.

Stored properties are reached through the exported accessors: the getter (`vg`) and the setter (`vs`). A property that is stored today may be computed in the next release, and the accessors hide the difference. A debugger can still read the fields in place. The offsets that hold for the running process are in the field offset vector of the metadata, an array of `uint32_t` at the word the type descriptor names.

The tag numbers of a resilient enum are not fixed either. The library exports one 32-bit global per case (`WC`) that holds the tag of that case. The value witness `getEnumTag` returns the tag of a value, to compare with those globals. `destructiveProjectEnumData` turns the value into its payload in place, so apply it to a copy. To build a value, write the payload at the start of the buffer and call `destructiveInjectEnumTag` with the tag read from `WC`. The library exports no function that constructs a case.

## Frozen types

`@frozen` on a struct or an enum promises that its stored properties or cases never change. Its layout is then part of the ABI, and the type follows the ordinary rules of the [calling convention](https://doronz88.github.io/hilda/latest/swift-abi/calling-convention/index.md): it travels in registers when it fits, and its field offsets and tag numbers are constants. Nearly every public type of the standard library is `@frozen`. The compiled library does not record the attribute. It is written in the `.swiftinterface` file of the module in the SDK.

## Resilient classes

A class instance is always a reference, so resilience does not change how it is passed. What is not fixed is the layout of the stored properties, the set of vtable entries, and the size of the class metadata.

Each stored property has a global that holds its byte offset (`Wvd`). When the class has resilient storage the global is a local symbol, visible only if the local symbols of the image are available. The class metadata also has a field offset vector, one word per stored property, at the word the descriptor names. The property accessors work without any of this.

A class may inherit from a resilient class of another module. The part of its metadata that belongs to the superclass then has a size known only at run time, and bit 13 of the upper half of the descriptor flags is set (`Class_HasResilientSuperclass`). The members of the class itself are found through an exported global (`Mo`). Its first word, `ImmediateMembersOffset`, is their offset in bytes from the address point of the metadata. The runtime fills it when it initializes the metadata.

## Telling whether a type is resilient

The interface file of the module is the only complete answer: the type is resilient when the module is built with library evolution and the declaration is not `@frozen`. A type imported from C always has a fixed layout. Without an interface file, the symbols of the image give a partial answer. Only a library built with library evolution exports enum case globals (`WC`) and dispatch thunks (`Tj`). No symbol separates a `@frozen` struct from a resilient one in such a library.

## Direct calls

Some members have a single implementation, and their own symbol is that implementation. These are global functions, methods of structs and enums, methods declared in an extension, `final` methods, every member of a `final class`, initializers and deinitializers. A debugger calls the symbol.

## The class vtable

A non-final method of a class is called through the vtable, which is part of the class metadata. From word 10 after the address point, the metadata holds the members of each class in the hierarchy, root class first. Each class adds its generic arguments, then its field offset vector, then its vtable entries.

A method gets an entry unless it is `final`, `@objc dynamic` or imported. An initializer enters as its allocating entry point, and a stored property as its accessors. Destructors have no entry. An override reuses the slot of the method it overrides.

When bit 15 of the upper half of its flags is set (`Class_HasVTable`), the class descriptor ends with a description of the entries the class introduces:

```
struct VTableDescriptorHeader { uint32_t VTableOffset; uint32_t VTableSize; };
struct MethodDescriptor       { uint32_t Flags; int32_t Impl; };   // VTableSize of them, Impl is relative
```

The first entry is at word `VTableOffset` from the address point. For a class with a resilient superclass it is at word `ImmediateMembersOffset / 8 + VTableOffset`. The slot of a method is the first entry plus the index of its method descriptor in the array. The symbol with the suffix `Tq` is the address of that descriptor, so it identifies a slot without a count. In `Flags`, the low four bits are the kind of member, `0x10` marks an instance member and `0x40` an `async` one. The slot of an `async` method points to an async function pointer record, not to code.

When the runtime initializes the metadata of a class, it copies the slots of the superclass, fills the slots the class introduces, and then replaces the ones the class overrides. The metadata of the dynamic class of an object therefore holds the overrides. On arm64e each slot is signed with the IA key, or the DA key for an `async` method, and the discriminator blends the address of the slot with the upper 16 bits of `Flags`.

## Dispatch thunks and method lookup functions

The vtable of a resilient class may gain entries in the next release, so code outside its module cannot hold a slot number. The library exports symbols that do the lookup instead: a method descriptor (`Tq`) and a dispatch thunk (`Tj`) for each vtable entry, and a method lookup function (`Mu`) for each class.

A dispatch thunk has exactly the signature of its method. It takes `self` from `x20`, reads the class from the object, loads the slot and jumps to it with every argument untouched. When `self` is a metatype, as for a class method or an allocating initializer, the thunk uses it as the metadata. A debugger calls the thunk with the registers it would set for the method.

The implementation of a non-final method of a resilient class is not exported, because it is meant to be reached only through the vtable. Overrides in subclasses are not exported either and have no thunk of their own. The thunk of the method in the class that introduced it reaches them. An `async` method has an `async` thunk with its own async function pointer record (`TjTu`).

```
open class Shape { open func area(scale: Double) -> Double }   // in Shapes, built with library evolution
```

```
$s6Shapes5ShapeC4area5scaleS2d_tF      the implementation, a local symbol
$s6Shapes5ShapeC4area5scaleS2d_tFTq    method descriptor
$s6Shapes5ShapeC4area5scaleS2d_tFTj    dispatch thunk
$s6Shapes5ShapeCMu                     method lookup function

d0  = scale
x20 = the object, a Shape or an instance of any subclass
call $s6Shapes5ShapeC4area5scaleS2d_tFTj      // the result is in d0
```

The method lookup function uses the Swift convention. It takes the class metadata in `x0` and a method descriptor in `x1`, and returns the address of the implementation that class uses. Compiled code calls it for `super` calls across modules.

## Protocol witness tables

A witness table describes how one type conforms to one protocol. It is an array of words.

| Slots | Content                                                                                               |
| ----- | ----------------------------------------------------------------------------------------------------- |
| 0     | Protocol conformance descriptor                                                                       |
| Next  | Witness tables of the inherited protocols, then of the associated conformances (`Self.A: P`)          |
| Next  | Associated types                                                                                      |
| Last  | The members in declaration order: methods, initializers, and each accessor of a property or subscript |

`@objc` and marker protocols take no slot. An associated type slot holds a metadata pointer, or, until its first use, a pointer to a mangled name with the low bit set. Read it with `swift_getAssociatedTypeWitness`.

The protocol descriptor ends with one 8-byte requirement record per slot after slot 0, in the same order. The slot of a requirement is therefore 1 plus the index of its record. A resilient protocol exports the address of each method's record (`Tq`) and the address one record before the first (`TL`), so the slot is `(Tq - TL) / 8`.

`swift_conformsToProtocol(metadata, protocolDescriptor)` returns the witness table of a type for a protocol, or null when the type does not conform. It uses the C convention. The descriptor is the address of the protocol descriptor symbol (`Mp`), unsigned on arm64e too.

## Calling a witness method

A witness method takes two arguments more than the requirement declares: the metadata of the conforming type and the witness table. They follow the declared arguments and the generic arguments of the method itself, in the next integer argument registers. `self` is in `x20`. For an instance requirement it is the address of the value. For a static requirement or an initializer it is the metatype. A result of type `Self` or of an associated type is returned through `x8`.

A resilient protocol exports a dispatch thunk (`Tj`) for each requirement. The thunk has this convention, loads the witness from the table it is given and jumps to it. A protocol that is not resilient has no thunk: load the slot from the witness table and call it the same way. On arm64e the slot is signed with the IA key and a discriminator taken from the requirement.

```
public protocol Drawable { func draw(width: Int) -> Bool }     // in Shapes, built with library evolution
```

```
x0  = width
x1  = metadata of the conforming type
x2  = witness table of its conformance to Drawable
x20 = address of the value
call $s6Shapes8DrawableP4draw5widthSbSi_tFTj      // the result is in x0
```

## Objective-C dispatch

An `@objc` member has an entry in the Objective-C method list of its class. The entry points to a thunk with the C convention, `(id self, SEL _cmd, arguments...)`, so `objc_msgSend` reaches it and `x20` plays no part. The thunk converts between `String` and `NSString`, `Array` and `NSArray`, `Bool` and `BOOL` and the other bridged types. It turns `throws` into a trailing `NSError` out-parameter and `async` into a completion handler block. Its symbol (`To`) is never exported. Members that are not `@objc` are absent from the list.

An `@objc dynamic` member has no vtable entry, and Swift code calls it with `objc_msgSend` as well. A member that is `@objc` without `dynamic` has both: the vtable entry for Swift callers and the thunk for Objective-C callers. A `dynamic` member that is not `@objc` keeps its ordinary symbol, which jumps through a variable.

## Which symbol to call

| Member                                                                | What reaches the implementation the program would run                                    |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| Global function, struct or enum method, extension method, initializer | Its own symbol                                                                           |
| `final` method, member of a `final class`                             | Its own symbol                                                                           |
| Non-final method or accessor of a resilient class                     | The dispatch thunk (`Tj`) of the method in the class that introduced it                  |
| Non-final method of a class that is not resilient                     | The vtable slot in the metadata of the object's class. Its own symbol misses an override |
| Requirement of a resilient protocol                                   | The dispatch thunk (`Tj`) of the requirement, with the metadata and the witness table    |
| Requirement of another protocol                                       | The slot of the witness table, with the same arguments                                   |
| `@objc dynamic` member                                                | `objc_msgSend` with the selector                                                         |
| `async` method of a resilient class                                   | The async function pointer record of the thunk (`TjTu`)                                  |

## Async functions

An `async` function receives a context from its caller and finishes by calling a function stored in that context, not by returning. Each `async` function has an async function pointer record (`Tu`): a 32-bit relative pointer to the code and the 32-bit size of the context. The caller allocates a context of that size, normally with `swift_task_alloc`. The context begins with two pointers, both signed on arm64e: `Parent`, the context of the caller, and `ResumeParent`, the function where the caller continues.

| Register  | At entry                                                    | When the function finishes         |
| --------- | ----------------------------------------------------------- | ---------------------------------- |
| `x22`     | The new context                                             | The same context                   |
| `x0`-`x7` | Addresses of results returned in memory, then the arguments | The direct results                 |
| `x20`     | `self` or the closure context                               | The error, for a `throws` function |

The function returns `void`. A result in memory has its address passed as a leading ordinary argument, not in `x8`. To finish, the function jumps to `ResumeParent` with the registers of the last column. When it suspends instead, it returns to whatever resumed the task, and the rest of it runs later, possibly on another thread.

## Tasks, executors and actors

A task is the unit that runs `async` code. It is a heap object that stores the function and the context to resume, at offsets `0x38` and `0x40`, both signed. A thread knows the task it is running from thread-local state, which the runtime sets while it runs the task.

An executor is where tasks run. A reference to a serial executor is two words, an identity and an implementation. Both are zero for the generic executor, which is the global concurrent pool. For a default actor the identity is the actor and the implementation is zero.

An actor is a class instance. A default actor keeps 12 words of private state after the 16-byte object header, so its stored properties start at `0x70`. An `async` function isolated to an actor begins by switching to the actor's executor (`swift_task_switch`). If the task is already there the function continues inline. Otherwise the task is enqueued on that executor, and the function continues when it runs there.

A synchronous function isolated to an actor has the ordinary convention and normally contains no check. An injected call to it runs, but it is not serialized with the actor. Run a call that touches `@MainActor` state on the main thread. The `@objc` thunk of a `@MainActor` method compiled in Swift 6 mode checks its executor, and the check stops the process when it runs on another thread.

## Calling an async function from a debugger

An injected call sets the argument registers, jumps to the function and waits for it to return to the return address. An `async` function fits none of this. It needs a current task on the thread, a context that its caller allocates, and a function to call when it finishes. It may also suspend and finish on another thread, which cannot happen while the debugger holds the other threads stopped. A call into the concurrency runtime can also deadlock when another thread was stopped inside it holding a lock.

The runtime can supply the task. The steps below follow from the runtime source and are untested.

1. Create a task with `swift_task_create(flags, options, resultType, entry, closureContext)`. It returns the task in `x0` and its initial context in `x1`. Bit 12 of `flags` enqueues the task at once. A null `resultType` makes a task that keeps no result.
1. Pass an async function pointer record as `entry`. The runtime calls it as a closure, with the context in `x22` and `closureContext` in `x20`. Only a function with no parameters and no direct result has that shape, such as `func f() async` or a method of a class with `self` as the closure context. Any other function needs code inside the process that has the closure shape and forwards to it.
1. On arm64e, sign `entry` with the DA key, which needs a signing operation inside the process.
1. Resume the whole process, because the task runs on a thread of its executor.
1. Wait for the task to finish. It finishes by calling the `ResumeParent` of its initial context, on whichever thread runs it last, with a thrown error in `x20`. Then release the task.

## Sources

Files of [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce):

- [`docs/LibraryEvolution.rst`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/LibraryEvolution.rst)
- [`include/swift/ABI/Metadata.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/Metadata.h)
- [`include/swift/ABI/MetadataValues.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/MetadataValues.h)
- [`lib/SIL/IR/SILSymbolVisitor.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/SIL/IR/SILSymbolVisitor.cpp)
- [`lib/IRGen/GenThunk.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/IRGen/GenThunk.cpp)
- [`lib/IRGen/GenCall.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/IRGen/GenCall.cpp)
- [`include/swift/ABI/Task.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/ABI/Task.h)
- [`include/swift/Runtime/Concurrency.h`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Runtime/Concurrency.h)
