# The Swift calling convention on arm64 and arm64e

This page describes how a Swift function signature becomes registers on arm64 and arm64e: the order of the arguments, when a value is passed by address, where `self` goes, who owns each value, and what throwing, generic and async functions add. It serves a debugger that calls Swift functions in another process.

## Registers

Swift on arm64 uses the C convention's registers for ordinary arguments and results, and three of its own.

| Register             | Role                                                     |
| -------------------- | -------------------------------------------------------- |
| `x0`-`x7`            | Integer and pointer arguments                            |
| `v0`-`v7`            | Floating-point and vector arguments                      |
| `x0`-`x3`, `v0`-`v3` | Results                                                  |
| `x8`                 | Address of the result, when it is returned in memory     |
| `x20`                | Context: `self` of a method, or the context of a closure |
| `x21`                | Error: zero on return unless the function threw          |
| `x22`                | Async context                                            |

The context and error registers are callee-saved in the C convention, so a function that does not use them leaves them alone. Because they have registers of their own, they never shift the ordinary arguments.

Arguments that do not fit in registers go on the stack, packed to their natural alignment and not to 8-byte slots. A register that holds a small integer is defined only in the bits of that integer's width. A `Bool` is bit 0 of its register, so mask the other bits when reading one.

## Parameter order

A function that is not async receives its lowered parameters in this order. Each takes the next ordinary argument register, except where the right column names a register.

```
addresses of results returned in memory    x8 when there is exactly one (see Results)
formal parameters                          declaration order, each split into scalars
self                                       when it is not passed in x20
metadata of the Self type                  when self is a struct or enum passed by address
type metadata                              one per generic parameter
witness tables                             one per conformance requirement
context                                    x20: self, or a closure context
error                                      x21
address for a typed error                  throws(E) with the error returned in memory
Self metadata, Self witness table          protocol requirements only
```

An empty value takes no parameter at all: an empty struct, `()`, the metatype of a struct or enum. A tuple parameter is split into one parameter per element, and each element is passed on its own.

## Direct and indirect values

A value is passed either directly, split into registers, or indirectly, as the address of memory that holds it. A type whose layout the callee cannot know at compile time is always passed and returned by address:

- A generic parameter `T` of the function, whatever type it is bound to, unless it is constrained to classes.
- An existential such as `Any` or `any P`.
- A struct with a `weak` field.
- A resilient struct or enum.
- Any struct, enum or tuple that contains one of the above.

An existential whose protocol is class-bound, and `any Error`, are references and are passed directly. The address of an `Any` points to a 32-byte container: a three-word buffer and the type metadata. An `any P` container adds one witness table per protocol.

A struct or enum is resilient when it is public, not `@frozen`, not imported from C, and its module is built with library evolution, as Foundation and SwiftUI are. A resilient type is indirect in every signature, including the internal functions of its own module. Type metadata does not record `@frozen`. The `.swiftinterface` of the module does.

A value of any other type is passed by address when it needs more than four registers. Integer and floating-point registers count together, and the limit is the same for parameters and results. A struct of four `Int` fields travels in `x0`-`x3`, and a struct of five is passed as one pointer. The address of an indirect parameter goes in an ordinary integer register. An `inout` parameter is always passed this way.

## Splitting a value into registers

A direct value is flattened into a sequence of scalars, and each scalar takes the next free register of its class: `x` registers for integers and pointers, `v` registers for floats and doubles.

- A struct or tuple contributes each field at its byte offset, recursively.
- Integers that share an aligned 8-byte chunk merge into one integer, the smallest power-of-two size that covers them.
- An integer alone in its chunk keeps its own width.
- Floats and vectors are never merged.
- The payload of an enum is integers, one per 8-byte chunk, even when the payload type is floating point.

