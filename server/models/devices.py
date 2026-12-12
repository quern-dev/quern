"""Devices: identity, state, apps, performance, conditions, pool and
resolution, settings, and driver requests.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from server.models.common import env_name_shown
from server.models.crashes import CrashFrame, ImageSymbols


class DeviceType(str, enum.Enum):
    """Type of device."""

    SIMULATOR = "simulator"
    DEVICE = "device"
    ANDROID_EMULATOR = "android_emulator"
    ANDROID_DEVICE = "android_device"


class DeviceState(str, enum.Enum):
    """State of a device."""

    BOOTED = "booted"
    SHUTDOWN = "shutdown"
    BOOTING = "booting"
    UNAUTHORIZED = "unauthorized"


class DeviceInfo(BaseModel):
    """Information about a simulator or device."""

    udid: str
    name: str
    state: DeviceState
    device_type: DeviceType = DeviceType.SIMULATOR
    os_version: str = ""
    runtime: str = ""
    is_available: bool = True
    #: How quern reaches this device. iOS: "usb" or "wifi". Android:
    #: "usb", "emulator" (the local console) or "tcp" (`adb connect`).
    #: Empty for simulators and for devices that are not attached.
    connection_type: str = ""
    #: "native" while this server reaches the phone through the tunnel macOS
    #: keeps to it itself -- a phone on Wi-Fi only, which quern's tunneld
    #: (USB only) has no tunnel to (#781). Empty otherwise -- which is either
    #: tunneld or no tunnel at all; `via` tells them apart.
    tunnel: str = ""
    #: The route quern reaches a physical iPhone by, in the order it uses
    #: them (#826): "tunneld" (quern's own, over USB), "native" (the tunnel
    #: macOS keeps to a phone on Wi-Fi, #781), "none" (no tunnel to it is
    #: known -- tunneld answered with none, or is not running -- and no native
    #: one is held: one opens on first use), or "unknown" (tunneld could not
    #: be asked for another reason, so this says nothing).
    #: `via_note` says why for the last two. Empty for every other device.
    via: str = ""
    via_note: str = ""
    device_family: str = ""  # "iPhone", "iPad", "Apple Watch", "Apple TV", or ""
    #: The hardware model, as Apple names it ("iPhone 15 Pro", "iPad Pro
    #: 11-inch (M4)"), or "" when unknown. A simulator's `name` is only its
    #: default and can be renamed; this is what it is. A physical device's
    #: marketing name, or its product type ("iPhone16,1") when that is all
    #: devicectl gives.
    model: str = ""
    #: An Android emulator's AVD, running or not: a running one is listed by
    #: its serial, so this is how `avd:<name>` still finds it (#582). "" when
    #: unknown, and for every other kind of device.
    avd_name: str = ""
    #: How an Android device comes to trust quern's CA (#582): "automatic" on
    #: a rootable build, which install_proxy_cert can do; "manual" on one that
    #: cannot be rooted (a Google Play image, a phone), where only apps that
    #: trust user certificates can be decrypted, after a person installs it;
    #: "unknown" when quern could not tell. "" for every other device.
    ca_install: str = ""
    # True for simulators; physical devices: True when
    # reachable (tunnel not "unavailable")
    is_connected: bool = True


class AppInfo(BaseModel):
    """Information about an installed app."""

    bundle_id: str
    name: str = ""
    app_type: str = ""  # "User" or "System"
    architecture: str = ""
    install_type: str = ""
    process_state: str = ""


class FrameStats(BaseModel):
    """Android frame timings from `dumpsys gfxinfo`, since the app started or
    since its stats were last reset."""

    total_frames: int
    janky_frames: int | None = None
    janky_percent: float | None = None
    #: Which jank count `janky_frames` is. Android 12+ prints two: "deadline"
    #: (a frame that missed its deadline) and "legacy" (a fixed threshold). On
    #: an API 34 emulator the legacy one read 21% and 94% janky in two runs
    #: where the deadline one read 8% and 9%. Before Android 12 there is only
    #: the legacy one.
    janky_method: Literal["deadline", "legacy"] | None = None
    p50_ms: int | None = None
    p90_ms: int | None = None
    p95_ms: int | None = None
    p99_ms: int | None = None


class PerformanceSnapshot(BaseModel):
    """One app's CPU, memory and threads at one moment (#245)."""

    udid: str
    bundle_id: str
    platform: Literal["ios_simulator", "ios_device", "android"]
    running: bool
    pid: int | None = None
    #: How long CPU use was actually measured over, in seconds: timed by the
    #: device on Android and physical iOS, by the Mac for simulators. Close
    #: to what was asked for, not equal to it.
    sample_seconds: float
    #: Percent of one core over the sample, so several busy threads read
    #: above 100.
    cpu_percent: float | None = None
    memory_bytes: int | None = None
    #: What `memory_bytes` measures: `phys_footprint` on iOS (the number Xcode
    #: and Activity Monitor show) or `pss` on Android (Android Studio's) --
    #: `rss` in a recording's gauges, which read the kernel's figure rather
    #: than ask the app every second.
    memory_kind: Literal["phys_footprint", "pss", "rss"] | None = None
    threads: int | None = None
    #: Android only.
    frames: FrameStats | None = None
    #: iOS physical devices only: Core Animation frames per second for the
    #: whole display, not this app, read once just after the CPU sample.
    display_fps: float | None = None
    #: Every metric that is null, with why. A null is never a zero.
    unavailable: dict[str, str] = Field(default_factory=dict)


