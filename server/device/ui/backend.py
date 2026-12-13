"""Which backend serves a device's UI, and what a push read that crashed an
app changes.

Routing between idb, sim-bridge, WDA, u2 and CoreDevice; the notes a read
leaves about which backend served it; and the crash latch (#669).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from server.config import get_device_ui_reader
from server.device.ios.coredevice_ax import (
    COREDEVICE_MIN_IOS,
)
from server.device.probing import (
    FILL_REPORT,
    WEB_REPORT,
)
from server.device.ui.lookup import (
    _READ_BY,
    _READ_NOTE,
)
from server.models import (
    DeviceError,
    DeviceType,
)

if TYPE_CHECKING:
    from server.device.android.u2_client import U2Backend
    from server.device.ios.coredevice_ax import CoreDeviceAxReader
    from server.device.ios.coredevice_input import CoreDeviceInput
    from server.device.ios.idb import IdbBackend
    from server.device.ios.sim_bridge import SimBridgeBackend
    from server.device.ios.wda_client import WdaBackend

    #: The backends `_ui_backend` chooses between.
    UIBackend = U2Backend | WdaBackend | SimBridgeBackend | IdbBackend

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


class BackendMixin:
    """Which backend serves a device's UI.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    def _ui_backend(self, udid: str) -> UIBackend:
        """Return the appropriate UI automation backend for a device.

        Android devices use U2Backend; iOS physical devices use WdaBackend;
        iOS simulators use SimBridgeBackend (preferred) or IdbBackend (fallback)
        -- unless WDA has been started on that simulator, in which case WDA
        serves it until it is stopped (#336). That is the opt-in for seeing what
        XCUITest sees; the default is unchanged.
        """
        if self._is_android(udid):
            return self.u2
        if self._is_physical(udid):
            return self.wda_client
        if self.wda_client.serves_simulator(udid):
            return self.wda_client
        if self._sim_bridge_ok:
            return self.sim_bridge
        return self.idb

    def _backend_switched(self, udid: str) -> None:
        """Forget everything the previous backend left for this device.

        The recorded backend, the cached tree and the web overlay all came from
        the backend that just stopped serving it. The overlay is the sharp one:
        it is merged into every read for up to a minute, and a web element it
        carries from the accessibility tree has a different frame from the same
        element in WDA's tree, so the two are not deduplicated and a tap by
        label comes back ambiguous (CodeRabbit on #362).
        """
        self._last_read_backend.pop(udid, None)
        self._invalidate_ui_cache(udid)

    def _served_by_wda(self, udid: str) -> bool:
        """Whether WDA serves this device's UI -- a phone, or a simulator in
        WDA mode. Ask this, not `_is_physical`, before a WDA-only call: since
        #336 the two are not the same question."""
        return self._ui_backend(udid) is self.wda_client

    def _coredevice_serves(self, udid: str) -> bool:
        """Whether this device is read and driven over CoreDevice (#664).

        The default, unless `device_ui_reader` in config.json says "wda", and
        only for a physical iPhone on iOS 27 and later, the only versions it
        has been measured on. A device whose version quern has not seen stays
        with WDA rather than being guessed at. A "wda" setting on a Mac where
        WDA cannot run is taken as no WDA, and each read says so (`_wda_overruled`).
        """
        if self._is_android(udid) or not self._is_physical(udid):
            return False
        if get_device_ui_reader() != "coredevice" and not self._wda_overruled():
            return False
        os_version = self.wda_client._device_os_versions.get(udid)
        match = re.search(r"\d+", os_version or "")
        return bool(match) and int(match.group()) >= COREDEVICE_MIN_IOS

    @staticmethod
    def _wda_overruled() -> str | None:
        """Why a "wda" setting is not followed: WDA cannot run here (#664)."""
        from server.tooling.wda_availability import known_reason

        return known_reason() if get_device_ui_reader() == "wda" else None

    def _device_tree_reader(self, udid: str) -> CoreDeviceAxReader | None:
        """The CoreDevice tree reader when it should serve this device's
        whole-screen reads, else None (#664).

        None too on a device where a push read has crashed an app (#669):
        that device is read through WDA until the server restarts. Taps and
        swipes are unaffected -- the dump is what crashes, not a tap -- but
        typing into a named field follows the reads (`type_text`).
        """
        if not self._coredevice_serves(udid):
            return None
        # Not on a device where a push read has crashed an app (#669). The read
        # cannot be made safe once started, and keying on the app last seen is
        # not enough: the read after a crash sees SpringBoard, so relaunching
        # the app would put the next read straight back on the push and crash
        # it again (CodeRabbit on #668). Telling the app in front first would
        # cost a WDA call per read; until the server restarts, WDA reads it.
        if self._crash_latched(udid):
            return None
        return self.coredevice_ax

    def _crash_latched(self, udid: str) -> set[str]:
        """The apps a push read crashed on this device (#669), when that sends
        its reads to WDA: not when there is no WDA to send them to, where they
        stay on the push and each crash is said as it happens (#664).

        From the server-wide answer, which the server asks at startup and
        `setup_wda` drops, so a WDA built since is followed (CodeRabbit on #707).
        """
        from server.tooling.wda_availability import known_reason

        if known_reason():
            return set()
        if udid in self.wda_client._stopped_on_request:
            # WDA stopped on purpose is no WDA to send them to: on the push,
            # or every read went to a WDA that refused it (review).
            return set()
        if self.wda_client.in_no_wda_mode(udid):
            # Nor is no-WDA mode (#780): every later read would be refused,
            # even once the push had recovered (CodeRabbit on #782).
            return set()
        return self._push_crashed_apps.get(udid, set())

    def _record_push_crash(self, udid: str, app: str) -> None:
        """A push read crashed `app` on this device (#669)."""
        self._push_crashed_apps.setdefault(udid, set()).add(app)
        self._push_crash_log.setdefault(udid, []).append(app)

    def _push_crashes(self, udid: str) -> int:
        """How many push reads have crashed an app on this device: taken
        before an action's own read, and compared after it."""
        return len(self._push_crash_log.get(udid, ()))

    async def _no_wda_fallback(self, udid: str) -> str | None:
        """Why a physical device has no WDA to fall back on, or None when it
        has one, asked afresh (the answer is cached for a minute)."""
        if self._device_type(udid) != DeviceType.DEVICE:
            return None
        # Stopped on purpose, or its runner just found not answering: a read
        # the push could not make fell back and started it again (#769).
        if refusal := self.wda_client.auto_start_refusal(udid, mode=False):
            return str(refusal)
        from server.tooling.wda_availability import wda_unavailable_reason

        if unavailable := await wda_unavailable_reason():
            return unavailable
        # No-WDA mode (#780) last: on a Mac with no WDA, that is the answer.
        return self.wda_client.no_auto_start_reason(udid)

    async def _push_after_a_crash(self, reader: CoreDeviceAxReader, udid: str,
                                  crash: DeviceError, no_wda: str,
                                  source_timeout: float | None, probe: bool) -> list[dict]:
        """The push's read of what a crash left, where there is no WDA to read
        it instead (#664). Recorded as a crash all the same, so an action
        whose own read it was still refuses (#698)."""
        self._record_push_crash(udid, getattr(crash, "app", ""))
        try:
            raw = await reader.describe_all(udid, snapshot_depth=None,
                                            source_timeout=source_timeout, probe=probe)
        except DeviceError as again:
            raise DeviceError(
                f"{crash}. There is no WebDriverAgent to read it through instead "
                f"({no_wda}), and the push could not read what the crash left "
                f"either: {again}", tool=self.coredevice_ax.TOOL_NAME) from again
        _READ_NOTE.set(
            f"{crash}. There is no WebDriverAgent to read it through instead "
            f"({no_wda}), so this is the push's read of what the crash left; this "
            "device stays on the push, and a read of that screen may crash the app "
            "again.")
        return raw

    def _input_backend(self, udid: str) -> CoreDeviceInput | UIBackend:
        """Who delivers a tap, swipe or button press to this device.

        CoreDevice HID when it serves the device (#664, phase 2a), which falls
        back to WDA for anything it cannot send; otherwise `_ui_backend`, as
        for every other action. Finding the target is a separate question:
        `get_ui_elements(lookup=True)` (#664, phase 2b).

        Typing goes over a HID keyboard too, but by its own path,
        `_type_over_coredevice`: the phone decodes keys with its own keyboard
        and input method, so a named field is read back and corrected -- and
        after a push read crashed an app, when there is no push to read it back
        from, typing into a named field goes through WDA (#669).
        """
        return self.coredevice_input if self._coredevice_serves(udid) else self._ui_backend(udid)

    def read_note(self) -> str | None:
        """What this request's read had to report about itself, if anything."""
        return _READ_NOTE.get()

    def read_by(self) -> str | None:
        """Which reader made this request's last read, if one was made."""
        return _READ_BY.get()

    def fill_report(self) -> dict | None:
        """What filling childless containers did on this request's last read
        (#817), where sim-bridge filled them; None where none was filled."""
        return FILL_REPORT.get()

    def web_report(self) -> dict | None:
        """What adding web pages did on this request's last read (#817),
        where sim-bridge was asked whether to; None otherwise."""
        return WEB_REPORT.get()

    #: Backend name per device, written by `get_ui_elements` when it selects
    #: one. Read by the error paths that follow a read, so the label names the
    #: backend that did the work rather than whatever is selected a moment
    #: later. See #186.
    _last_read_backend: dict[str, str]

    def backend_that_served(self, udid: str | None) -> str:
        """Which backend did this device's last UI read, for the caller.

        The same precedence the error paths use: what actually did the work
        if a read has happened, else what would be selected now.

        Public because the *answer* is useful to an agent, not just to an
        error message. A simulator is driven by sim-bridge or, where that is
        unavailable, by idb -- and they behave differently in ways the tool
        descriptions state: sim-bridge can hold a swipe at the end so a list
        stops where the finger does, idb cannot and flings, stepping about a
        quarter of the screen against sim-bridge's seven-tenths. Until now
        that difference was only ever reported on failure (#186 put the name
        on errors), so an agent whose sweep overshot could not tell "this is
        sim-bridge and my expectation was wrong" from "this silently fell
        back to idb". Both look like a scroll that went too far.

        Nobody needs to *choose* the backend -- that is quern's job, and it
        is done from a probe at start-up and re-probed every 300s (#179).
        This exists so that when something behaves unexpectedly, the first
        question an investigator asks has an answer in the response.
        """
        if udid is not None:
            served = self._last_read_backend.get(udid)
            if served:
                return served
        return self._backend_name(udid)

    def _backend_name(self, udid: str) -> str:
        """What the backend driving this device calls itself.

        Read off `_ui_backend`'s own answer rather than re-deciding, because
        a second copy of that if-chain is a copy that drifts. It already had:
        ten sites in this file hardcoded `tool="idb"` while the dispatcher
        routed to four different backends, and three more chose between `wda`
        and `idb` with sim-bridge missing from the choice entirely.

        That was not cosmetic. On Xcode 27 idb is genuinely broken, so an
        `[idb]` label on an error sim-bridge produced sent the reader to
        debug a tool that was never involved (#186).
        """
        # Falls back to the active device when given None, because that is
        # what resolution would have picked. Without it, `_is_physical(None)`
        # defaults to simulator, so an error from a *physical* iPhone driven by
        # WDA was labelled `sim-bridge` whenever the caller omitted the udid --
        # which MCP callers routinely do, making the wrong label the default
        # path. Measured: same device, same failure, `[sim-bridge]` with
        # udid=None and `[wda]` with it spelled out.
        #
        # Deliberately not `await resolve_udid(...)`: this runs on error paths,
        # and resolution can boot a device. A label is not worth that.
        return getattr(
            self._ui_backend(udid or self._active_udid), "TOOL_NAME", "unknown",
        )

    def _refuse_after_a_crash(self, udid: str, before: int, what: str, *,
                              cause: DeviceError | None = None) -> None:
        """Refuse an action whose own read of the screen crashed an app (#669).

        The read fell back to WDA and found the field on the screen the crash
        left, so acting on it would type into, or clear, something else -- as
        lookups and sweeps refuse for the same reason.
        """
        crashed = self._push_crash_log.get(udid, [])[before:]
        if crashed:
            raise DeviceError(
                f"Reading the screen crashed {', '.join(sorted(set(crashed)))} (#669). "
                f"Nothing was {what}: the screen the field was on is gone. "
                + self._after_a_crash(udid) + " Read the screen again before acting.",
                tool=self.coredevice_ax.TOOL_NAME) from cause

    def _after_a_crash(self, udid: str) -> str:
        """Where this device's reads go now that a push read crashed an app."""
        if self._crash_latched(udid):
            return "This device's screens will be read through WDA until the server restarts."
        return ("There is no WebDriverAgent to read them through instead, so this device "
                "stays on the accessibility push.")
