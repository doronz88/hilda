# Hilda Swift Support

Hilda can call Swift functions and work with Swift objects, structs and enums in the debugged process, the same way it does for [Objective-C](https://doronz88.github.io/hilda/latest/hilda-objective-c-support/index.md). Everything is under `p.swift`.

The host needs Xcode: Hilda uses `swift-demangle` to read signatures and the SDK to know how framework types are passed.

The program in the examples

The examples debug `MyApp`. It prints the addresses of its `counter` and of its `origin`, and then calls `addInts` and `greet` every two seconds. Save it as [`MyApp.swift`](https://doronz88.github.io/hilda/latest/examples/MyApp.swift), build it, run it, and attach from another terminal:

```
swiftc MyApp.swift -o MyApp
./MyApp
hilda attach -n MyApp
```

```
import Foundation

struct Point {
    var x: Double
    var y: Double

    mutating func move(dx: Double) { x += dx }
}

enum Shape {
    case circle(Double)
    case rect(Int, Int)
    case none
}

struct Box<T> {
    var value: T
}

class Counter {
    var count: Int
    var name: String

    init(start: Int, name: String) {
        self.count = start
        self.name = name
    }

    func greet(_ who: String) -> String { "hello \(who) from \(name), count=\(count)" }

    class func kind() -> String { "Counter" }
}

class Garden {
    var spot = Point(x: 1, y: 2)
    var bed = Shape.circle(1.5)
}

func addInts(_ a: Int, _ b: Int) -> Int { a + b }

func scale(_ point: Point, by factor: Double) -> Point { Point(x: point.x * factor, y: point.y * factor) }

func describe<T>(_ value: T) -> String { "value=\(value) type=\(T.self)" }

var origin = Point(x: 0, y: 0)
let counter = Counter(start: 1, name: "main")

print("counter:", Unmanaged.passUnretained(counter).toOpaque())
withUnsafePointer(to: &origin) { print("origin: ", $0) }
fflush(stdout)

while true {
    counter.count = addInts(counter.count, 1)
    _ = counter.greet("loop")
    sleep(2)
}
```

## Finding types and functions

Subscript `p.swift` with the name Swift gives a type or a function:

```
Counter = p.swift['MyApp.Counter']
add = p.swift['MyApp.addInts']
URL = p.swift['Foundation.URL']
```

The module can be left out, and a function name only has to be long enough to be found. When several functions share it, say more:

```
p.swift['Counter']
p.swift['URL']
p.swift['MyApp.Counter.greet']
p.swift['URL.init(fileURLWithPath:)']
p.swift['MyApp.Counter.count.getter']
p.swift['$s5MyApp7CounterC5greetyS2SF']
```

A Swift type belongs to a module, and with the module Hilda asks the Swift runtime for it directly. Without the module there is nothing to ask for, so Hilda searches the types that the images list: those of the program first, then the standard library, then the images in `p.swift.extension_images`. That list starts with Foundation, which is why `URL` is found. It is also where Hilda looks for what an extension adds to a type of another image, as Foundation does for `String`. The rest of the system is left out because a process has hundreds of images and many of them use the same short names.

To use another framework the same way, add it in the shell or when starting Hilda:

```
p.swift.extension_images.append('SwiftUI')
```

```
hilda attach -n MyApp --swift-image SwiftUI
```

A generic type has to come with its arguments, which only a [mangled name](https://doronz88.github.io/hilda/latest/swift-abi/mangling/index.md) can spell: `p.swift['5MyApp3BoxVySiG']` is `Box<Int>`.

To see what there is:

```
p.swift.types()                             # the types of the program
p.swift.types('Foundation')                 # the types of one image
p.swift.functions('Foundation.URL.init')    # every function the name fits
```

## Calling

Call what you found with Python values. Argument labels are keywords, and they are optional:

```
add(3, 4)

counter = Counter(start=5, name='x')
counter = Counter(5, 'x')
counter.greet('me')
```

Hilda reads the signature of the function and converts each value:

| Swift                                                  | Python                                  |
| ------------------------------------------------------ | --------------------------------------- |
| `Int`, `UInt8`, ...                                    | `int`                                   |
| `Double`, `Float`                                      | `float`                                 |
| `Bool`, `String`                                       | `bool`, `str`                           |
| `T?`                                                   | the value, or `None`                    |
| a tuple                                                | `tuple`                                 |
| an instance of a class                                 | `SwiftSymbol`                           |
| a struct, an enum, `Array`, `Dictionary`, `Set`, `Any` | `SwiftValue`                            |
| an Objective-C object                                  | `Symbol`                                |
| a function                                             | a tuple of the function and its context |

Going in, an `Array` or a `Dictionary` can be given as a `list` or a `dict`, and a struct with a fixed layout as a tuple or a dict of its stored properties.

When a name has several overloads, the labels you give and the types of the values pick one. If that is not enough, Hilda refuses and lists the candidates:

```
>>> URL('/tmp/a')
TypeError: several init take these arguments; give the labels of one:
  Foundation.URL.init(fileURLWithPath: __shared Swift.String) -> Foundation.URL
  Foundation.URL.init(fileReferenceLiteralResourceName: Swift.String) -> Foundation.URL
  Foundation.URL.init(string: __shared Swift.String) -> Swift.Optional<Foundation.URL>

>>> URL(fileURLWithPath='/tmp/a')
<SwiftValue Foundation.URL held>
```

A method found by name is bound to what it is called on, and a generic function whose type cannot be told from the arguments is given it:

```
p.swift['MyApp.Counter.greet'].bind(counter)('me')

describe = p.swift['MyApp.describe']    # func describe<T>(_: T) -> String
describe(77)
describe.generic('Sf')(1.5)             # T is Float
```

A function that throws raises `hilda.exceptions.SwiftError`. Its `error` attribute is the thrown error.

## Objects

An instance of a Swift class is a `SwiftSymbol`. A call that returns an object returns one, and `swift_symbol` makes one out of any address:

```
counter = p.symbol(0x1053783c0).swift_symbol
counter.show()

counter.count
counter.count = 6
counter.greet('me')
```

A `SwiftSymbol` is still a `Symbol`, with `peek`, `poke`, `objc_symbol` and the rest. When a Swift member has the name of one of those attributes, the attribute wins and the member is reached by subscript. `show()` marks such members:

```
counter['name']
counter['name'] = 'y'
```

Static members belong to the type: `Counter.kind()`, not `counter.kind()`.

## Structs and enums

A struct or an enum is a `SwiftValue`. So is an `Array`, a `Dictionary`, a `Set` and an `Any`. It has the stored properties, computed properties and methods of the Swift value:

```
url = URL(fileURLWithPath='/tmp/some/file.txt')
url.pathExtension
url.appendingPathComponent('x.bin')

point = p.swift['MyApp.Point'](x=1.0, y=2.0)
point.x = 3.0
point.move(dx=1.0)

str(point)      # 'Point(x: 4.0, y: 2.0)', as Swift prints it
point.py()      # {'x': 4.0, 'y': 2.0}

garden = p.swift['MyApp.Garden']()
garden.bed.case # 'circle', for an enum
```

`py()` gives a `dict` for a struct, the name of the case for an enum, and what Objective-C has for the rest: a `list` for an `Array`, a `datetime` for a `Date`, `bytes` for `Data`.

What a call returns is your own copy, as in Swift: Hilda holds its bytes, and changing it changes nothing in the program. A struct that lives in the program is different. Changing it changes the program:

```
garden.spot.x = 5.0     # a struct stored in an object

point = p.swift.value_at(0x104b60378, '5MyApp5PointV')
point.x = 5.0
```

`repr` tells the two apart: `<SwiftValue MyApp.Point held>` and `<SwiftValue MyApp.Point at 0x104b60378>`.

## Looking at a type

```
>>> p.swift['MyApp.Shape'].show()
enum MyApp.Shape {  // size 17, stride 24, alignment 8
    case circle(Swift.Double)
    case rect((Swift.Int, Swift.Int))
    case none
}
```

The pieces are there one by one: `type_kind`, `fields`, `cases`, `protocols`, `superclass`, `functions` and `vtable`.

The types, their stored properties, enum cases, protocols and vtables come from what the compiler records for the runtime, so they survive stripping. Function names come from the symbol table and do not. In a stripped binary `vtable` still has the address of each method of a class, to call with `p.swift_call`.

## Breakpoints

A function has a `symbol`, which is a `Symbol` like any other:

```
p.swift['MyApp.Counter.greet'].symbol.bp()
p.cont()

# Stopped at the start of the method, on arm64: self is in x20
counter = p.registers.x20.swift_symbol
```

[The calling convention](https://doronz88.github.io/hilda/latest/swift-abi/calling-convention/index.md) says where everything else is.

`monitor` logs each call without stopping, and a breakpoint takes a condition, as for any other [symbol](https://doronz88.github.io/hilda/latest/hilda-symbols/index.md):

```
add = p.swift['MyApp.addInts'].symbol
add.monitor(regs={'x0': 'x', 'x1': 'x'}, retval='x')

# A format can be a function: here it shows self as a Swift object
greet = p.swift['MyApp.Counter.greet'].symbol
greet.monitor(regs={'x20': lambda hilda, value: value.swift_symbol.count})

add.bp(condition='$x0 == 10')
```

```
🚨 #2 0x1049591f0 MyApp`MyApp.addInts(Swift.Int, Swift.Int) -> Swift.Int - Thread #1:0x4c736c
regs:
    x0 = 0x2
    x1 = 0x1
returned: 0x3
🚨 #3 0x1049595f8 MyApp`MyApp.Counter.greet(Swift.String) -> Swift.String - Thread #1:0x4c736c
regs:
    x20 = 3
```

A condition and the expressions of a monitor are C, also in a Swift function: they name registers, such as `$x0`, and not the variables of the function.

## Calling with an explicit convention

`p.swift_call` does not read a signature. You say how each value is passed, with the types of `hilda.swift`. It is the way to call a function that has no symbol, or one whose signature Hilda cannot handle:

```
from hilda import swift

# func addInts(_: Int, _: Int) -> Int
p.swift_call('$s5MyApp7addIntsyS2i_SitF', 3, 4, ret=swift.Int)

# Counter.greet(_: String) -> String: self is the context
p.symbols['$s5MyApp7CounterC5greetyS2SF'].swift_call('me', context=counter, ret=swift.String)

# func scale(_: Point, by: Double) -> Point, where Point is two Doubles
point = swift.Tuple(swift.Double, swift.Double)
p.swift_call('$s5MyApp5scale_2byAA5PointVAE_SdtF', (1.5, 2.0), 2.0, ret=point)

# func describe<T>(_: T) -> String: the value by address, then the metadata of T
p.swift_call('$s5MyApp8describeySSxlF', swift.Indirect(swift.Int)(77), p.swift.metadata('Si'), ret=swift.String)
```

Arguments go in the order of the lowered signature: the declared parameters, then type metadata and witness tables. `context` is the context register and `throws=True` reads the error register. [The Swift ABI pages](https://doronz88.github.io/hilda/latest/swift-abi/index.md) explain what goes where.

## Limitations

- `async` functions, functions with typed `throws`, and members of protocols cannot be called by name. What a protocol extension adds to a type, such as `isEmpty` of an `Array`, is not found among its members.
- A member is looked for in the image of its type, in the program and in `p.swift.extension_images`. A function that is not a member of a type is looked for in the program, and in its module when the name has one.
- Whether a framework struct is passed in registers or by address is read from the SDK. For a library without an interface file Hilda guesses, and a wrong guess crashes the call. Correct it with `p.swift.resilience.fixed.add('MyKit.Point')` or `p.swift.resilience.resilient.add('MyKit.Options')`.
- A call that crashes leaves the thread inside it. Set `cfg.evaluation_unwind_on_error = True` before calling into a process you want to keep.
- Hilda caches what it reads about types and images. After the process loads a new image, call `p.swift.reload()`.

[The ABI overview](https://doronz88.github.io/hilda/latest/swift-abi/#what-is-not-supported) has the full list.
