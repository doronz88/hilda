# The Swift ABI, for a debugger

What a tool outside the process has to know to call Swift functions and read Swift values on 64-bit Apple
platforms. These pages are written from the Swift compiler and runtime sources:
[swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce).

- [Calling convention](calling-convention.md): which register or memory each argument and result uses.
- [Mangling](mangling.md): how to read a symbol name, and what it says about a function.
- [Metadata](metadata.md): what the runtime records about a type, and where to find it.
- [Layout](layout.md): where the bytes of a value are.
- [Resilience, dispatch, concurrency](resilience-dispatch-concurrency.md): library evolution, how a method
  call reaches its implementation, and why `async` functions are different.

## In short

Swift on arm64 passes ordinary arguments as C does, in `x0`-`x7` and `v0`-`v7`, and returns results in
`x0`-`x3` and `v0`-`v3`. It adds three registers of its own: `x20` for the context, which is `self` in a
method; `x21` for a thrown error; and `x8` for the address of a result that is returned in memory.

A struct is passed as its fields, flattened into registers, when that takes four registers or fewer.
Anything larger is passed by address. So is a value of a generic type, with the metadata of the type as an
extra argument, and any struct or enum of a library built with library evolution unless it is declared
`@frozen`. Every system framework is such a library.

`self` of a class method is the object, in `x20`. `self` of a struct method follows the other arguments when
it fits registers, and is passed by address in `x20` when it does not, or when the method is `mutating`.

Arguments are borrowed and results are owned. Initializers and setters are the exception: they consume their
arguments.
