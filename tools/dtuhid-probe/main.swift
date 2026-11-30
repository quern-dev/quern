// dtuhid-probe: drive a simulator's touch, buttons and keys through
// CoreDevice's HID capabilities (served by dtuhidd in the guest), the route
// Xcode 27's Device Hub uses. SPIKE CODE for #249, not wired into quern.
//
//   dtuhid-probe <udid> CMD [ARGS] [, CMD [ARGS] ...]
//
//   preflight                   every CoreDevice symbol this binary imports resolves
//   open                        (implicit before the first input command)
//   tap X Y                     normalised 0...1, portrait
//   swipe X0 Y0 X1 Y1 MS
//   pinch CX CY FROM TO MS      two contacts on a level line, FROM..TO apart (normalised x)
//   rotate CX CY R DEG MS       two contacts orbiting CX,CY at radius R
//   home | lock
//   key USAGE                   one HID keyboard-page usage, down and up
//   type TEXT                   lowercase a-z, digits and space only
//   sleep MS
//
// Each command prints `ok <name> <ms>` or `err <name> <why>`. The timings are
// the time the call took in this process, not delivery: CoreDevice gives no
// delivery signal (sendBarrier is () -> ()), so effects are checked outside,
// by screenshot or the accessibility tree.
//
// The CoreDevice routing (DeviceManager with .simulators, the generic
// unoptimised getImplementation trampoline, consumer-page buttons) follows
// simcap's hub.swift in loupe (https://github.com/bmcreations/loupe, commit
// 7b8ae43), Copyright 2026 Brandon McAnsh, Apache License 2.0. Rewritten for
// this probe.

import CoreDevice
import Foundation

let coreDevicePath = "/Library/Developer/PrivateFrameworks/CoreDevice.framework/CoreDevice"
let utilitiesPath = "/Library/Developer/PrivateFrameworks/CoreDeviceUtilities.framework/CoreDeviceUtilities"

func now() -> Double { Double(DispatchTime.now().uptimeNanoseconds) / 1e6 }

struct ProbeError: Error, CustomStringConvertible {
    let description: String
    init(_ s: String) { description = s }
}

// Generic and unoptimised, so A.ProtocolType comes from the real conformance
// at run time rather than from the stub's placeholder `Any`.
@inline(never) @_optimize(none)
func implementation<A: DeviceCapability>(_ d: RemoteDevice, _ m: CapabilityStaticMember<A>) async throws -> Any {
    let impl: A.ProtocolType = try await d.getImplementation(for: m)
    return impl as Any
}

// What a weak import resolving to nothing would do is jump to 0. So before
// touching CoreDevice, every imported CoreDevice symbol is looked up by name.
// `importedSymbols` is generated at build time from `nm -u` of this binary.
func preflight() -> [String] {
    let flags = RTLD_NOW | RTLD_GLOBAL
    guard dlopen(coreDevicePath, flags) != nil else { return ["dlopen CoreDevice: \(String(cString: dlerror()))"] }
    _ = dlopen(utilitiesPath, flags)
    let any = UnsafeMutableRawPointer(bitPattern: -2)
    return importedSymbols.filter { dlsym(any, String($0.dropFirst())) == nil }
}

final class Hub {
    let button: (any HIDButton)?
    let keyboard: (any HIDKeyboard)?
    let digitizer: any HIDDigitizer
    init(button: (any HIDButton)?, keyboard: (any HIDKeyboard)?, digitizer: any HIDDigitizer) {
        self.button = button; self.keyboard = keyboard; self.digitizer = digitizer
    }

    static func open(udid: String, timeout: Double = 10) throws -> Hub {
        guard let want = UUID(uuidString: udid) else { throw ProbeError("bad udid") }
        var result: Result<Hub, ProbeError> = .failure(ProbeError("CoreDevice: no answer in \(timeout)s"))
        let done = DispatchSemaphore(value: 0)
        Task.detached {
            defer { done.signal() }
            let t0 = now()
            let mgr = DeviceManager(serviceConnection: CoreDeviceService.sharedConnection,
                                    allowedDeviceVisibilityClasses: [.default, .simulators])
            await mgr.waitForPostPluginLoadCheckIn()
            await mgr.awaitFullInitialization()
            let all = mgr.allDevices()
            let t1 = now()
            guard let dev = all.first(where: { $0.deviceIdentifier == want }) else {
                result = .failure(ProbeError("CoreDevice lists \(all.count) devices, not \(udid)"))
                return
            }
            do {
                guard let dig = try await implementation(dev, CapabilityStaticMember<HIDDeviceCapability>.digitizer) as? any HIDDigitizer
                else { result = .failure(ProbeError("digitizer is not HIDDigitizer")); return }
                let b = try? await implementation(dev, CapabilityStaticMember<HIDDeviceCapability>.button)
                let k = try? await implementation(dev, CapabilityStaticMember<HIDDeviceCapability>.keyboard)
                fputs(String(format: "[probe] discovery %.0fms (%d devices), capabilities %.0fms\n",
                             t1 - t0, all.count, now() - t1), stderr)
                result = .success(Hub(button: b as? any HIDButton, keyboard: k as? any HIDKeyboard, digitizer: dig))
            } catch {
                result = .failure(ProbeError("CoreDevice: \(error)"))
            }
        }
        _ = done.wait(timeout: .now() + timeout)
        return try result.get()
    }

    func touch(_ type: DigitizerEventType, _ a: (Double, Double), _ b: (Double, Double)? = nil) throws {
        try digitizer.send(pointOne: DigitizerPoint(x: a.0, y: a.1),
                           pointTwo: b.map { DigitizerPoint(x: $0.0, y: $0.1) },
                           eventType: type, edge: .none, target: .mainScreen)
        if type != .position { digitizer.sendBarrier() }
    }

