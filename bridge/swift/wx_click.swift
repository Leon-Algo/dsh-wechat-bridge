import CoreGraphics
import Foundation

// wx_click <x> <y> —— 屏幕点坐标合成左键点击（move→down→up）。
// 用途：Mac 桥在裸 python3（无 pyobjc）下的点击兜底，让多会话调度/自动开窗开箱可用。
// 坐标是全局屏幕点（points），与 CGEvent 同一坐标系。
let args = CommandLine.arguments
guard args.count >= 3,
      let x = Double(args[1]), let y = Double(args[2]) else {
    print("usage: wx_click <x> <y>"); exit(2)
}
let point = CGPoint(x: x, y: y)
let events: [CGEventType] = [.mouseMoved, .leftMouseDown, .leftMouseUp]
for type in events {
    guard let ev = CGEvent(mouseEventSource: nil, mouseType: type,
                           mouseCursorPosition: point, mouseButton: .left) else {
        print("ERR_EVENT"); exit(1)
    }
    ev.post(tap: .cghidEventTap)
    usleep(50_000)  // 50ms：与 pyobjc 版节奏一致
}
print("ok")