| Swift type                                   | Scalars (and byte offsets)             | Registers        |
| -------------------------------------------- | -------------------------------------- | ---------------- |
| `struct { Int32, Int32 }`                    | `i64`                                  | `x0`             |
| `struct { Bool, (Int16, Int64) }`            | `i1, i16, i64` at 0, 8, 16             | `w0, w1, x2`     |
| `struct { Float, Bool, (Int16, Float) }`     | `float, i1, i16, float` at 0, 4, 8, 12 | `s0, w0, w1, s1` |
| `Int?`, `Double?`                            | `i64, i8`: payload, tag (1 for `nil`)  | `x0, w1`         |
| `Int32?`, `Float?`                           | `i64`                                  | `x0`             |
| `String`                                     | `i64, ptr`                             | `x0, x1`         |
| `Array`, `Dictionary`, `Set`                 | `ptr`                                  | `x0`             |
| Class reference, `C?`, `C.Type`, `any Error` | `ptr`                                  | `x0`             |
| `(Int) -> Int`                               | `ptr, ptr`: function, context          | `x0, x1`         |
| `any P` where `P: AnyObject`                 | `ptr, ptr`: object, witness table      | `x0, x1`         |

The compiler does this flattening with clang's lowering for the `swiftcall` convention. A C function declared `swiftcall` with one scalar parameter per component therefore receives the value exactly as Swift passes it. A C struct works too, when it has the same scalars at the same byte offsets. Swift layout is not C layout: a nested struct occupies its size, not its stride, so the next field can reuse its tail padding.

## Results

All the direct results of a function form one value, flattened as above. Up to four registers come back directly. Integer and floating-point components are numbered separately, so `(Int, Double, Int, Double)` returns in `x0`, `d0`, `x1`, `d1`.

A result that needs more than four registers, or whose type is passed by address, is returned in memory. The caller passes the address of uninitialized memory of the type's size and alignment, and the callee initializes it. A function that throws leaves it uninitialized. The address is in `x8` only when the function has exactly one result in memory and no direct result. In every other case the addresses are ordinary leading arguments:

```
func g<T>(_ a: T) -> T           // x8 = address of the result, x0 = &a, x1 = T metadata
func h<T, U>() -> (T, U)         // x0, x1 = addresses of the results, x2, x3 = metadata, no x8
func k<T>(_ a: T) -> (T, Int)    // x0 = address of the T, x1 = &a, x2 = T metadata, returns the Int in x0
```

## `self`

`self` is the last formal parameter. It goes in `x20` when it is a single pointer: a class instance, the metatype of a class, or the address of a value passed by address. Otherwise it is flattened into the next free ordinary registers after the other parameters, or not passed at all.

| Member                                                                     | `self`                                                  |
| -------------------------------------------------------------------------- | ------------------------------------------------------- |
| Method of a class                                                          | `x20` = the object                                      |
| Method of a struct or enum, `self` fits four registers                     | Ordinary registers, after the other parameters          |
| Method of a struct or enum, `mutating` or with `self` passed by address    | `x20` = address of the value                            |
| Static method or initializer of a struct or enum                           | Not passed                                              |
| `class` or `static` method of a class                                      | `x20` = class metadata, possibly of a subclass          |
| Allocating initializer of a class (`fC`)                                   | `x20` = class metadata                                  |
| Initializing initializer of a class (`fc`)                                 | `x20` = the allocated object, which the callee consumes |
| Method of a protocol extension, protocol requirement, witness thunk (`TW`) | `x20` = address of the value                            |

A method of a struct or enum takes `self` by address when the value is larger than four registers, generic, resilient, or otherwise passed by address. An empty `self` is not passed. Both initializers of a class return the object in `x0`. The initializer of a struct or enum returns the value as an ordinary result. A global function does not use `x20`.

A method of a protocol extension is generic over `Self`. After its formal parameters it takes the metadata of `Self` and the witness table of `Self: P` as ordinary arguments. A protocol requirement takes the same two pointers as its last two arguments. To call either on an `any P` value, pass in `x20` the address of the value inside the existential container, not of the container. The two pointers come from the container.

