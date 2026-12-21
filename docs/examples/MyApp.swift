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