    func press(_ code: Int) throws {
        guard let button else { throw ProbeError("no hid.button") }
        try button.sendCustomButton(usagePage: 0x0C, usageCode: code, state: .down)
        usleep(80_000)
        try button.sendCustomButton(usagePage: 0x0C, usageCode: code, state: .up)
        button.sendBarrier()
    }

    func key(_ usage: UInt16) throws {
        guard let keyboard else { throw ProbeError("no hid.keyboard") }
        try keyboard.send(key: HIDKeyboardUsageCode(rawValue: usage), state: .down)
        usleep(30_000)
        try keyboard.send(key: HIDKeyboardUsageCode(rawValue: usage), state: .up)
        keyboard.sendBarrier()
    }
}

func usage(for c: Character) -> UInt16? {
    if let a = c.asciiValue {
        if a >= 97 && a <= 122 { return UInt16(a - 97 + 4) }   // a-z
        if a >= 49 && a <= 57 { return UInt16(a - 49 + 30) }  // 1-9
        if a == 48 { return 39 }                              // 0
        if a == 32 { return 44 }                              // space
    }
    return nil
}

let args = Array(CommandLine.arguments.dropFirst())
guard let udid = args.first else {
    fputs("usage: dtuhid-probe <udid> CMD [ARGS] [, CMD ...]\n", stderr)
    exit(2)
}
var commands: [[String]] = [[]]
for a in args.dropFirst() {
    if a == "," { commands.append([]) } else { commands[commands.count - 1].append(a) }
}

var hub: Hub?
func ensureHub() throws -> Hub {
    if let hub { return hub }
    let missing = preflight()
    if !missing.isEmpty { throw ProbeError("CoreDevice symbols missing: \(missing.joined(separator: " "))") }
    let t0 = now()
    let h = try Hub.open(udid: udid)
    print(String(format: "ok open %.1f", now() - t0))
    hub = h
    return h
}

var failed = false
for c in commands where !c.isEmpty {
    let name = c[0]
    func num(_ i: Int) throws -> Double {
        guard i < c.count, let v = Double(c[i]) else { throw ProbeError("argument \(i) is not a number") }
        return v
    }
    do {
        if name == "preflight" {
            let missing = preflight()
            print(missing.isEmpty ? "ok preflight \(importedSymbols.count) symbols"
                                  : "err preflight missing \(missing.count): \(missing.joined(separator: " "))")
            if !missing.isEmpty { failed = true }
            continue
        }
        if name == "sleep" { usleep(useconds_t(try num(1) * 1000)); continue }
        let h = try ensureHub()
        let t0 = now()
        switch name {
        case "open": break
        case "tap":
            let p = (try num(1), try num(2))
            try h.touch(.start, p); usleep(60_000); try h.touch(.end, p)
        case "swipe":
            let (x0, y0, x1, y1, ms) = (try num(1), try num(2), try num(3), try num(4), max(try num(5), 16))
            let steps = max(Int(ms / 16), 1)
            try h.touch(.start, (x0, y0))
            for i in 1...steps {
                usleep(useconds_t(ms * 1000 / Double(steps)))
                let t = Double(i) / Double(steps)
                try h.touch(.position, (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
            }
            try h.touch(.end, (x1, y1))
        case "pinch":
            let (cx, cy, from, to, ms) = (try num(1), try num(2), try num(3) / 2, try num(4) / 2, max(try num(5), 16))
            let steps = max(Int(ms / 16), 1)
            func at(_ r: Double) -> ((Double, Double), (Double, Double)) { ((cx - r, cy), (cx + r, cy)) }
            var p = at(from)
            try h.touch(.start, p.0, p.1)
            for i in 1...steps {
                usleep(useconds_t(ms * 1000 / Double(steps)))
                p = at(from + (to - from) * Double(i) / Double(steps))
                try h.touch(.position, p.0, p.1)
            }
            try h.touch(.end, p.0, p.1)
        case "rotate":
            // Radius is in normalised x; y is scaled by the aspect so the
            // contacts stay a fixed distance apart on a 402x874 screen.
            let (cx, cy, r, deg, ms) = (try num(1), try num(2), try num(3), try num(4), max(try num(5), 16))
            let aspect = 402.0 / 874.0
            let steps = max(Int(ms / 16), 1)
            func at(_ a: Double) -> ((Double, Double), (Double, Double)) {
                let dx = r * cos(a), dy = r * sin(a) * aspect
                return ((cx - dx, cy - dy), (cx + dx, cy + dy))
            }
            var p = at(0)
            try h.touch(.start, p.0, p.1)
            for i in 1...steps {
                usleep(useconds_t(ms * 1000 / Double(steps)))
                p = at(deg * .pi / 180 * Double(i) / Double(steps))
                try h.touch(.position, p.0, p.1)
            }
            try h.touch(.end, p.0, p.1)
        case "home": try h.press(0x40)
        case "lock": try h.press(0x30)
        case "key": try h.key(UInt16(try num(1)))
        case "type":
            for ch in c.dropFirst().joined(separator: " ") {
                guard let u = usage(for: ch) else { throw ProbeError("cannot type \(ch)") }
                try h.key(u)
            }
        default: throw ProbeError("unknown command")
        }
        print(String(format: "ok %@ %.1f", name, now() - t0))
    } catch {
        print("err \(name) \(error)")
        failed = true
    }
    fflush(stdout)
}
exit(failed ? 1 : 0)
