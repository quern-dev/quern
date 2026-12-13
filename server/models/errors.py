"""Device errors. Exceptions, not models; raised by the device layer and mapped
to HTTP answers by the API.
"""

from __future__ import annotations


class DeviceError(Exception):
    """Raised when a device operation fails."""

    def __init__(self, message: str, tool: str = "unknown") -> None:
        self.tool = tool
        super().__init__(message)


class NoTunnelError(DeviceError):
    """There is no CoreDevice tunnel to this phone, so nothing that needs one
    can reach it -- WebDriverAgent included.

    On iOS 17 and later WDA is reached at the tunnel's address, so a read or a
    tap the tunnel could not carry is not rescued by falling back to WDA: the
    fallback started a runner on the phone that quern then could not talk to,
    took 9 s, and replaced this reason with "WDA did not become responsive".
    Measured on an iPhone 11 on Wi-Fi only, where quern's tunneld has no tunnel
    to it. Typed so the fallbacks can tell it apart from a read that failed.
    """


class DeviceOperationUnsupportedError(DeviceError):
    """This device cannot do what was asked, and no retry will change that.

    A refusal, not a failure: the request was understood and the device is
    healthy. Typed so `_handle_device_error` can answer 400 without matching
    message text -- the refusals it already recognised by string were the ones
    whose wording happened to contain "only supported on simulators", and an
    accurately worded refusal ("not possible on a physical Android device")
    fell through to a 500 that reads as quern having broken (#356).
    """


class InvalidDeviceRequestError(DeviceError):
    """The request cannot be carried out as given: a 400, not a fault.

    A malformed argument, or one the device turns down for what it says --
    a gesture whose fingers would leave the screen. Typed for the same reason
    as `DeviceOperationUnsupportedError`: without it a bad argument fell through
    to a 500 that reads as quern having broken.
    """


class WdaRunnerBusyError(DeviceError):
    """WDA's runner is alive and not answering, and was found so moments ago
    (#769): refused at once rather than probed again. Transient, like a
    saturated bridge, so a 503."""


class WdaNotSetUpError(DeviceOperationUnsupportedError):
    """WDA has not been built for physical devices on this Mac yet.

    A refusal with a remedy, so it carries the remedy. It was a RuntimeError
    that escaped `launch_app` and every other WDA-backed route as a bare
    `500 Internal Server Error`, swallowing the one sentence that said what to
    do (F34).
    """


class WdaNotAutoStartedError(WdaNotSetUpError):
    """On an iPhone the accessibility push serves (iOS 27+), quern does not
    start WebDriverAgent behind a call that did not ask for it (#780).

    A refusal with a remedy, as its parent: `start_driver` for the phone, or
    `wda_fallback` in config.json for the Mac. Every implicit WDA launch went
    through the auto-start this refuses -- a read the push could not make, an
    input HID could not send -- and each was found only after it had run.
    """


class AppStateNotFoundError(DeviceError):
    """A checkpoint, container, plist or key that the request named is not there.

    Typed so the app-state routes answer 404 by what happened rather than by
    what the message says. They used to match "not found" plus "container" in
    the text, and every simulator container path contains `Containers` -- so a
    plutil failure whose stderr said "Key path not found" was reported as a
    404 for a container that existed.
    """


class InvalidAppStatePathError(DeviceError):
    """A bundle id, label, container or plist path that would leave its root.

    Checkpoints are directories named after the bundle id and label, and
    delete is an `rmtree` of that directory -- so `bundle_id="../.."` once
    reached a directory beside `~/.quern`. Refused with a 400 before any path
    is touched.
    """


class RebootRequiredError(DeviceError):
    """A change needs the simulator rebooted, and the caller did not allow it.

    409 rather than a silent restart: a reboot ends whatever app is running,
    and a setting changed in the middle of a test would otherwise take the
    test's app state with it. The caller passes `reboot: true` to allow it.
    """


class BootIncompleteError(DeviceError):
    """An emulator came up -- adb lists it -- but Android did not finish starting.

    Carries the serial, because the emulator *exists*: a caller that only saw
    a plain error concluded it never came back. Erase did exactly that once the
    boot-completed wait moved inside `boot_emulator`, clearing the active device
    and reporting "did not come back" for an emulator that was running (review
    of #361).
    """

    def __init__(self, message: str, *, serial: str, tool: str = "adb") -> None:
        super().__init__(message, tool=tool)
        self.serial = serial


class EraseIncompleteError(DeviceError):
    """An erase destroyed the running device and did not get it back.

    Distinct from a refusal and from an ordinary failure, because the caller's
    device is now *gone* -- shut down, and possibly already wiped -- and a
    message that only names the step that failed ("timed out waiting for
    emulator to boot") does not say so. Carries both serials so the route can
    withdraw the certificate-trust record for either: once the `-wipe-data`
    launch has started, the data is gone whether or not the boot finished.
    """

    def __init__(
        self, message: str, *, previous_udid: str, udid: str | None,
        tool: str = "emulator",
    ) -> None:
        super().__init__(message, tool=tool)
        self.previous_udid = previous_udid
        self.udid = udid


class SimBridgeSaturatedError(DeviceError):
    """Raised when sim-bridge has more queued work than it can usefully serve.

    sim-bridge serialises every command through one lock, and an abandoned HTTP
    request is not cancelled — it keeps its place in the queue and runs to
    completion long after the caller has gone. Without a bound, a retry loop
    turns into a multi-minute outage in which the device looks hung while
    returning correct results minutes late (see #68).

    Distinct from a timeout on purpose: the device is fine and the work would
    have succeeded, there is simply too much of it queued to be worth doing.
    """

    def __init__(self, message: str, queued: int = 0) -> None:
        self.queued = queued
        super().__init__(message, tool="sim-bridge")


class CommandOutcomeUnknownError(DeviceError):
    """A command was sent and no answer came, so it may or may not have run (#74).

    The opposite of `SimBridgeSaturatedError`, which is raised before anything
    is written and so provably did nothing. Here the command was already out:
    sim-bridge timed out on it or exited while running it. Retrying a read is
    harmless; retrying a tap may tap twice, and a double tap rarely looks like
    a failure -- a row opened and closed, a toggle back where it started.

    `changes_state` says which, so a caller decides by type rather than by
    message text: never retry one that is True. Nothing in quern does. Still a
    500, since the bridge did fail.
    """

    def __init__(self, message: str, *, command: str | None, changes_state: bool,
                 tool: str) -> None:
        self.command = command
        self.changes_state = changes_state
        super().__init__(message, tool=tool)


class WdaError(DeviceError):
    """Base for all WDA-specific errors. Carries the W3C error code."""

    def __init__(self, message: str, wda_error: str = "", wda_message: str = "") -> None:
        self.wda_error = wda_error
        self.wda_message = wda_message
        super().__init__(message, tool="wda")


class WdaInvalidSessionError(WdaError): ...


class WdaElementNotFoundError(WdaError): ...


class WdaStaleElementError(WdaError): ...


class WdaKeyboardNotPresentError(WdaError): ...


class WdaElementNotInteractableError(WdaError): ...


class WdaAppCrashedError(WdaError): ...