class StackThread(BaseModel):
    """One thread of an app, innermost frame first (#245, phase 5)."""

    id: int
    name: str = ""
    #: The libdispatch queue it was serving, where the source says:
    #: `com.apple.main-thread` for the main thread.
    queue: str = ""
    main: bool = False
    frames: list[CrashFrame] = Field(default_factory=list)
    #: The thread's stack was deeper than `frames`: the outermost were cut.
    frames_cut: int = 0
    #: Simulator only: `sample` reads every thread about once a millisecond,
    #: and `frames` is the path it was on most. These say how often it was
    #: there out of all its samples -- a hung thread is on one path in all of
    #: them, a busy one splits its time.
    samples_on_stack: int | None = None
    samples: int | None = None


class ThreadStacks(BaseModel):
    """What an app's threads are doing right now (#245, phase 5)."""

    udid: str
    bundle_id: str
    platform: Literal["ios_simulator", "ios_device", "android"]
    #: Null when it was not checked (Android, which cannot be read anyway).
    running: bool | None
    pid: int | None = None
    #: `sample` (a simulator app is a Mac process, read for ~1 s) or
    #: `stackshot` (one instant, through the device's Instruments channel).
    source: Literal["sample", "stackshot"] | None = None
    #: The main thread first; only it unless all threads were asked for.
    #: Null with the reason in `unavailable` when they could not be read.
    threads: list[StackThread] | None = None
    thread_count: int | None = None
    #: How each image's frames were symbolicated, as for a crash.
    symbols: list[ImageSymbols] = Field(default_factory=list)
    unavailable: dict[str, str] = Field(default_factory=dict)


class DeviceCondition(BaseModel):
    """One condition a physical iPhone can be put in (#245, phase 6)."""

    #: What set_device_condition takes: `SlowNetwork3G`, `ThermalFair`.
    profile: str
    #: The device's group for it: `SlowNetworkCondition`, `ThermalCondition`,
    #: `GPUPerformanceState`.
    group: str
    kind: Literal["network", "thermal", "gpu", "other"]
    name: str = ""
    description: str = ""
    #: On an active one: `quern` when quern set it (and when), `other` when
    #: something else did -- Xcode's Devices window, say.
    set_by: Literal["quern", "other"] | None = None
    set_at: str | None = None


class DeviceConditions(BaseModel):
    """A physical iPhone's induced condition, as the device reports it."""

    udid: str
    #: Null when none is active: the device was asked, and said so.
    active: DeviceCondition | None = None
    available: list[DeviceCondition] = Field(default_factory=list)
    #: On a set that replaced another: what was active before.
    replaced: DeviceCondition | None = None
    #: Why the condition quern set ended, or may have, without a clear: the
    #: connection holding it dropped, or it was cleared elsewhere.
    note: str | None = None


