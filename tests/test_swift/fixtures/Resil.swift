// A library built with library evolution: its public types are resilient unless they are @frozen,
// so they are passed by address and laid out at run time.
public struct ResPoint {
    public var x: Int
    public var y: Int
    public init(x: Int, y: Int) { self.x = x; self.y = y }
    public func sum() -> Int { return x + y }
    public mutating func bump() { x += 1; y += 1 }
    public mutating func bumpOrThrow() throws { bump(); throw ResError() }
    public static func origin() -> ResPoint { return ResPoint(x: 0, y: 0) }
}
@frozen public struct FrozenPoint {
    public var x: Int
    public var y: Int
    public init(x: Int, y: Int) { self.x = x; self.y = y }
    public func sum() -> Int { return x + y }
}
public enum ResEnum { case a, b(Int), c(String) }
open class ResBase {
    public var value: Int
    public init(value: Int) { self.value = value }
    open func describe() -> String { return "ResBase(\(value))" }
    public func twice() -> Int { return value * 2 }
}
public final class ResDerived: ResBase {
    public override func describe() -> String { return "ResDerived(\(value))" }
}
public protocol Shape { func area() -> Double; var name: String { get } }
public struct Square: Shape {
    public var side: Double
    public init(side: Double) { self.side = side }
    public func area() -> Double { return side * side }
    public var name: String { return "square" }
}
public func takeRes(_ p: ResPoint) -> Int { return p.x * 100 + p.y }
public func takeFrozen(_ p: FrozenPoint) -> Int { return p.x * 100 + p.y }
public func makeRes(_ a: Int) -> ResPoint { return ResPoint(x: a, y: a + 1) }
public func shapeArea(_ s: any Shape) -> Double { return s.area() }
public func genericArea<S: Shape>(_ s: S) -> Double { return s.area() * 2 }
public func makeDerived(_ v: Int) -> ResBase { return ResDerived(value: v) }
extension Shape { public func doubledArea() -> Double { return area() * 2 } }
public struct ResHolder {
    public var base: ResBase
    public var label: String
    public func value() -> Int { return base.value }
}
public func makeHolder(_ v: Int) -> ResHolder { return ResHolder(base: ResBase(value: v), label: "a label long enough to be allocated") }
public struct ResError: Error { public init() {} }
public func makeResOrThrow(_ a: Int) throws -> ResPoint { if a < 0 { throw ResError() }; return ResPoint(x: a, y: a) }
