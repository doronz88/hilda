# Swift name mangling

A mangled name encodes a declaration's module, context, name and type in one string. This page covers how to read such a name, how types and entities are encoded, the suffixes of compiler-generated symbols, and how to turn a mangled type name into metadata or readable text at run time.

## Prefixes

| Prefix | Meaning                                                                                   |
| ------ | ----------------------------------------------------------------------------------------- |
| `$s`   | Stable mangling, Swift 5 and later                                                        |
| `$S`   | Swift 4.2                                                                                 |
| `_T0`  | Swift 4.0. The operators are the same, but argument labels sit inside the parameter tuple |
| `_Tt`  | Objective-C runtime name of a Swift class or protocol: `_TtC<module><name>`               |

Mach-O adds the C underscore to every symbol, so a `$s` name is `_$s` on disk. The async top-level entry point is named `async_Main` and has no prefix. A `.` where an operator is expected ends the mangling. What follows it, such as `.1` or `.cold`, is a suffix added by LLVM.

## Reading a name

A name is a flat list of operators in postfix order: operands come first, then the operator that consumes them. A reader keeps a stack. Each operator pops its operands and pushes one result. An identifier is an operand, and a later operator decides what it means. In `4Test3FooC` the trailing `C` makes `Foo` a class in module `Test`.

```
func scale(_ point: Point, by factor: Double) -> Point   // in module probe, where Point is a struct
```

The symbol is `$s5probe5scale_2byAA5PointVAE_SdtF`. It demangles to `probe.scale(_: probe.Point, by: Swift.Double) -> probe.Point`.

| Piece    | Meaning                                                                        |
| -------- | ------------------------------------------------------------------------------ |
| `$s`     | Prefix                                                                         |
| `5probe` | Identifier `probe`, the module                                                 |
| `5scale` | Identifier `scale`, the function name                                          |
| `_`      | Label of the first parameter: none                                             |
| `2by`    | Label of the second parameter: `by`                                            |
| `AA`     | Substitution 0, `probe`                                                        |
| `5Point` | Identifier `Point`                                                             |
| `V`      | Struct: pops `Point` and its context and pushes `probe.Point`, the result type |
| `AE`     | Substitution 4, `probe.Point`, the first parameter                             |
| `_`      | Ends the first tuple element                                                   |
| `Sd`     | `Swift.Double`, the second parameter                                           |
| `t`      | Tuple: the parameter list `(probe.Point, Swift.Double)`                        |
| `F`      | Function: pops parameters, result, labels, name and context                    |

## Identifiers

| Form                         | Meaning                                                                          |
| ---------------------------- | -------------------------------------------------------------------------------- |
| `<len><chars>`               | Plain identifier, such as `5probe`                                               |
| `0...`                       | Identifier with word substitutions                                               |
| `00<len><chars>`             | Punycode, for non-ASCII names                                                    |
| `<identifier>oi`, `op`, `oP` | Infix, prefix, postfix operator: `2eeoi` is infix `==`, `1poi` is `+`            |
| `s`, `So`                    | Modules `Swift` and `__C`. `__C` holds every imported C, Objective-C or C++ type |

A word is a run of letters and digits inside an identifier. A new word starts after `_` and at an uppercase letter that follows a non-uppercase character. Words of two or more characters are lettered a, b, c in order of appearance, up to 26. In a `0...` identifier a lowercase letter names a word and more follows, and an uppercase letter names the last one. Literal text is `<len><chars>`, and a final `0` ends the identifier when no literal text follows the last word. After `5Actor`, `02MyA0` reads `MyActor`.

A name can carry a discriminator. `<name>L<INDEX>` is a declaration local to a function body and demangles as `bar #1`. `<name><file-identifier>LL` is a file-private declaration, where the second identifier names the file. An `INDEX` is `_` for 0 and `<N>_` for N+1.

## Substitutions

A substitution refers back to something the name already spelled out. The reader appends each of these to a table as it appears: an identifier, a nominal type, a bound generic type, an `Sg` optional, an associated type, an opaque type. Standard-library abbreviations, tuples and function types do not enter the table.

