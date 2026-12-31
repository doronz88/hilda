// The program the Swift tests debug: one declaration for each shape of signature the calling convention
// treats differently. It prints "ready" and then calls sleep() forever, where the tests stop it.
import Foundation
import Resil

public struct Point { public var x: Double; public var y: Double
    public func length2() -> Double { return x * x + y * y }
    public mutating func move(dx: Double) { x += dx }
    public mutating func moveOrThrow(dx: Double) throws { x += dx; if dx < 0 { throw MyError.worse } }
    public static func unit() -> Point { return Point(x: 1, y: 1) }
}
public struct Pair { public var a: Int; public var b: Int
    public func total(plus n: Int) -> Int { return a + b + n }
}
public struct Named { public var name: String; public var id: Int
    public func label() -> String { return "\(name)#\(id)" }
}
public struct Big { public var a: Int; public var b: Int; public var c: Int; public var d: Int; public var e: Int
    public func total() -> Int { return a + b + c + d + e }
}
public struct Mixed { public var flag: Bool; public var small: Int8; public var value: Double; public var count: Int32 }
public enum MyError: Error { case bad(Int); case worse }
public enum Color: UInt8 { case red, green, blue }
public enum Shape2 { case circle(Double); case rect(Int, Int); case none }
public struct Box<T> { public var value: T
    public func get() -> T { return value }
    public func describe() -> String { return "Box(\(value))" }
}

public class Counter {
    public var count: Int = 7
    public var name: String = "counter"
    public var opt: Int? = nil
    public init() {}
    public init(start: Int, name: String) { self.count = start; self.name = name }
    public func add(_ n: Int) -> Int { count += n; return count }
    public func greet(_ who: String) -> String { return "hello \(who) from \(name), count=\(count)" }
    public func mayThrow(_ n: Int) throws -> Int { if n < 0 { throw MyError.bad(n) }; return n * 2 }
    public func point(_ s: Double) -> Point { return Point(x: s, y: Double(count)) }
    public func apply(_ f: (Int) -> Int) -> Int { return f(count) }
    public static func make(_ n: Int) -> Counter { return Counter(start: n, name: "made") }
    public class func kind() -> String { return "Counter" }
    public class func typeName() -> String { return "\(self)" }
    public static var limit = 10
    @objc dynamic public func objcVisible(_ s: String) -> String { return "objc:" + s }
}
public final class SubCounter: Counter {
    public override func add(_ n: Int) -> Int { count += 2 * n; return count }
}
public class ObjCBacked: NSObject {
    public var tag: Int = 42
    public var title: String = "objc-backed"
    public func swiftOnly(_ n: Int) -> Int { return tag + n }
    @objc public func visible() -> NSString { return "visible" }
}
public actor Bank { public var balance: Int = 10
    public func deposit(_ n: Int) -> Int { balance += n; return balance } }