class SetDeviceConditionRequest(BaseModel):
    """Request body for POST /api/v1/device/condition (#245, phase 6)."""

    profile: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")
    udid: str | None = None
    #: Thermal and GPU states change how the whole phone performs, not only
    #: its network: set only when asked for.
    allow_performance: bool = False


class BootDeviceRequest(BaseModel):
    """Request body for POST /device/boot."""

    udid: str | None = None
    name: str | None = None
    headless: bool = False


class ShutdownDeviceRequest(BaseModel):
    """Request body for POST /device/shutdown."""

    udid: str


class InstallAppRequest(BaseModel):
    """Request body for POST /device/app/install: a path on the server's disk
    (the owner's), or an app sent to POST /api/v1/uploads."""

    app_path: str | None = None
    upload_id: str | None = None
    udid: str | None = None

    @model_validator(mode="after")
    def _one_source(self) -> InstallAppRequest:
        if bool(self.app_path) == bool(self.upload_id):
            raise ValueError("give app_path (a path on the server) or upload_id (from "
                             "POST /api/v1/uploads), not both or neither")
        return self


class LaunchAppRequest(BaseModel):
    """Request body for POST /device/app/launch."""

    bundle_id: str
    udid: str | None = None
    env: dict[str, str] | None = None

    @field_validator("env")
    @classmethod
    def _env_names_are_names(cls, env: dict[str, str] | None) -> dict[str, str] | None:
        # Refused here, as a 422, rather than by the process spawn: an `=` or
        # NUL in a name raised ValueError there, which reached the caller as
        # a bare 500 on a simulator and went through unchecked on a device.
        for name, value in (env or {}).items():
            if not name or "=" in name or "\0" in name or "\0" in value:
                raise ValueError(
                    f"invalid environment variable {env_name_shown(name)!r}: names must be "
                    "non-empty "
                    "and contain no '=' or NUL, and values no NUL")
        return env
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


class TerminateAppRequest(BaseModel):
    """Request body for POST /device/app/terminate."""

    bundle_id: str
    udid: str | None = None


class UninstallAppRequest(BaseModel):
    """Request body for POST /device/app/uninstall."""

    bundle_id: str
    udid: str | None = None


class ToolSiteInfo(BaseModel):
    """One place a tool is installed, and what quern uses it for."""

    name: str
    role: str
    available: bool
    version: str | None = None
    path: str | None = None
    source: str = "unknown"
    detail: str | None = None
    volatile_path: bool = False
    requested: bool | None = None
    required_by: list[str] = Field(default_factory=list)
    upgrade_note: str | None = None
    diagnostic: str | None = None
    """Something the tool complained about while still answering correctly."""


class ToolSitesResponse(BaseModel):
    """Every install site quern uses.

    Authenticated: `path` exposes account names and filesystem layout, which is
    why this is not on the public /tools endpoint beside the availability flags.
    """

    sites: list[ToolSiteInfo]


class PressButtonRequest(BaseModel):
    """Request body for POST /device/ui/press."""

    button: str
    udid: str | None = None


class SetLocationRequest(BaseModel):
    """Request body for POST /device/location."""

    #: Bounded, so a coordinate off the globe is refused here rather than
    #: handed to simctl or the emulator console to fail -- or not -- in its own
    #: way. Both answered `ok` for latitude 91 (F29).
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    udid: str | None = None


class OpenUrlRequest(BaseModel):
    """Request body for POST /device/open-url."""

    url: str
    udid: str | None = None
    bundle_id: str | None = None
    #: Android only: deliver to `bundle_id` instead of the system's routing.
    direct: bool = False
    include_screen_context: bool = False
    capture_screenshots: bool = False
    settle_delay: float = Field(default=1.0, ge=0, le=10)


class GrantPermissionRequest(BaseModel):
    """Request body for POST /device/permission."""

    bundle_id: str
    permission: str
    udid: str | None = None