`AA` to `AZ` are entries 0 to 25, and `A_`, `A0_`, `A1_` are entries 26, 27, 28. Several references can share one `A`: a lowercase letter means more follow and an uppercase letter is the last, so `AaeB` is entries 0, 4 and 1. A count repeats a letter: `A3a2B` is entry 0 three times, then entry 1 twice.

Common standard-library types have fixed abbreviations. A count repeats one, so `S2i` is `Si` `Si`. Three more fixed spellings are `yt` for `()`, `yp` for `Any` and `yXl` for `AnyObject`.

|      |           |      |                  |       |             |       |                            |
| ---- | --------- | ---- | ---------------- | ----- | ----------- | ----- | -------------------------- |
| `Si` | Int       | `SS` | String           | `Sa`  | Array       | `SP`  | UnsafePointer              |
| `Su` | UInt      | `Ss` | Substring        | `SD`  | Dictionary  | `Sp`  | UnsafeMutablePointer       |
| `Sb` | Bool      | `SJ` | Character        | `Sh`  | Set         | `SV`  | UnsafeRawPointer           |
| `Sd` | Double    | `Sq` | Optional         | `Sn`  | Range       | `Sv`  | UnsafeMutableRawPointer    |
| `Sf` | Float     | `SO` | ObjectIdentifier | `SN`  | ClosedRange | `SR`  | UnsafeBufferPointer        |
| `SQ` | Equatable | `SH` | Hashable         | `SL`  | Comparable  | `Sr`  | UnsafeMutableBufferPointer |
| `ST` | Sequence  | `Sl` | Collection       | `ScT` | Task        | `ScM` | MainActor                  |

## Types

| Mangling                   | Meaning                                                 | Example                                             |
| -------------------------- | ------------------------------------------------------- | --------------------------------------------------- |
| `<context><name>V`         | Struct                                                  | `4main3FooV` is `main.Foo`                          |
| `<context><name>C`         | Class                                                   | `So8NSObjectC` is `__C.NSObject`                    |
| `<context><name>O`         | Enum                                                    | `s5NeverO` is `Swift.Never`                         |
| `<context><name>P`         | Protocol                                                | `4main1PP` is `main.P`                              |
| `<type>y<args>G`           | Bound generic                                           | `SaySiG` is `[Int]`, `SDySSSiG` is `[String : Int]` |
| `<type>Sg`                 | Optional, short for `<type>ySqG`                        | `SSSg` is `String?`                                 |
| `<e1>_<e2>...t`            | Tuple, with `_` after the first element                 | `Si_SSt` is `(Int, String)`                         |
| `<result><params>c`        | Escaping function                                       | `SiSS_Sdtc` is `(String, Double) -> Int`            |
| `<type>m`, `Xp`            | Metatype, existential metatype                          | `Sim` is `Int.Type`, `4main1P_pXp` is `main.P.Type` |
| `<proto>_<proto>...p`      | Existential or protocol composition                     | `4main1P_AA1Qp` is `main.P & main.Q`                |
| `<type>Xw`, `Xo`, `Xu`     | `weak`, `unowned`, `unowned(unsafe)` reference          | `SiSgXw`                                            |
| `x`, `q_`, `q0_`           | Generic parameter 0, 1, 2 at depth 0                    | Printed `A`, `B`, `C`                               |
| `<name>Qz`                 | Associated type of the first generic parameter          | `7ElementQz` is `A.Element`                         |
| `Bo`, `Bp`, `Bw`, `Bi<N>_` | Builtin native object, raw pointer, word, N-bit integer | `Bi64_`                                             |

The context of a nested type is its outer type: `4main5OuterV5InnerV` is `main.Outer.Inner`. A nested generic type has one argument list per level, outermost first and separated by `_`: `4main5OuterV5InnerVySi_SSG` is `main.Outer<Int>.Inner<String>`. Where the grammar expects a protocol, as in a conformance or a protocol list, the protocol has no `P`: `s5Error_p` is the existential `Swift.Error`.

