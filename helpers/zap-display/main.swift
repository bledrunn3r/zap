// zap-display: read or change the macOS display mode of one external display.
//
// The display is identified by its EDID vendor / model / serial numbers (the
// same numbers `m1ddc display list detailed` prints), never by position.
//
//   zap-display get  <vendor> <model> <serial>
//   zap-display set  <vendor> <model> <serial> <WIDTHxHEIGHT> [refreshHz]
//   zap-display list <vendor> <model> <serial>
//
// Output: one JSON object on stdout. Exit codes: 0 ok, 2 usage, 3 display not
// found, 4 no matching mode, 5 configuration failed.
// Only modes macOS already offers are used (no custom resolutions are created).
// For `set`, a non-HiDPI mode (pixels == points) is preferred.

import CoreGraphics
import Foundation

func emit(_ obj: [String: Any], code: Int32 = 0) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
    exit(code)
}

func fail(_ code: Int32, _ message: String) -> Never {
    emit(["ok": false, "error": message], code: code)
}

func describe(_ m: CGDisplayMode) -> [String: Any] {
    [
        "width": m.width, "height": m.height,
        "pixel_width": m.pixelWidth, "pixel_height": m.pixelHeight,
        "refresh_hz": Int(m.refreshRate.rounded()),
    ]
}

let args = CommandLine.arguments
guard args.count >= 5, let vendor = UInt32(args[2]), let model = UInt32(args[3]),
      let serial = UInt32(args[4]) else {
    fail(2, "usage: zap-display get|list|set <vendor> <model> <serial> [WxH] [hz]")
}
let command = args[1]

var ids = [CGDirectDisplayID](repeating: 0, count: 32)
var count: UInt32 = 0
CGGetOnlineDisplayList(32, &ids, &count)
let matches = ids.prefix(Int(count)).filter {
    CGDisplayVendorNumber($0) == vendor && CGDisplayModelNumber($0) == model
        && CGDisplaySerialNumber($0) == serial
}
guard matches.count == 1, let display = matches.first else {
    fail(3, matches.isEmpty ? "display not found" : "several displays match")
}
guard let current = CGDisplayCopyDisplayMode(display) else { fail(3, "no current mode") }

let options = [kCGDisplayShowDuplicateLowResolutionModes: kCFBooleanTrue] as CFDictionary
let modes = (CGDisplayCopyAllDisplayModes(display, options) as? [CGDisplayMode]) ?? []

switch command {
case "get":
    emit(["ok": true, "display_id": display, "current": describe(current)])
case "list":
    let usable = modes.filter { $0.isUsableForDesktopGUI() }.map(describe)
    emit(["ok": true, "display_id": display, "current": describe(current), "modes": usable])
case "set":
    guard args.count >= 6 else { fail(2, "set needs WIDTHxHEIGHT") }
    let parts = args[5].lowercased().split(separator: "x").compactMap { Int($0) }
    guard parts.count == 2 else { fail(2, "resolution must look like 1920x1080") }
    let wantHz = args.count >= 7 ? Int(args[6]) : nil
    let candidates = modes.filter {
        $0.isUsableForDesktopGUI() && $0.width == parts[0] && $0.height == parts[1]
            && (wantHz == nil || Int($0.refreshRate.rounded()) == wantHz!)
    }.sorted { a, b in
        // Prefer non-HiDPI (pixels == points), then the highest refresh rate.
        let aNative = a.pixelWidth == a.width, bNative = b.pixelWidth == b.width
        if aNative != bNative { return aNative }
        return a.refreshRate > b.refreshRate
    }
    guard let mode = candidates.first else { fail(4, "no matching mode offered by macOS") }
    if mode.width == current.width && mode.height == current.height
        && mode.pixelWidth == current.pixelWidth
        && Int(mode.refreshRate.rounded()) == Int(current.refreshRate.rounded()) {
        emit(["ok": true, "changed": false, "display_id": display, "current": describe(current)])
    }
    var config: CGDisplayConfigRef?
    guard CGBeginDisplayConfiguration(&config) == .success else { fail(5, "begin failed") }
    guard CGConfigureDisplayWithDisplayMode(config, display, mode, nil) == .success else {
        CGCancelDisplayConfiguration(config)
        fail(5, "configure failed")
    }
    guard CGCompleteDisplayConfiguration(config, .permanently) == .success else {
        fail(5, "complete failed")
    }
    let now = CGDisplayCopyDisplayMode(display).map(describe) ?? [:]
    emit(["ok": true, "changed": true, "display_id": display, "previous": describe(current),
          "current": now])
default:
    fail(2, "unknown command \(command)")
}
