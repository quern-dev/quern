"""The device's physical state: fold and hinge, orientation, and StandBy.

How a foldable is folded, which way the device is turned, and whether
StandBy is showing, read and set, each waiting until the screen agrees.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from server.device.ios.hinge import DEFAULT_SWEEP_MS, POSES
from server.models import (
    DeviceError,
    DeviceOperationUnsupportedError,
    DeviceType,
    InvalidDeviceRequestError,
)

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


class DeviceStateMixin:
    """The device's physical state: fold and hinge, orientation, and StandBy.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    #: A tap this soon after the screen last changed waits for it to stop
    #: moving. Measured on iOS 26.5: Settings' push transition swallowed a tap
    #: sent ~0.8s after the tap that started it -- three times in three --
    #: while the tree, and a hit-test, already reported the row at its final
    #: frame. Waiting for the screen to settle first, the same tap landed three
    #: times in three.
    _RECENT_CHANGE_S = 1.5

    _SETTLE_TIMEOUT_S = 2.5

    async def _note_fold(self, udid: str) -> None:
        """Count a fold as a screen change, whoever made it (#537).

        A fold in Device Hub is no quern action, so nothing marked it: the
        panel swap and rotation that follow took a tap sent in them, which
        reached the screen that was there before. The lit panel or its
        orientation differing from the last look is the fold. Asked only of a
        simulator not known to have one panel, so a phone pays one question,
        once. The first look records and counts nothing.
        """
        if not self._sim_bridge_ok or udid in self._single_panel:
            return
        try:
            lit, count = await self.sim_bridge.panels(udid)
        except Exception:  # noqa: BLE001 -- a check that could not run does not stop the tap
            logger.debug("Could not read the panels of %s", udid[:8], exc_info=True)
            return
        if count == 1:
            self._single_panel.add(udid)
            return
        if not lit or not isinstance(lit.get("screen_id"), int):
            return
        seen = (lit["screen_id"], int(lit.get("orientation") or 0))
        before = self._lit_seen.get(udid)
        self._lit_seen[udid] = seen
        if before is not None and before != seen:
            self._last_ui_change[udid] = time.monotonic()

    async def _settle_if_just_changed(self, udid: str) -> int | None:
        """Wait for the screen to settle if an action changed it moments ago.
        Returns the milliseconds waited, or None when no wait was needed."""
        await self._note_fold(udid)
        since = time.monotonic() - self._last_ui_change.get(udid, float("-inf"))
        if since >= self._RECENT_CHANGE_S:
            return None
        started = time.monotonic()
        try:
            await self.wait_for_settle(udid=udid, timeout=self._SETTLE_TIMEOUT_S)
        except DeviceError:
            # A wait that could not run does not stop the tap; it is no worse
            # than tapping without one, which is what happened before.
            logger.debug("settle before tap failed", exc_info=True)
        return round((time.monotonic() - started) * 1000)

    #: How long a fold may take to light the panel it should: the sweep is
    #: 0.8s and SpringBoard's swap and rotation about a second more.
    _HINGE_SETTLE_S = 3.0

    #: How long a changed panel must read the same before it is the answer.
    _HINGE_HOLD_S = 1.0

    _ORIENTATIONS = ("portrait", "pud", "landscape-left", "landscape-right")

    async def _foldable(self, udid: str) -> dict:
        """The lit panel of a foldable simulator, or a 400 saying why not."""
        if self._is_android(udid) or self._is_physical(udid):
            raise InvalidDeviceRequestError(
                "Only a foldable simulator (iPhone Duo, Xcode 27.1+) has a hinge to move.",
                tool="hinge-control")
        if not self._sim_bridge_ok:
            raise DeviceOperationUnsupportedError(
                "Moving the hinge needs sim-bridge to see which panel is lit, and it is "
                "not available.", tool="hinge-control")
        lit, count = await self.sim_bridge.panels(udid)
        if count == 1:
            self._single_panel.add(udid)
            raise InvalidDeviceRequestError(
                f"{udid[:8]} has one screen: only a foldable simulator (iPhone Duo, "
                "Xcode 27.1+) has a hinge to move.", tool="hinge-control")
        if count < 2 or not lit:
            # Not "not foldable": a Duo still booting reports no screens too.
            raise InvalidDeviceRequestError(
                f"{udid[:8]} reports {count} screen(s) and none lit, so whether it folds cannot "
                "be told. Is it booted, with its screen on? Only a foldable simulator (iPhone "
                "Duo, Xcode 27.1+) has a hinge to move.", tool="hinge-control")
        return lit

    #: The screen's orientation as sim-bridge reads it back, by the name
    #: devicectl gives the orientation that produces it (#243). Apple's names,
    #: measured: `landscapeLeft` reads back 4 and `landscapeRight` 3.
    _DEVICE_ORIENTATIONS = {"portrait": 1, "pud": 2, "landscape-left": 4, "landscape-right": 3}

    #: Lying flat: the interface stays as it was, so there is nothing to wait for.
    _FLAT_ORIENTATIONS = ("face-up", "face-down")

    #: How long a turn may take to show: the rotation animation is ~0.4s.
    _ORIENTATION_SETTLE_S = 3.0

    #: The least a single read-back is given, however little of the settle
    #: time is left. A read the bridge has been sent answers in milliseconds;
    #: one cancelled after it was sent makes the bridge restart, for every
    #: simulator, since it cannot tell a late answer from the next one's.
    #: So the bound cuts a read stuck behind another command, and no other.
    _ORIENTATION_READ_FLOOR_S = 2.0

    async def set_orientation(self, orientation: str, udid: str | None = None) -> dict:
        """Turn a simulator and report what the interface did (#243).

        With devicectl's `device orientation set` where it has it (Xcode 27.2),
        else with the event Simulator.app's Rotate sends; the answer says which.
        The device turns; the app in front decides whether its interface
        follows -- a portrait-only app, or the iPhone home screen, stays put.
        So the interface orientation is read back from the screen rather than
        assumed, and one that did not follow is said, not raised: the device
        did turn. A foldable (iPhone Duo) is set_hinge with that orientation.
        """
        value = self._DEVICE_ORIENTATIONS.get(orientation)
        flat = orientation in self._FLAT_ORIENTATIONS
        if value is None and not flat:
            names = [*self._DEVICE_ORIENTATIONS, *self._FLAT_ORIENTATIONS]
            raise InvalidDeviceRequestError(
                f"orientation must be one of {', '.join(names)}, not {orientation!r}",
                tool="set_orientation")
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved) or self._is_physical(resolved):
            raise InvalidDeviceRequestError(
                "Turning the device is for iOS simulators: a physical iPhone has no way "
                "to be turned remotely, and Android is not supported yet.", tool="set_orientation")
        self._require_simulator(resolved, "Set orientation")
        if not self._sim_bridge_ok:
            raise DeviceOperationUnsupportedError(
                "Turning a simulator needs sim-bridge, to read the turn back and to keep taps "
                "on target, and it is not available.", tool="set_orientation")

        before, panels = await self.sim_bridge.orientation(resolved)
        if panels > 1:
            if flat:
                raise InvalidDeviceRequestError(
                    f"{orientation} is not one of a foldable simulator's orientations: "
                    "portrait, pud, landscape-left or landscape-right.", tool="set_orientation")
            # A foldable turns through its picker, and set_hinge already reports
            # that as it should: the lit panel, settled. Not compared with the
            # request -- unfolded, `portrait` is the inner panel's landscape --
            # so a comparison here would call every unfolded turn a refusal.
            return await self.set_hinge(resolved, orientation=orientation)
        if await self.devicectl.can_set_orientation():
            await self.devicectl.set_orientation(resolved, orientation)
            turned_with = "devicectl"
        elif flat:
            raise DeviceOperationUnsupportedError(
                f"{orientation} needs devicectl's `device orientation set` (Xcode 27.2+), "
                "which this Xcode's devicectl does not have.", tool="set_orientation")
        else:
            await self.sim_bridge.orientation(resolved, set_to=value)
            turned_with = "sim-bridge"
        # The device has turned: nothing below may turn that into an error,
        # or a caller retries. A read that fails is reported.
        self._invalidate_ui_cache(resolved)
        read = await self._await_orientation(resolved, before if flat else value)
        self._invalidate_ui_cache(resolved)  # again, so the next tap settles

        names = {v: k for k, v in self._DEVICE_ORIENTATIONS.items()}
        result: dict = {"udid": resolved, "status": "ok", "orientation": orientation,
                        "turned_with": turned_with,
                        "interface_orientation": names.get(read) if read else None,
                        "interface_orientation_before": names.get(before) if before else None}
        if read is None:
            result["note"] = ("The device was turned, but the screen's orientation could not "
                              "be read back.")
        elif flat:
            result["note"] = (f"Lying {orientation.removeprefix('face-')}, the device keeps the "
                              "interface as it was.")
        elif read != value:
            result["note"] = (
                f"The device turned to {orientation}, but the interface stayed "
                f"{names.get(read, read)}: the app in front does not support {orientation} "
                "(the iPhone home screen, and many apps, are portrait only). Taps and reads "
                "follow the interface as it is.")
        return result

    #: How long StandBy may take to become available after a lock, or to show.
    _STANDBY_SETTLE_S = 3.0

    #: The least one StandBy read is given, however little settle time is left:
    #: a read took ~0.13s (measured), and a cancelled one leaves nothing behind.
    _STANDBY_READ_FLOOR_S = 1.0

    async def _standby_target(self, udid: str | None, tool: str) -> str:
        """The iOS simulator to ask about StandBy, or a 400 saying why not."""
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved) or self._is_physical(resolved):
            raise InvalidDeviceRequestError(
                "StandBy is for iOS simulators here: Android has no StandBy, and a physical "
                "iPhone is not supported yet.", tool=tool)
        self._require_simulator(resolved, "StandBy")
        if not await self.devicectl.can_standby():
            raise DeviceOperationUnsupportedError(
                "StandBy needs devicectl's `device settings standby` (Xcode 27.2+), which this "
                "Xcode's devicectl does not have.", tool=tool)
        return resolved

    async def get_standby(self, udid: str | None = None) -> dict:
        """StandBy's state on a simulator (#680): showing, hidden or unavailable."""
        resolved = await self._standby_target(udid, "get_standby")
        return {"udid": resolved, "standby": await self.devicectl.standby_state(resolved)}

    async def set_standby(self, show: bool, udid: str | None = None) -> dict:
        """Show or hide StandBy on a simulator, arranging what it needs (#680).

        StandBy presents only on the lock screen -- devicectl says so in as
        many words, and an unlocked simulator reads `unavailable` -- so a show
        on one that is unlocked locks it first, with quern's own LOCK, and says
        it did: the app in front goes to the background. Orientation is not
        needed: shown from a portrait lock screen, StandBy turned to landscape
        itself (measured, iPhone 18 Pro, iOS 27.2). The answer is the state the
        device reports, not the one asked for.

        Once quern has locked the simulator or shown StandBy, nothing after may
        hide that: a read that fails is reported, and a refusal says what was
        already done, as set_orientation does after a turn (review).
        """
        resolved = await self._standby_target(udid, "set_standby")
        before = await self.devicectl.standby_state(resolved)
        arranged: list[str] = []
        state: str | None = before
        if show and before != "showing":
            if before == "unavailable":
                await self.press_button("LOCK", udid=resolved)
                arranged.append("locked")
                self._invalidate_ui_cache(resolved)  # the app in front has gone
                state = await self._await_standby(resolved, lambda s: s != "unavailable")
                if state == "unavailable":
                    raise DeviceError(
                        "quern pressed LOCK to show StandBy, so the simulator is locked, but "
                        "StandBy is still unavailable: it presents only on the lock screen, "
                        f"and the simulator did not reach it within {self._STANDBY_SETTLE_S:.0f}s.",
                        tool="set_standby")
            try:
                await self.devicectl.set_standby(resolved, show=True)
            except DeviceError as e:
                if not arranged:
                    raise
                raise DeviceError(
                    f"quern pressed LOCK to show StandBy, so the simulator is locked, but "
                    f"devicectl did not show it: {e}", tool="set_standby") from e
            state = await self._await_standby(resolved, lambda s: s == "showing")
        elif not show and before == "showing":
            await self.devicectl.set_standby(resolved, show=False)
            state = await self._await_standby(resolved, lambda s: s != "showing")
        self._invalidate_ui_cache(resolved)

        result: dict = {"udid": resolved, "status": "ok", "standby": state,
                        "standby_before": before, "arranged": arranged}
        notes = []
        if "locked" in arranged:
            notes.append("The simulator was locked to show StandBy, so the app in front went "
                         "to the background.")
        if state is None:
            notes.append("StandBy's state could not be read back after the request.")
        elif (state != "showing") if show else (state == "showing"):
            notes.append(f"StandBy reports {state} after the request to "
                         f"{'show' if show else 'hide'} it.")
        if notes:
            result["note"] = " ".join(notes)
        return result

    async def _await_standby(self, udid: str, done: Callable[[str], bool]) -> str | None:
        """StandBy's state once `done(state)` holds, else the last reading after
        _STANDBY_SETTLE_S. None when the last read failed: an earlier reading
        may be from before the change, and reporting it would call a change
        that happened one that did not. Each read is bounded by what is left
        of the settle time, never less than _STANDBY_READ_FLOOR_S."""
        deadline = time.monotonic() + self._STANDBY_SETTLE_S
        while True:
            budget = max(deadline - time.monotonic(), self._STANDBY_READ_FLOOR_S)
            try:
                state = await asyncio.wait_for(self.devicectl.standby_state(udid), budget)
            except (DeviceError, TimeoutError):
                logger.debug("Could not read StandBy on %s", udid[:8], exc_info=True)
                state = None
            if (state is not None and done(state)) or time.monotonic() >= deadline:
                return state
            await asyncio.sleep(0.25)

    async def _await_orientation(self, udid: str, want: int) -> int | None:
        """The screen's orientation once a turn has played out: `want` as soon
        as it reads that, else the last reading after _ORIENTATION_SETTLE_S --
        which is the answer when the app in front does not turn. None when the
        last read failed: a reading from before the failure may be from before
        the turn, and would report an app that did turn as one that did not
        (review)."""
        read: int | None = None
        deadline = time.monotonic() + self._ORIENTATION_SETTLE_S
        while True:
            budget = max(deadline - time.monotonic(), self._ORIENTATION_READ_FLOOR_S)
            try:
                read, _ = await asyncio.wait_for(self.sim_bridge.orientation(udid), budget)
            except (DeviceError, TimeoutError):
                # Bounded (review): the bridge's lock can hold a read for 20s
                # and its answer for 30s more, far past the settle time.
                logger.debug("Could not read the orientation of %s", udid[:8], exc_info=True)
                read = None
            if read == want or time.monotonic() >= deadline:
                return read
            await asyncio.sleep(0.25)

    async def interface_orientation(self, udid: str) -> tuple[str | None, str | None]:
        """The interface orientation the screen shows now, for the text UI
        tree's header (#636): its name, or None and why it is not known.

        Read from sim-bridge, the one source quern has: a simulator's screen
        as it is turned, the same read `set_orientation` reports. A foldable's
        is its lit panel's. Nothing else is read -- not a physical iPhone, not
        Android, not a simulator without sim-bridge -- so those answer None
        with the reason, never a guess. The device's own physical orientation
        is not known anywhere: the interface is what taps and frames follow.
        A read that fails is reported as unknown, never as portrait.
        """
        try:
            await self._ensure_device_type_cached(udid)
        except (DeviceError, OSError):
            logger.debug("Could not list devices for %s", udid[:8], exc_info=True)
        kind = self._device_type(udid)
        if kind is None:
            return None, "the device type is not known"
        if kind != DeviceType.SIMULATOR:
            return None, "read only on an iOS simulator"
        if not self._sim_bridge_ok:
            return None, "needs sim-bridge, which is not available"
        try:
            read, panels = await asyncio.wait_for(
                self.sim_bridge.orientation(udid), self._ORIENTATION_READ_FLOOR_S)
            if panels > 1:
                lit, _ = await asyncio.wait_for(
                    self.sim_bridge.panels(udid), self._ORIENTATION_READ_FLOOR_S)
                read = (lit or {}).get("orientation")
        except (DeviceError, TimeoutError, OSError):
            logger.debug("Could not read the orientation of %s", udid[:8], exc_info=True)
            return None, "could not be read"
        name = self._interface_orientation_names.get(read) if isinstance(read, int) else None
        if name is None:
            return None, "could not be read"
        return name, None

    #: UIDeviceOrientation numbers, as sim-bridge reads the interface, to names.
    _interface_orientation_names = {v: k for k, v in _DEVICE_ORIENTATIONS.items()}

    async def get_hinge(self, udid: str | None = None) -> dict:
        """The hinge's angle and the panel that is lit (#537)."""
        resolved = await self.resolve_udid(udid)
        lit = await self._foldable(resolved)
        angle = await self.hinge.read_angle(resolved)
        return {"udid": resolved, "angle": angle, "lit_panel": lit,
                **({} if angle is not None else {"note": (
                    "The hinge gave no reading: the guest goes quiet after SpringBoard "
                    "restarts, until the hinge next moves.")})}

    async def set_hinge(self, udid: str | None = None, *, pose: str | None = None,
                        angle: float | None = None, duration: float | None = None,
                        orientation: str | None = None) -> dict:
        """Fold, unfold or turn a foldable simulator, and report what lit (#537).

        `pose` is Device Hub's: closed (0 degrees), open (130) or flat (180);
        `angle` any value from 0 to 180. Either is swept over `duration`
        seconds (Device Hub's 0.8 by default; 0 sets it at once) from the angle
        the hinge reads now. `orientation` is the physical orientation, as
        Device Hub's picker names it, applied after any move.

        Which panel SpringBoard lights depends on how the hinge got there, not
        only its angle -- stepped closed, the inner panel stayed lit down to
        20 degrees -- so the outcome is read back rather than assumed: a pose's
        panel is waited for, and a pose whose panel did not light says so.
        """
        if pose is not None and angle is not None:
            raise InvalidDeviceRequestError("Give pose or angle, not both.", tool="hinge-control")
        if pose is None and angle is None and orientation is None:
            raise InvalidDeviceRequestError("Give one of pose or angle, or an orientation.",
                                            tool="hinge-control")
        if pose is not None and pose not in POSES:
            raise InvalidDeviceRequestError(
                f"pose must be one of {', '.join(POSES)}, not {pose!r}", tool="hinge-control")
        if angle is not None and not 0 <= angle <= 180:
            raise InvalidDeviceRequestError(f"angle must be 0 to 180 degrees, not {angle}",
                                            tool="hinge-control")
        if duration is not None and not 0 <= duration <= 5:
            raise InvalidDeviceRequestError(f"duration must be 0 to 5 seconds, not {duration}",
                                            tool="hinge-control")
        if orientation is not None and orientation not in self._ORIENTATIONS:
            raise InvalidDeviceRequestError(
                f"orientation must be one of {', '.join(self._ORIENTATIONS)}, not {orientation!r}",
                tool="hinge-control")

        resolved = await self.resolve_udid(udid)
        before = await self._foldable(resolved)
        target = POSES[pose] if pose is not None else angle
        notes: list[str] = []
        if target is not None:
            # From where it is: a sweep from anywhere else would jump there
            # first. No reading (a guest quiet since SpringBoard restarted)
            # sets it at once instead.
            moved_from = await self.hinge.read_angle(resolved)
            ms = DEFAULT_SWEEP_MS if duration is None else int(duration * 1000)
            if moved_from is None and ms > 0:
                notes.append("The hinge gave no reading to sweep from, so it was set at once.")
            await self.hinge.move(resolved, moved_from if moved_from is not None else target,
                                  target, ms if moved_from is not None else 0)
        if orientation is not None:
            await self.hinge.orient(resolved, orientation)
        self._invalidate_ui_cache(resolved)  # a fold is a screen change

        # The hinge has moved: nothing below may turn that into an error, or a
        # caller retries and folds again. A read that fails is reported.
        expect = {"closed": "primary"}.get(pose or "", "primary-1" if pose else None)
        lit, settled = await self._await_panel(resolved, before, expect)
        if lit is None:
            notes.append("Could not read the lit panel after the move.")
            lit = before
        else:
            self._lit_seen[resolved] = (lit["screen_id"], int(lit.get("orientation") or 0))
        try:
            read_back = await self.hinge.read_angle(resolved)
        except DeviceError as e:
            read_back = None
            notes.append(f"Could not read the angle back: {e}")
        # Marked again on the way out, not only before the wait: an immediate
        # tap must still find the swap and rotation recent enough to settle.
        self._invalidate_ui_cache(resolved)
        result = {"udid": resolved, "status": "ok", "angle": read_back, "lit_panel": lit,
                  "lit_panel_before": before}
        if pose is not None:
            result["pose"] = pose
        if angle is not None:
            result["requested_angle"] = angle
        if orientation is not None:
            result["orientation"] = orientation
        if expect is not None and lit.get("device_name") != expect:
            result["warning"] = (
                f"The hinge moved, but the {'cover' if expect == 'primary' else 'inner panel'} "
                f"did not light within {self._HINGE_SETTLE_S:.0f}s: SpringBoard decides which "
                "panel to light from how the hinge moved, not only where it is. Read the panel "
                "again, or move the hinge through a pose.")
        elif expect is None and not settled:
            notes.append(
                f"Neither the lit panel nor its orientation changed within "
                f"{self._HINGE_SETTLE_S:.0f}s, so lit_panel is the panel from before; that is "
                "the answer if this move does not swap panels.")
        if notes:
            result["note"] = " ".join(notes)
        return result

    async def _await_panel(self, udid: str, before: dict,
                           expect: str | None) -> tuple[dict | None, bool]:
        """The lit panel once a move has played out, and whether it settled.

        With a panel to expect, until that one lights. Without -- an angle, or
        only an orientation -- until the panel or its orientation differs from
        `before` and holds for _HINGE_HOLD_S: SpringBoard's swap and rotation
        come after the helper exits, and not together. Measured on a Duo going
        from 180 to 10 degrees: the inner panel turned at 0.1s and the cover lit
        at 0.55s, so a reading that held for one poll was the wrong answer.
        Gives up after _HINGE_SETTLE_S with what it last read; (None, False)
        when no read worked.
        """
        def key(p: dict) -> tuple:
            return (p.get("screen_id"), int(p.get("orientation") or 0))

        lit: dict | None = None
        since = time.monotonic()
        deadline = since + self._HINGE_SETTLE_S
        while True:
            try:
                read, _ = await self.sim_bridge.panels(udid)
            except Exception:  # noqa: BLE001 -- reported by the caller as no reading
                logger.debug("Could not read the panels of %s", udid[:8], exc_info=True)
                read = None
            now = time.monotonic()
            if read:
                if lit is None or key(read) != key(lit):
                    since = now
                lit = read
                if expect is not None:
                    if read.get("device_name") == expect:
                        return lit, True
                elif key(read) != key(before) and now - since >= self._HINGE_HOLD_S:
                    return lit, True
            if now >= deadline:
                return lit, False
            await asyncio.sleep(0.25)