The symbol of a method that is declared in the body of a class and not `final` runs that class's implementation, even on an instance of a subclass. The dispatch thunk (`Tj`) of a resilient class has the method's own signature and finds the override in the metadata of `self`.

## Ownership

By default the caller lends its arguments (+0) and owns the results (+1). Two kinds of declaration take their arguments owned: an initializer consumes every argument, and a setter consumes the new value. The initializing initializer of a class (`fc`) also consumes `self`. A parameter can override the default: `consuming` and `__owned` make it owned, `borrowing` and `__shared` make it borrowed. Types with no references, such as `Int`, need no ownership handling.

The caller keeps a borrowed argument alive for the duration of the call and releases nothing afterwards. The callee neither changes nor destroys a borrowed value that is passed by address. It consumes an owned argument. A caller that still needs the value retains or copies it first, with `swift_retain`, `swift_bridgeObjectRetain` or the `initializeWithCopy` value witness of the type. For an owned value passed by address, the callee destroys the contents and the memory stays with the caller.

The caller owns a direct result and releases it when done. It owns the contents of a result returned in memory and destroys them with the `destroy` value witness of the type. A thrown error is owned as well, and is released with `swift_errorRelease`.

## Throwing functions

A function that `throws` reports the error in `x21`. The caller sets `x21` to zero before the call. If it is nonzero on return, it points to the error box, and the direct result is undefined. A throwing function always has a context parameter: a global function ignores `x20`, but a C prototype for it still declares the context.

Typed `throws(E)` uses `x21` only as a flag: the callee stores 1 to throw. When `E` is made of integers and pointers only and the function returns nothing in memory, the error shares the result registers. Each integer result register doubles as the next component of the error, widened to the larger of the two. Floating-point result registers are skipped, and error components left over follow. The caller reads the registers as a result or as an error according to `x21`. With a one-word `E`, `throws(E) -> Int` returns either one in `x0`, and `throws(E) -> (Float, Float)` returns the result in `s0`, `s1` and the error in `x0`.

In every other case the caller passes the address of memory for the error as one more ordinary argument, after the generic arguments, and the callee initializes it before it sets the flag. This covers a generic or address-only `E`, an `E` with floating-point fields, and a function with a result in memory. A three-word error is returned in registers. What size forces an error into memory is not established.

## Generic functions

A value whose type is a generic parameter of the function is passed by address. After the formal parameters the function takes ordinary pointer arguments: one type metadata pointer per generic parameter, in declaration order, then one witness table per conformance requirement. A parameter that a same-type constraint makes concrete or equal to another gets no metadata. Conformance requirements are ordered by the parameter they constrain, with a parameter before its associated types. The protocols of one parameter are sorted by module name, then by protocol name. Superclass, `AnyObject` and same-type requirements add nothing. Neither do `@objc` and marker protocols, which have no witness table.

Some of these arguments are omitted because another argument already carries them:

- A class instance passed directly carries the generic arguments of its class in its metadata.
- `self` of a struct or enum passed by address adds one argument, the metadata of the whole `Self` type, and the generic arguments of the type and the witness tables of its signature are read from that.
- A metatype argument `G<T>.Type` carries `T`.
- A protocol requirement takes only the trailing `Self` metadata and witness table.

A struct or enum passed directly, `self` included, carries nothing, and neither does a `T.Type` argument, which may be the metatype of a subclass. Requirements that a constrained extension or the method itself adds are always passed.

```
class Box<T> { func m<U>(_ u: U) }         // x0 = &u, x1 = U metadata, x20 = self
struct G<T> { var v: T; func m() }         // x0 = metadata of G<T>, x20 = &self
struct H<T> { var c: Box<T>; func m() }    // x0 = self.c, x1 = T metadata
```

## Closures and function values