A function type puts the result first. The parameters are `y` for none, a bare type for one unlabeled parameter, and a tuple otherwise. A tuple element's label follows its type: `Si1x_SS1yt` is `(x: Int, y: String)`. A parameter takes a suffix for its convention: `z` is `inout`, `h` is `__shared`, `n` is `__owned` and `d` is variadic. Annotations follow the parameters in this order: `Ya` for `async`, `Yb` for `@Sendable`, `K` for `throws`, `<type>YK` for typed throws and `<type>Yc` for a global actor. The last operator gives the kind of function: `c` is escaping, `XE` is non-escaping, `XB` is `@convention(block)` and `XC` is `@convention(c)`.

## Entities

An entity is a declaration: a context, then a name and type, then an operator that says what it is. The context is a module, a type, another function, or an extension.

| Mangling after the context                                        | Entity                                                  |
| ----------------------------------------------------------------- | ------------------------------------------------------- |
| `<name><labels><result><params><annotations><generic-signature>F` | Function or method                                      |
| `<labels><function-type>fC`, `fc`                                 | Allocating initializer, initializer of existing storage |
| `fD`, `fd`                                                        | Deallocating deinitializer, deinitializer               |
| `<name><type>v<accessor>`                                         | Variable or property                                    |
| `<labels><type>i<accessor>`                                       | Subscript                                               |
| `<function-type>fU<INDEX>`, `fu<INDEX>`                           | Explicit closure, implicit closure                      |
| `Z` after any of these                                            | `static` or `class` member                              |

The label list is empty when the function has no parameters and `y` when it has parameters and none is labeled. Otherwise it has one item per parameter: an identifier, or `_` for an unlabeled parameter. The accessor letters are `g` for the getter, `s` for the setter, `M` and `r` for the `_modify` and `_read` coroutines, `w` and `W` for `willSet` and `didSet`, `lu` and `au` for the unsafe and unsafe mutable addressors, and `i` for an `init` accessor. `p` is the storage itself, not an accessor.

```
class Counter {                                    // in module probe
    var count = 0
    func mayThrow(_ x: Int) throws -> Int { ... }
}
```

```
$s5probe7CounterCACycfC             probe.Counter.__allocating_init() -> probe.Counter
$s5probe7CounterCACycfc             probe.Counter.init() -> probe.Counter
$s5probe7CounterC5countSivg         probe.Counter.count.getter : Swift.Int
$s5probe7CounterC5countSivgTj       dispatch thunk of probe.Counter.count.getter : Swift.Int
$s5probe7CounterC8mayThrowyS2iKF    probe.Counter.mayThrow(Swift.Int) throws -> Swift.Int
```

In the initializers `AC` is substitution 2, `probe.Counter`, the result type. `y` means no parameters and `c` closes the function type. The demangler prints `fC` as `__allocating_init` when the context is a class and as `init` otherwise. In `mayThrow`, `S2i` is the result `Int`, then the single unlabeled parameter `Int`.

A global variable is a variable whose context is a module: `$s4main1xSivp`. Its mutable addressor, `$s4main1xSivau`, is the function that accesses it. `WZ` and `Wz` name its one-time initialization function and token. A member of an extension declared in another module has the context `<extended-type><module>E`, as in `$sSS10FoundationE19_bridgeToObjectiveCSo8NSStringCyF`. A constrained extension adds its generic signature before the `E`.

## Generic signatures

A generic signature sits just before `F` in a function and before `E` in an extension. It lists the requirements and ends with `l`. `$s5probe8describeySSxlF` is `probe.describe<A>(A) -> Swift.String`: one parameter, no requirements. With more than one parameter the count precedes the `l`: `r0_l` is `<A, B>`. Inside a requirement the parameter is `z` for the first, `_` for the second, `0_` for the third and `d__` for the first at depth 1.