@inline(never) public func addInts(_ a: Int, _ b: Int) -> Int { return a + b }
@inline(never) public func makeGreeting(_ s: String) -> String { return "hi, " + s + "! this is a long native string" }
@inline(never) public func scale(_ p: Point, by f: Double) -> Point { return Point(x: p.x * f, y: p.y * f) }
@inline(never) public func makeBig(_ n: Int) -> Big { return Big(a: n, b: n + 1, c: n + 2, d: n + 3, e: n + 4) }
@inline(never) public func takeBig(_ b: Big, _ k: Int) -> Int { return b.total() * k }
@inline(never) public func tuple4(_ n: Int) -> (Int, Double, Int, Double) { return (n, 1.5, n + 1, 2.5) }
@inline(never) public func describe<T>(_ v: T) -> String { return "value=\(v) type=\(T.self)" }
@inline(never) public func identity<T>(_ v: T) -> T { return v }
@inline(never) public func hashOf<T: Hashable>(_ v: T, _ w: T) -> Bool { return v == w }
@inline(never) public func sumArray(_ a: [Int]) -> Int { return a.reduce(0, +) }
@inline(never) public func makeArray(_ n: Int) -> [Int] { return Array(0..<n) }
@inline(never) public func makeDict() -> [String: Int] { return ["one": 1, "two": 2] }
@inline(never) public func optInt(_ v: Int?) -> Int? { return v.map { $0 + 1 } }
@inline(never) public func flip(_ b: Bool) -> Bool { return !b }
@inline(never) public func mixed(_ m: Mixed) -> Mixed { return Mixed(flag: !m.flag, small: m.small + 1, value: m.value * 2, count: m.count + 1) }
@inline(never) public func anyDesc(_ a: Any) -> String { return "any:\(a)" }
@inline(never) public func bumpInout(_ v: inout Int) { v += 5 }
@inline(never) public func growPoint(_ p: inout Point) { p.x += 1 }
@inline(never) public func colorName(_ c: Color) -> String { return "\(c)" }
@inline(never) public func shapeDesc(_ s: Shape2) -> String { return "\(s)" }
@inline(never) public func floats(_ a: Float, _ b: Double, _ c: Int32) -> Double { return Double(a) + b + Double(c) }
@inline(never) public func throwing(_ n: Int) throws -> String { if n == 0 { throw MyError.worse }; return "ok \(n)" }
@inline(never) public func typeName(_ t: Any.Type) -> String { return "\(t)" }
@inline(never) public func asyncAdd(_ a: Int, _ b: Int) async -> Int { return a + b }
@inline(never) public func manyArgs(_ a: Int, _ b: Int, _ c: Int, _ d: Int, _ e: Int, _ f: Int, _ g: Int, _ h: Int, _ i: Int, _ j: Int) -> Int { return a + 2*b + 3*c + 4*d + 5*e + 6*f + 7*g + 8*h + 9*i + 10*j }

public enum SmallError: Error { case code(Int) }
@inline(never) public func typedThrow(_ n: Int) throws(SmallError) -> Int { if n < 0 { throw .code(n) }; return n + 1 }
@inline(never) public func optDouble(_ v: Double?) -> Double? { return v.map { $0 * 2 } }
@inline(never) public func makeAdder(_ n: Int) -> (Int) -> Int { return { $0 + n } }
@inline(never) public func applyTwice(_ f: (Int) -> Int, _ v: Int) -> Int { return f(f(v)) }
@inline(never) public func twoGenerics<T, U>(_ a: T, _ b: U) -> (T, U) { return (a, b) }
@inline(never) public func genericPlusInt<T>(_ a: T) -> (T, Int) { return (a, 7) }
@inline(never) public func joinStrings(_ a: [String], _ d: [String: Int]) -> String { return a.joined(separator: ",") + ":" + String(d.count) }
public struct Nested { public var flag: Int8; public var inner: Inner; public var tail: Int8
    public struct Inner { public var small: Int8; public var big: Int64 } }
@inline(never) public func nested(_ n: Nested) -> Nested { return Nested(flag: n.flag + 1, inner: Nested.Inner(small: n.inner.small + 1, big: n.inner.big + 1), tail: n.tail + 1) }

public final class Owner { public var child: Counter; public init(child: Counter) { self.child = child } }

// Overloads that only the type of the argument, or its label, tells apart.
public func pick(_ a: Int) -> String { "Int \(a)" }
public func pick(_ a: Double) -> String { "Double \(a)" }
public func pick(_ a: String) -> String { "String \(a)" }
public func pick(_ a: Bool) -> String { "Bool \(a)" }
public func pick(_ a: Point) -> String { "Point \(a.x) \(a.y)" }
public func pick(_ a: Counter) -> String { "Counter \(a.count)" }
public func pick(_ a: [Int]) -> String { "[Int] \(a)" }
public func pick(_ a: Int32?) -> String { "Int32? \(String(describing: a))" }
public func pick(named a: String) -> String { "named \(a)" }
public func byLabel(path a: String) -> String { "path \(a)" }
public func byLabel(name a: String) -> String { "name \(a)" }
public func byLabel(count a: Int) -> String { "count \(a)" }

