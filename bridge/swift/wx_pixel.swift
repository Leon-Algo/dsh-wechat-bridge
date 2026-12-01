import AppKit
import Foundation

// wx_pixel <png> x y [w h]        -> 输出区域平均色 "r,g,b"（像素坐标）
// wx_pixel <png> grid x0 y0 x1 y1 step -> 网格取色（一次进程调用），非背景像素输出 "x,y:r,g,b"
let args = CommandLine.arguments
if args.count < 4 {
    print("usage: wx_pixel <png> x y [w h] | wx_pixel <png> grid x0 y0 x1 y1 step"); exit(2)
}
let gridMode = args[2] == "grid"
var x = 0
var y = 0
if !gridMode {
    guard let gx = Int(args[2]), let gy = Int(args[3]) else {
        print("usage: wx_pixel <png> x y [w h]"); exit(2)
    }
    x = gx
    y = gy
}
let w = args.count >= 6 ? (Int(args[4]) ?? 8) : 8
let h = args.count >= 6 ? (Int(args[5]) ?? 8) : 8
guard let img = NSImage(contentsOfFile: args[1]),
      let tiff = img.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff) else {
    print("ERR_LOAD"); exit(1)
}
if gridMode {
    guard args.count >= 8, let x0 = Int(args[3]), let y0 = Int(args[4]),
          let x1 = Int(args[5]), let y1 = Int(args[6]),
          let step = Int(args[7]) else {
        print("usage: wx_pixel <png> grid x0 y0 x1 y1 step"); exit(2)
    }
    var out = ""
    var gx = max(0, x0)
    while gx < x1 {
        var gy = max(0, y0)
        while gy < y1 {
            if gx < rep.pixelsWide, gy < rep.pixelsHigh, let c = rep.colorAt(x: gx, y: gy) {
                let r = Int(c.redComponent * 255), g = Int(c.greenComponent * 255), b = Int(c.blueComponent * 255)
                // 背景：深色模式 (~30,30,31) / 浅色模式 (高灰 r≈g≈b)。内容（气泡/图片）才输出
                let isBg = (abs(r-30) <= 14 && abs(g-30) <= 14 && abs(b-31) <= 14)
                        || (abs(r-g) <= 10 && abs(g-b) <= 10 && r >= 222)
                if !isBg { out += "\(gx),\(gy):\(r),\(g),\(b)\n" }
            }
            gy += step
        }
        gx += step
    }
    print(out, terminator: "")
    exit(0)
}
var r = 0, g = 0, b = 0, n = 0
for py in y..<(y + h) {
    for px in x..<(x + w) {
        guard px >= 0, py >= 0, px < rep.pixelsWide, py < rep.pixelsHigh else { continue }
        guard let c = rep.colorAt(x: px, y: py) else { continue }
        r += Int(c.redComponent * 255)
        g += Int(c.greenComponent * 255)
        b += Int(c.blueComponent * 255)
        n += 1
    }
}
if n == 0 { print("ERR_RANGE"); exit(1) }
print("\(r / n),\(g / n),\(b / n)")