| Mangling                 | Requirement                     | Example                                              |
| ------------------------ | ------------------------------- | ---------------------------------------------------- |
| `<proto>R<param>`        | Conformance                     | `STRz` is `A: Sequence`, `SHR_` is `B: Hashable`     |
| `<type>Rs<param>`        | Same type                       | `SiRsz` is `A == Int`                                |
| `<type><assoc>Rt<param>` | Same type on an associated type | `Si7ElementRtz` is `A.Element == Int`                |
| `Rl<param><layout>`      | Layout                          | `RlzC` is `A: AnyObject`                             |
| `Ri<INDEX><param>`       | Inverse                         | `Ri_z` is `A: ~Copyable`, `Ri0_z` is `A: ~Escapable` |

## Symbol suffixes

A suffix operator turns a type, a conformance or an entity into the name of a compiler-generated symbol. Accessors, functions and thunks are code. Metadata, descriptors, tables, cache variables and offsets are data.

| Suffix                   | After                       | Symbol                                                                        |
| ------------------------ | --------------------------- | ----------------------------------------------------------------------------- |
| `N`, `Mf`                | Type                        | Type metadata at its address point, full type metadata from its start         |
| `Ma`                     | Type                        | Type metadata accessor                                                        |
| `Mn`, `Mp`               | Type, protocol              | Nominal type descriptor, protocol descriptor                                  |
| `Md`, `MD`               | Type                        | Demangling cache variable for the type's metadata. `MD` is the older spelling |
| `MF`                     | Type                        | Reflection field descriptor                                                   |
| `WV`, `w<kk>`            | Type                        | Value witness table, one value witness function (`wxx` is destroy)            |
| `Mc`, `WP`               | Conformance                 | Protocol conformance descriptor, protocol witness table                       |
| `Wvd`                    | Property (`...vp`)          | Field offset variable                                                         |
| `Tj`, `Tq`               | Method                      | Dispatch thunk, method descriptor                                             |
| `TW`                     | Conformance and requirement | Protocol witness thunk                                                        |
| `To`, `TO`, `TA`         | Function                    | `@objc` thunk, `@nonobjc` thunk, partial application forwarder                |
| `TQ<INDEX>`, `TY<INDEX>` | Async function              | Await resume partial function, suspend resume partial function                |
| `Tu`                     | Async function              | Async function pointer: 32-bit relative function pointer, 32-bit context size |
| `Tg<pass>`, `Tf<pass>`   | Function                    | Generic and function-signature specialization, usually `Tg5`, `Tf4`           |

A conformance is mangled as the type, the protocol, then the module that declares the conformance. `$sSiSHsWP` is `protocol witness table for Swift.Int : Swift.Hashable in Swift`. The entity inside a `TW` name is the protocol's requirement, not the conforming type's method. Suffixes stack and apply from right to left: `...FTWTQ0_` is the await resume partial function of a protocol witness thunk.

Some generated functions do not use the Swift calling convention: the metadata accessor `Ma`, the value witness functions, the `@objc` thunk `To`, and the witness table accessors and instantiation function `Wl`, `WT`, `Wb` and `WI`.

## Type names stored in metadata

Field descriptors, generic-argument lists and other metadata records store mangled type names. Such a name has no `$s` prefix and denotes exactly one type: `SiSg`, `SaySSG`, `4main3BoxVySiG`. In place of a declaration it can hold a symbolic reference: one control byte followed by raw bytes, which can contain NUL.

| Control byte   | Payload                | Refers to                                                          |
| -------------- | ---------------------- | ------------------------------------------------------------------ |
| `0x01`         | 32-bit relative offset | A context descriptor: a nominal type, a protocol or an opaque type |
| `0x02`         | 32-bit relative offset | A pointer to a context descriptor                                  |
| `0x09`         | 32-bit relative offset | A metadata access function. The runtime calls it to get the type   |
| `0x0A`, `0x0B` | 32-bit relative offset | An extended existential type shape                                 |
| `0x0C`         | 32-bit relative offset | An Objective-C protocol                                            |
| `0xFF`         | None                   | Padding. Skip it                                                   |