// Labels with names that Python or Hilda has a use for.
public final class Options {
    public init() {}
    public func take(mutating: Bool, generics: Int) -> String { "mutating=\(mutating) generics=\(generics)" }
    public func labelled(self value: Int) -> String { "self=\(value)" }
}
public struct Tally { public var total: Int
    public mutating func add(mutating amount: Int) { total += amount } }
public var globalTally = Tally(total: 1)

// Methods that change the value they are called on, and methods of the same types that do not.
public struct Segment { public var start: Point; public var end: Point
    public func width() -> Double { end.x - start.x } }
public func makeSegment() -> Segment { Segment(start: Point(x: 0, y: 0), end: Point(x: 3, y: 4)) }
public enum Light { case off; case on(Int)
    public mutating func toggle() { if case .on = self { self = .off } else { self = .on(1) } }
    public func level() -> Int { if case .on(let level) = self { return level }; return 0 } }
public func makeLight(_ level: Int) -> Light { level == 0 ? .off : .on(level) }
// More bytes than Hilda spells out in the expression of a call.
public struct Row { public var a = 0, b = 0, c = 0, d = 0, e = 0, f = 0, g = 0, h = 0 }
public struct Grid { public var r0 = Row(), r1 = Row(), r2 = Row(), r3 = Row(), r4 = Row(), r5 = Row(), r6 = Row(), r7 = Row(), r8 = Row()
    public mutating func fill(_ n: Int) { r0.a = n; r8.h = n }
    public mutating func fillOrThrow(_ n: Int) throws { fill(n); throw MyError.worse }
    public func corners() -> Int { r0.a + r8.h } }
public func makeGrid() -> Grid { Grid() }
public func fillGrid(_ grid: inout Grid, _ n: Int) { grid.fill(n) }

// Static properties of a struct, one of them without a setter.
public struct Settings { public static var volume = 3
    public static var title: String { "settings" } }

// A generic method, and methods that only the type of the argument tells apart.
public final class Labeler { public var prefix: String
    public init(prefix: String) { self.prefix = prefix }
    public func label<T>(_ value: T) -> String { "\(prefix):\(value) as \(T.self)" }
    public func pick(_ a: Int) -> String { "\(prefix) Int \(a)" }
    public func pick(_ a: String) -> String { "\(prefix) String \(a)" }
}

// Members that have the names of attributes of Hilda's wrappers.
public final class Clash { public var name = "swift name"; public var id = 7; public var fields = 11; public var plain = 1
    public init() {}
    public func show() -> String { "swift show" }
    public static var name: String { "static name" }
}

// Objects that come back as an optional, as a protocol type, in a collection.
public protocol Animal: AnyObject { func speak() -> String }
public final class Dog: Animal { public var tag: Int
    public init(_ tag: Int) { self.tag = tag }
    public func speak() -> String { "woof \(tag)" } }
public final class Kennel {
    public var stored: Dog? = Dog(7)
    public var empty: Dog? = nil
    public var animal: any Animal = Dog(8)
    public init() {}
    public func dog() -> Dog { Dog(1) }
    public func maybeDog(_ yes: Bool) -> Dog? { yes ? Dog(2) : nil }
    public func someAnimal() -> any Animal { Dog(3) }
    public func anyObject() -> AnyObject { Dog(4) }
    public func nsString() -> NSString { "an objective-c string that is not tagged" }
    public func dogs() -> [Dog] { [Dog(5), Dog(6)] }
    public func named() -> [String: Dog] { ["a": Dog(9)] }
    public func hear(_ animal: any Animal) -> String { animal.speak() }
    public func tagOf(_ object: AnyObject) -> Int { (object as? Dog)?.tag ?? -1 }
}

// Values that are not objects: what a call returns of them, and where they are stored.
public func makeShape(_ n: Int) -> Shape2 { n == 0 ? .none : n == 1 ? .circle(1.5) : .rect(n, n) }
public func makeColor(_ n: UInt8) -> Color { Color(rawValue: n) ?? .red }
public func maybePoint(_ yes: Bool) -> Point? { yes ? Point(x: 1, y: 2) : nil }
public func countAndPoint() -> (Int, Point) { (3, Point(x: 4, y: 5)) }
public func makeNamed(_ id: Int) -> Named { Named(name: "a name long enough to be allocated \(id)", id: id) }
public struct Contact { public var address: String; public var value: Int; public var description: String
    public func summary() -> String { "\(address)/\(value)/\(description)" } }