class SetLocaleRequest(BaseModel):
    """Request body for POST /device/locale."""

    lang: str
    country: str = ""
    udid: str | None = None


class SetSimulatorAppearanceRequest(BaseModel):
    """Request body for POST /device/appearance (#811). Each field left out is
    left as it is; "default" restores a stock simulator's value."""

    appearance: Literal["light", "dark", "default"] | None = None
    text_size: Literal[
        "extra-small", "small", "medium", "large", "extra-large", "extra-extra-large",
        "extra-extra-extra-large", "accessibility-medium", "accessibility-large",
        "accessibility-extra-large", "accessibility-extra-extra-large",
        "accessibility-extra-extra-extra-large", "default"] | None = None
    increase_contrast: Literal["on", "off", "default"] | None = None
    reduce_motion: Literal["on", "off", "default"] | None = None
    udid: str | None = None


class SetSimulatorSettingRequest(BaseModel):
    """Request body for POST /device/settings."""

    name: str = Field(min_length=1)
    value: Literal["on", "off"]
    #: Allow rebooting a booted simulator to apply the change. A reboot ends
    #: whatever app is running, so it is never done without this.
    reboot: bool = False
    udid: str | None = None


class SetHardwareKeyboardRequest(BaseModel):
    """Request body for POST /device/keyboard."""

    enabled: bool
    udid: str | None = None


class SetFontScaleRequest(BaseModel):
    """Request body for POST /device/font-scale."""

    scale: float
    udid: str | None = None


class SetDisplayDensityRequest(BaseModel):
    """Request body for POST /device/display-density."""

    dpi: int | None = None  # None = reset to default
    udid: str | None = None


class DevicePoolEntry(BaseModel):
    """Single device in the pool."""

    udid: str
    name: str
    state: DeviceState
    device_type: DeviceType
    os_version: str
    runtime: str
    device_family: str = ""  # "iPhone", "iPad", "Apple Watch", "Apple TV", or ""
    model: str = ""  # as DeviceInfo.model: what the device is, whatever it is called
    avd_name: str = ""  # as DeviceInfo.avd_name
    ca_install: str = ""  # as DeviceInfo.ca_install

    last_used: datetime
    is_available: bool


class DevicePoolState(BaseModel):
    """Complete pool state for persistence."""

    version: str = "1.0"
    updated_at: datetime
    devices: dict[str, DevicePoolEntry]


#: iOS or Android (#582). With no ``platform_source`` (or "request") it
#: restricts the pick; with one -- "knowledge_base", "project", what the MCP
#: read it from -- it is a default the request's own matches can override.
#: See `server/device/platform.py`.
Platform = Literal["ios", "android"]


#: Where a platform came from: "request" (or none) restricts; the others are
#: the MCP's reading of the agent's project, and make it a default.
PlatformSource = Literal["request", "knowledge_base", "project"]


class ResolveDeviceRequest(BaseModel):
    """Request body for POST /api/v1/devices/resolve."""

    udid: str | None = None
    name: str | None = None
    os_version: str | None = None
    device_family: str | None = None
    #: None: a simulator, unless a platform says Android -- see PlatformChoice.
    device_type: str | None = None
    auto_boot: bool = True
    platform: Platform | None = None
    platform_source: PlatformSource | None = None


class EnsureDevicesRequest(BaseModel):
    """Request body for POST /api/v1/devices/ensure."""

    count: int = Field(ge=1, le=10)
    name: str | None = None
    os_version: str | None = None
    device_family: str | None = None
    device_type: str | None = None
    auto_boot: bool = True
    platform: Platform | None = None
    platform_source: PlatformSource | None = None


class PreviewStartRequest(BaseModel):
    """Request body for POST /api/v1/device/preview/start."""

    udid: str | None = None


class PreviewStopRequest(BaseModel):
    """Request body for POST /api/v1/device/preview/stop."""

    udid: str | None = None


class SetupWdaRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/setup."""

    udid: str
    team_id: str | None = None
    force: bool = False


class StartDriverRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/start."""

    udid: str


class StopDriverRequest(BaseModel):
    """Request body for POST /api/v1/device/wda/stop."""

    udid: str