The offset is relative to the offset field itself, one byte past the control byte. The target is that address plus the signed little-endian offset. For `0x02`, load a pointer from the target and strip its signature on arm64e. The descriptor's kind says what the reference denotes.

`strlen` does not find the end of such a string. Scan it: after a byte from `0x01` to `0x17` skip 4 bytes, after a byte from `0x18` to `0x1F` skip 8 bytes, and stop at the first NUL elsewhere. A symbolic reference to a type takes a slot in the substitution table.

## Looking up metadata by name

```
const Metadata *swift_getTypeByMangledNameInContext(const char *name, size_t length,
    const void *contextDescriptor, const void *const *genericArgs);
```

The runtime turns a prefix-less type name into a metadata pointer. Generic parameters in the name, such as `x` and `q_`, resolve through the context descriptor and the generic arguments. Pass null for both when the name has no generic parameters. The function returns null when the name does not parse. It also accepts `Module.ClassName`, with exactly one dot, and looks that up as a class.

The function uses the Swift calling convention. Its arguments are all integers and pointers, so on arm64 a call set up as a C call works. The runtime resolves a symbolic reference relative to where its bytes sit, so pass a name that contains one by its original address, not as a copy.

`swift_getTypeByMangledNameInContext2` is the same function with a signed context descriptor pointer. `swift_stdlib_getTypeByMangledNameUntrusted(name, length)` backs `Swift._typeByName(_:)`, rejects any name with a byte from `0x01` to `0x1F`, and is not exported from libswiftCore.

## Demangling

`swift-demangle` prints `name ---> demangled` for each name on its command line. With no names it filters standard input and replaces every mangled name it finds. `-simplified` drops module names and argument types, as in `scale(_:by:)`. `-type` reads the input as a prefix-less type name. `-expand` also prints the node tree. `-classify` marks thunks and functions that do not use the Swift calling convention.

```
char *swift_demangle(const char *mangledName, size_t mangledNameLength,
                     char *outputBuffer, size_t *outputBufferSize, uint32_t flags);
```

libswiftCore exports `swift_demangle` with the C calling convention. Pass 0 for `flags`: any other value is a fatal error in the process. With a null `outputBuffer` the function returns a string the caller frees with `free`. It accepts whole symbols only, not bare type names such as `Si`. It returns null when the name is not a Swift symbol, and it tests that on `mangledName` as a NUL-terminated string whatever the length argument says. When the prefix is right and the rest does not parse, it returns the input unchanged. A demangler older than the compiler that produced a name does not know newer operators and fails in that way.

## What a name does not say

A method's signature has no `self`. A method is a function whose context is a type, and `Z` marks it as `static` or `class` without saying which. Nothing marks a method as `mutating`. A member of an unconstrained extension in the type's own module is usually mangled as if the type declared it. An imported C or Objective-C type is in module `__C` whatever its real Clang module. A file-private declaration has a discriminator only when its context does not already make it unique.

## Sources

Files of [swiftlang/swift](https://github.com/swiftlang/swift) at commit [`1aedbbc2f0f2`](https://github.com/swiftlang/swift/tree/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce):

- [`docs/ABI/Mangling.rst`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/docs/ABI/Mangling.rst)
- [`lib/Demangling/Demangler.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/Demangling/Demangler.cpp)
- [`lib/Demangling/NodePrinter.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/Demangling/NodePrinter.cpp)
- [`lib/Demangling/Context.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/Demangling/Context.cpp)
- [`lib/AST/ASTMangler.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/lib/AST/ASTMangler.cpp)
- [`include/swift/Demangling/StandardTypesMangling.def`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/include/swift/Demangling/StandardTypesMangling.def)
- [`stdlib/public/runtime/MetadataLookup.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/runtime/MetadataLookup.cpp)
- [`stdlib/public/runtime/Demangle.cpp`](https://github.com/swiftlang/swift/blob/1aedbbc2f0f29b64ad24e00ce1fe34ffae08afce/stdlib/public/runtime/Demangle.cpp)
