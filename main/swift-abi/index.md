# The Swift ABI, for a debugger

What a tool outside the process has to know to call Swift functions and read Swift values on 64-bit Apple platforms. These pages are written from the Swift compiler and runtime sources: [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce).

- [Calling convention](https://doronz88.github.io/hilda/latest/swift-abi/calling-convention/index.md): which register or memory each argument and result uses.
- [Mangling](https://doronz88.github.io/hilda/latest/swift-abi/mangling/index.md): how to read a symbol name, and what it says about a function.
- [Metadata](https://doronz88.github.io/hilda/latest/swift-abi/metadata/index.md): what the runtime records about a type, and where to find it.
- [Layout](https://doronz88.github.io/hilda/latest/swift-abi/layout/index.md): where the bytes of a value are.
- [Resilience, dispatch, concurrency](https://doronz88.github.io/hilda/latest/swift-abi/resilience-dispatch-concurrency/index.md): library evolution, how a method call reaches its implementation, and why `async` functions are different.

The last two sections say how Hilda uses all this. To use the Swift support, read [Swift support](https://doronz88.github.io/hilda/latest/hilda-swift-support/index.md).

## In short

Swift on arm64 passes ordinary arguments as C does, in `x0`-`x7` and `v0`-`v7`, and returns results in `x0`-`x3` and `v0`-`v3`. It adds three registers of its own: `x20` for the context, which is `self` in a method; `x21` for a thrown error; and `x8` for the address of a result that is returned in memory.

A struct is passed as its fields, flattened into registers, when that takes four registers or fewer. Anything larger is passed by address. So is a value of a generic type, with the metadata of the type as an extra argument, and any struct or enum of a library built with library evolution unless it is declared `@frozen`. Every system framework is such a library.

`self` of a class method is the object, in `x20`. `self` of a struct method follows the other arguments when it fits registers, and is passed by address in `x20` when it does not, or when the method is `mutating`.

Arguments are borrowed and results are owned. Initializers and setters are the exception: they consume their arguments.

## How Hilda calls a Swift function

Hilda does not set registers. It has LLDB compile a C call through a function pointer type that carries the Swift convention, and clang places every value:

```
typedef __attribute__((swiftcall)) long (*fn)(long,
                                              __attribute__((swift_context)) void *,
                                              __attribute__((swift_error_result)) void **);
void *error = 0;
long result = ((fn)0x100004000)(5, (void *)self, &error);
```

A value made of several scalars is declared as a C struct with one field per scalar, at the Swift offsets. The expression ends with a struct that holds the result registers and the error, which Hilda reads back.

`p.swift_call` stops there: you say how each value is passed. `p.swift[...]` works that out from the mangled name of the function:

1. `swift-demangle` on the host turns the name into a tree: the type the function belongs to, the labels, the type of each parameter and of the result, `throws`, `async`, and the generic parameters.
1. Each type is mangled again on its own and looked up in the process with `swift_getTypeByMangledNameInEnvironment`, which gives its metadata.
1. The metadata says how a value of the type is passed: its kind, its fields and their offsets, its size.

The name does not say whether a method of a struct is `mutating`, so Hilda passes `self` both ways at once: its address in `x20`, and its fields after the arguments when they fit registers. Each kind of method reads the one it expects and ignores the other.

Whether a struct or an enum is passed by address because of library evolution is not in the binary either. Hilda decides in this order:

1. What you said, in `p.swift.resilience.fixed` and `p.swift.resilience.resilient`.
1. A type imported from C has a fixed layout.
1. The `.swiftinterface` of the module in the SDK: by address if the module was built with library evolution and the type is not `@frozen`.
1. A type of the standard library has a fixed layout when the SDK has no interface for it.
1. A type of a system library, or of an image that has dispatch thunks, is taken to be passed by address.
1. Anything else has a fixed layout.

Step 5 is a guess, and it is wrong for a `@frozen` type of a library that has no interface file.

The tests in `tests/test_swift` exercise these rules against a small Swift program on macOS, and `test_swift_remote.py` runs against a debugserver on a device.

## What is not supported

| What                                                                                        | Instead                                                                             |
| ------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| `async` functions                                                                           | Nothing: they need a task to run in                                                 |
| Typed `throws` by name                                                                      | `p.swift_call` with `throws=True` says that it threw                                |
| Members of protocols, and what a protocol extension adds to a type, such as `Array.isEmpty` | `p.swift_call`, with the witness table from `p.swift.conformance`                   |
| `_read` and `_modify` accessors                                                             | The getter and the setter                                                           |
| A generic method of a generic struct                                                        | `p.swift_call`                                                                      |
| A parameter built from a generic parameter, such as `T?`                                    | `p.swift_call`                                                                      |
| A generic function constrained on an associated type, such as `T.Element: P`                | `p.swift_call`                                                                      |
| A `mutating` method of a generic struct whose layout does not depend on its parameters      | `p.swift_call`                                                                      |
| A tuple result with elements returned by address                                            | `p.swift_call`                                                                      |
| Making an enum value by its case                                                            | `Type(rawValue=...)`, or a function of the program that returns one                 |
| A method without a symbol                                                                   | `vtable` of the type has its address, for `p.swift_call`                            |
| A function of another system image than that of its type                                    | `p.swift.function(name, image=...)`, or add the image to `p.swift.extension_images` |

A String made for an argument and an object a call returns are not released. The structs and enums Hilda holds are, at the next call after you drop them.