public func makeContact() -> Contact { Contact(address: "1 Main St", value: 5, description: "a contact") }
// A struct that refers to an object, and a class whose stored properties have no setter.
public struct Leash { public var dog: Dog; public var length: Int }
public func makeLeash(_ dog: Dog, _ length: Int) -> Leash { Leash(dog: dog, length: length) }
public final class Collar { public let dog: Dog; public let size: Int
    public init(dog: Dog, size: Int) { self.dog = dog; self.size = size } }
public struct Watcher { public weak var target: Counter?; public var id: Int }
public func makeWatcher(_ counter: Counter, _ id: Int) -> Watcher { Watcher(target: counter, id: id) }
public final class Garden { public var spot = Point(x: 1, y: 2); public var keeper = Named(name: "the keeper of the garden", id: 1)
    public init() {}
    public func spotX() -> Double { spot.x }
    public func keeperName() -> String { keeper.name } }

public var globalCounter = Counter()
public var globalString = "a global swift string that is long enough"
public let globalSmall = "tiny"
public var globalSub: Counter = SubCounter()
public var globalObjC = ObjCBacked()
public var globalRes = makeDerived(5)
public var globalPoint = Point(x: 3, y: 4)
public var globalBox = Box(value: 99)
public var globalArray = [10, 20, 30]
public var globalDict = ["k": "v"]
public var globalOpt: String? = "some"
public var globalAny: Any = Pair(a: 1, b: 2)
public var globalShape: any Shape = Square(side: 3)

print(addInts(1, 2), makeGreeting("x"), scale(globalPoint, by: 2), makeBig(1), takeBig(makeBig(1), 2), tuple4(1), describe(3), identity(4), hashOf(1, 1),
      sumArray(makeArray(3)), makeDict(), optInt(1) as Any, flip(true), mixed(Mixed(flag: true, small: 1, value: 1, count: 1)), anyDesc(globalAny),
      colorName(.green), shapeDesc(.rect(1, 2)), floats(1, 2, 3), (try? throwing(1)) as Any, typeName(Int.self), manyArgs(1,2,3,4,5,6,7,8,9,10))
var tmp = 1; bumpInout(&tmp)
print((try? typedThrow(1)) as Any, optDouble(1) as Any, applyTwice(makeAdder(1), 1), twoGenerics(1, "a"), genericPlusInt(1), joinStrings(["a"], ["b": 1]),
      nested(Nested(flag: 1, inner: Nested.Inner(small: 1, big: 1), tail: 1)), globalShape.doubledArea())
print(globalCounter.add(1), globalCounter.greet("me"), (try? globalCounter.mayThrow(1)) as Any, globalCounter.point(1), globalCounter.apply { $0 + 1 }, Counter.make(3).count, Counter.kind(),
      globalSub.add(1), globalObjC.swiftOnly(1), globalObjC.visible(), globalCounter.objcVisible("x"), globalRes.describe(), globalRes.twice(), globalBox.get(), globalBox.describe(),
      Point.unit().length2(), Pair(a: 1, b: 2).total(plus: 3), Named(name: "n", id: 1).label(), globalOpt as Any, globalShape.area(), globalArray, globalDict, globalString, globalSmall)
print(takeRes(makeRes(1)), takeFrozen(FrozenPoint(x: 1, y: 2)), shapeArea(globalShape), genericArea(Square(side: 2)), ResPoint.origin().sum(), ResEnum.b(3))
var rp = makeRes(1); rp.bump(); globalPoint.move(dx: 1)
print(makeHolder(1).value(), Owner(child: globalCounter).child.count)
Task { let b = Bank(); print(await b.deposit(5), await asyncAdd(1, 2)) }
print("ready")
// What the program calls once a second while it waits, for a breakpoint to stop at.
@inline(never) public func tick(_ n: Int) -> Int { return n + 1 }
var ticks = 0
while true { sleep(1); ticks = tick(ticks) }
