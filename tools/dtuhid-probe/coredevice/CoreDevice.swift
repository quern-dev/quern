// Declarations only: a stub `CoreDevice` Swift module whose symbols mangle to
// the names CoreDevice.framework exports on Xcode 27 (measured against
// CoreDevice 651.32, Xcode 27.2). Compiled with -emit-module and never linked;
// the probe links the real framework, weak.
//
// SPIKE CODE (#249). The technique and these declarations are adapted from
// simcap's coredevice/CoreDevice.swift in loupe (https://github.com/bmcreations/loupe,
// commit 7b8ae43), Copyright 2026 Brandon McAnsh, Apache License 2.0. Modified:
// cut down to the HID capabilities the probe uses.
//
// Every declaration here is a promise about a private ABI. A wrong label,
// type or module attribution does not fail the build; it builds a weak import
// that resolves to nothing at run time.
import Foundation

public enum HIDButtonState: UInt8 { case up, down }

public protocol DeviceCapabilityProtocol {}

public protocol DeviceCapability {
  associatedtype ProtocolType
  associatedtype ImplType
}

public struct HIDDeviceCapability: DeviceCapability {
  public typealias ProtocolType = Any
  public typealias ImplType = Any
}

public struct CapabilityStaticMember<A> {}

// Buttons: consumer page 0x0C, 0x40 Menu (Home), 0x30 Power (lock).
public protocol HIDButton: DeviceCapabilityProtocol {
  func sendCustomButton(usagePage: Int, usageCode: Int, state: HIDButtonState) throws
  func sendBarrier()
}
public struct ButtonHIDCapability: DeviceCapability {
  public typealias ProtocolType = Any
  public typealias ImplType = Any
}
extension CapabilityStaticMember where A == HIDDeviceCapability {
  public static var button: CapabilityStaticMember<ButtonHIDCapability> { fatalError() }
}

// Keyboard. The usage-code type is defined in CoreDeviceUtilities but mangled
// under CoreDevice, so it is declared here and that framework is linked too.
public struct HIDKeyboardUsageCode {
  public init(rawValue: UInt16) { fatalError() }
}
public protocol HIDKeyboard: DeviceCapabilityProtocol {
  func send(key: HIDKeyboardUsageCode, state: HIDButtonState) throws
  func sendBarrier()
}
public struct KeyboardHIDCapability: DeviceCapability {
  public typealias ProtocolType = Any
  public typealias ImplType = Any
}
extension CapabilityStaticMember where A == HIDDeviceCapability {
  public static var keyboard: CapabilityStaticMember<KeyboardHIDCapability> { fatalError() }
}

// The digitizer: one or two contacts per event, normalised 0...1.
public enum DigitizerEventType { case start, position, end }
public enum DigitizerEdge { case none, top, bottom, left, right }
public enum DigitizerTarget {
  case mainScreen, display1, display2, display3, display4, display5, display6, display7, display8, display9, display10
}
public struct DigitizerPoint {
  public init(x: Double, y: Double) { fatalError() }
}
public protocol HIDDigitizer: DeviceCapabilityProtocol {
  func send(pointOne: DigitizerPoint, pointTwo: DigitizerPoint?, eventType: DigitizerEventType,
            edge: DigitizerEdge, target: DigitizerTarget) throws
  func sendBarrier()
}
public struct DigitizerHIDCapability: DeviceCapability {
  public typealias ProtocolType = Any
  public typealias ImplType = Any
}
extension CapabilityStaticMember where A == HIDDeviceCapability {
  public static var digitizer: CapabilityStaticMember<DigitizerHIDCapability> { fatalError() }
}

open class RemoteDevice {
  open var deviceIdentifier: UUID { get { fatalError() } set {} }
  open func getImplementation<A: DeviceCapability>(for: CapabilityStaticMember<A>) async throws -> A.ProtocolType { fatalError() }
}

public protocol CoreDeviceServiceConnection {}
public struct CoreDeviceService {
  public static var sharedConnection: any CoreDeviceServiceConnection { fatalError() }
}
public enum DeviceVisibilityClass: String, Hashable, CaseIterable {
  case `default`, simulators, devicesBeingProvisioned, wirelessPairableDevices
}

open class DeviceManager {
  public init(serviceConnection: any CoreDeviceServiceConnection, allowedDeviceVisibilityClasses: Set<DeviceVisibilityClass>) { fatalError() }
  open func awaitFullInitialization() async {}
  public final func allDevices() -> [RemoteDevice] { fatalError() }
  open func waitForPostPluginLoadCheckIn() async {}
}