A Swift function value is two pointers: the function and its context. It is passed directly, in two integer registers. To call one, put the arguments in the ordinary registers and the context in `x20`. The context may be null when the function captures nothing. The callee borrows the context. A closure argument is borrowed whether or not it is `@escaping`, and a callee that keeps an escaping closure retains it itself.

## Pointer authentication on arm64e

On arm64e a code pointer is signed with the IA key, and each kind of pointer has its own schema.

| Pointer                               | Address-diversified        | Discriminator                     |
| ------------------------------------- | -------------------------- | --------------------------------- |
| C function pointer (`@convention(c)`) | No                         | 0                                 |
| Swift function value                  | No                         | Hash of the lowered function type |
| Class vtable entry                    | Yes, with the slot address | Hash of the method's mangled name |
| Witness table entry                   | Yes, with the slot address | Hash of the requirement           |

Calling the address of a symbol through a C function pointer type needs the first schema: sign the address with `ptrauth_sign_unauthenticated(address, ptrauth_key_asia, 0)`. This also holds when the pointer type is declared `swiftcall`. A vtable or witness table slot read from memory is stripped and signed again the same way before it is called. A function value passed into Swift is authenticated with the discriminator of its type. Either sign it with that discriminator or pass a function value that the process made itself. The discriminator is the stable SipHash of a string that starts with `function:` and lists the lowered parameter and result types.

## Async functions

An async function cannot be called like the others. Its symbol is an entry function that returns nothing in registers and finishes by a tail call. On entry `x22` holds the callee's async context, and there is no error register. A result in memory never uses `x8`: its address is an ordinary leading argument. The other parameters keep the order above, with `self` or the closure context in `x20`.

The caller allocates the context with `swift_task_alloc`, which needs a current task. The size is the second 32-bit field of the async function pointer record (`Tu`), after a relative offset to the entry function. The first two words of the context are `Parent`, the caller's context, and `ResumeParent`, the function to resume. The rest is the callee's private frame. Arguments and results are not stored in the context.

To return, the callee tail-calls `ResumeParent` with its own context in `x22` and the direct results as ordinary arguments. A thrown error is passed to that function in `x20`, not in `x21`. A debugger therefore needs a task to run the function on and code of its own to receive the result.

## Worked examples

A throwing method of a class takes `a` in `x0`, `self` in `x20` and zero in `x21`. It returns in `x0`, or leaves the error in `x21`.

```
class C { func m(_ a: Int) throws -> Int }
```

```
long (*m)(long a, __attribute__((swift_context)) void *self,
          __attribute__((swift_error_result)) void **error) __attribute__((swiftcall));
```

A generic function takes its values by address, then the metadata, then the witness table. Its result is returned in memory through `x8`, which a C prototype declares as `swift_indirect_result`. Where Swift does not use `x8`, the address of a result is a plain leading pointer.

```
func f<T: P, U>(_ a: T, _ b: U) -> T
// x8 = address of the result, x0 = &a, x1 = &b, x2 = T metadata, x3 = U metadata, x4 = witness table of T: P
```

```
void (*f)(__attribute__((swift_indirect_result)) void *result, const void *a, const void *b,
          void *T, void *U, void *T_P) __attribute__((swiftcall));
```

## Sources

Files of [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce):

- [`docs/ABI/CallingConventionSummary.rst`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/ABI/CallingConventionSummary.rst)
- [`docs/ABI/CallingConvention.rst`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/ABI/CallingConvention.rst)
- [`docs/ABI/GenericSignature.md`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/ABI/GenericSignature.md)
- [`docs/SIL/Types.md`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/SIL/Types.md)
- [`lib/SIL/IR/SILFunctionType.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/SIL/IR/SILFunctionType.cpp)
- [`lib/IRGen/GenCall.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/IRGen/GenCall.cpp)
- [`lib/IRGen/GenProto.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/IRGen/GenProto.cpp)
- [`lib/IRGen/IRGen.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/IRGen/IRGen.cpp)
