"""Taps, swipes, gestures and buttons.

`tap_element` with its landing and stability checks, `tap`, `swipe`,
`gesture`, `press_button`, settling after an action, and the annotated
screenshot.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from server.device import gestures
from server.device.media.screenshots import annotate_screenshot
from server.device.system_ui import front_process
from server.device.ui import lookup as ui_lookup
from server.device.ui.hit_testing import (
    _LANDING_UNCHECKED,
    _fold_nested_matches,
    _hit_at,
    _note_collapsed,
    _note_excluded,
    _sharing_the_point,
    covering_name,
)
from server.device.ui.lookup import (
    _DEEP_TIMED_OUT,
    _DEEPEN_TRIED,
    _DEEPENED,
    _FAST_PATH_NOTE,
    _PENDING_RESTORE,
    _READ_BY,
    _VANISHED_NOTE,
    PUSHED_MISS_DETAIL,
    WEB_CUT_SHORT_MISS_NOTE,
    _begin_lookup,
    _build_screen_context,
    _deepen_allowed,
    _depth_detail,
    _effective_filter_label,
    _note_deepened,
    _note_equivalence,
    _note_merged_label,
)
from server.device.ui.scroll_geometry import (
    _scroll_report,
)
from server.device.ui_elements import (
    find_element,
    get_center,
    get_tap_point,
)
from server.models import (
    DeviceError,
    DeviceOperationUnsupportedError,
    DeviceType,
    InvalidDeviceRequestError,
    UIElement,
)

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


#: The longest press a tap can hold, as for the timed gestures (#252).
MAX_HOLD_SECONDS = 10.0


def _hold(duration: float | None) -> dict:
    """`hold=` for a backend's tap, or nothing for an ordinary tap (#251).

    Checked before any device is looked for: a bad duration is a fact about
    the call. Passed only when given, so a backend's own tap stays the default.
    """
    if duration is None:
        return {}
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_HOLD_SECONDS:
        raise InvalidDeviceRequestError(
            f"duration must be a number of seconds above 0 and at most "
            f"{MAX_HOLD_SECONDS:g}, not {duration!r}", tool="quern")
    return {"hold": float(duration)}


def _selector_deferred(tapped: dict | None) -> bool:
    """`tap_by_selector` pressed nothing and left the call to the dump path:
    the name matched several elements, or could not be counted (#512)."""
    return isinstance(tapped, dict) and "defer" in tapped


class TapMixin:
    """Taps, swipes, gestures and buttons.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    # Bottom safe area inset for devices with home indicator (Face ID / Dynamic Island)
    _HOME_INDICATOR_INSET = 34  # points

    #: How long to wait before asking again about a device whose
    #: input-service state could not be read. Without it, an unreadable state
    #: costs a `simctl spawn` on every single input call.
    _INPUT_PROBE_COOLDOWN_S = 60.0

    def _is_obscured_by_home_indicator(
        self,
        element: UIElement,
        screen_height: float,
    ) -> bool:
        """Check if an element's tap point falls in the home indicator zone."""
        if element.frame is None:
            return False
        _, cy = get_tap_point(element)
        safe_bottom = screen_height - self._HOME_INDICATOR_INSET
        return cy > safe_bottom

    async def _warn_if_input_is_suppressed(self, resolved: str) -> None:
        """Say once per device when Device Hub holds its input services.

        Once, because the check costs a `simctl spawn` (~0.5s) and the answer
        cannot change without a reboot or the repair, both of which clear the
        record. Not a refusal: the state is not conclusive (see
        server/device/ios/sim_input.py), and refusing input that would have worked
        is worse than the warning.
        """
        if self._input_checked.get(resolved) is not None:
            return
        # A state that cannot be read is not cached, so that a device which
        # becomes readable is noticed -- but without a cooldown that means a
        # `simctl spawn` on *every* tap, swipe and keystroke for a device that
        # never answers. Measured at ~0.11s each against an unknown udid.
        asked_at = self._input_probe_cooldown.get(resolved)
        now = time.monotonic()
        if asked_at is not None and now - asked_at < self._INPUT_PROBE_COOLDOWN_S:
            return
        if self._is_android(resolved) or self._is_physical(resolved):
            self._input_checked[resolved] = True
            return
        from server.device.ios import sim_input

        try:
            suppressed = await sim_input.legacy_input_is_suppressed(resolved)
        except OSError as exc:
            logger.debug("Could not read the input-service state: %s", exc)
            return
        if suppressed is None:
            # Asked and got nothing back. Recording that as healthy would
            # disable the check for this device for the rest of the session on
            # the strength of one transient failure, so only the cooldown is
            # recorded: ask again, but not on every keystroke.
            self._input_probe_cooldown[resolved] = now
            return
        self._input_checked[resolved] = not suppressed
        if suppressed:
            logger.warning(sim_input.suppressed_input_warning(resolved))

    def input_warning(self, udid: str) -> str | None:
        """The advisory for a device whose input services were taken, if any.

        `_warn_if_input_is_suppressed` writes this to the server log, which the
        caller never sees. That is the wrong half of the audience: an agent
        gets `{"status": "ok"}` back from a tap that was accepted and
        discarded, which is the exact shape of bug the warning exists to
        catch. API handlers attach this to the response so the answer travels
        with the call that is failing.

        Only a recorded state of False qualifies. None means unchecked or
        unreadable, and inventing an advisory for a device nobody has
        successfully asked about would warn on every simulator.
        """
        if self._input_checked.get(udid) is not False:
            return None
        from server.device.ios import sim_input

        return sim_input.suppressed_input_warning(udid)

    async def tap_and_report(self, x: float, y: float, udid: str | None = None,
                             duration: float | None = None,
                             skip_settle: bool = False) -> dict:
        """Tap at coordinates, saying what was there.

        A coordinate has no target to compare against, so nothing is refused;
        but `landed_on` names what a hit-test found at the point just before
        the tap, which is the only way a caller can see that the tap met a
        bar, a menu or nothing (#435). Waits for the screen to settle first
        when an action changed it moments ago, as tap_element does.
        """
        hold = _hold(duration)
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        report: dict = {"udid": resolved}
        if self._checks_landing(resolved):
            # Skippable: on a screen that never stops moving (a pulsing location
            # dot, a spinner) every wait runs to its timeout.
            settled_ms = None if skip_settle else await self._settle_if_just_changed(resolved)
            if settled_ms is not None:
                report["waited_for_settle_ms"] = settled_ms
            try:
                hit = _hit_at(await self._ui_backend(resolved).describe_point(resolved, x, y),
                              x, y)
            except Exception:
                logger.debug("hit-test before tap failed", exc_info=True)
                hit = None
            if hit:
                report["landed_on"] = {"type": hit.get("type"), "label": hit.get("AXLabel") or "",
                                       "identifier": hit.get("AXUniqueId"),
                                       "frame": hit.get("frame")}
        backend = self._input_backend(resolved)
        try:
            carried_by = await backend.tap(resolved, x, y, **hold)
        finally:
            self._invalidate_ui_cache(resolved)  # UI changed, or may have
        if backend is self.coredevice_input:
            # Which of the two carried it: HID, or WDA for what HID cannot send.
            # This call's answer, not the device's last one: another tap on the
            # same phone may have gone the other way meanwhile.
            report["input"] = carried_by
        return report

    async def tap(self, x: float, y: float, udid: str | None = None,
                  duration: float | None = None) -> str:
        """Tap at coordinates; with `duration`, a long press. Returns the udid."""
        hold = _hold(duration)
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        try:
            await self._input_backend(resolved).tap(resolved, x, y, **hold)
        finally:
            # UI changed, and a tap that raised may have landed (#879).
            self._invalidate_ui_cache(resolved)
        return resolved

    async def tap_element(self, *args: Any, **kwargs: Any) -> dict:
        """Tap an element (see `_tap_element`), then put back the shallow WDA
        depth if a deep hit held it at the full depth through the tap's own
        lookups -- on every exit, including one that raises (#470)."""
        _PENDING_RESTORE.set(None)
        _FAST_PATH_NOTE.set(None)
        try:
            result = await self._tap_element(*args, **kwargs)
            note = _FAST_PATH_NOTE.get()
            if note and isinstance(result, dict):
                result.setdefault("fast_path", note)
            return result
        finally:
            pending = _PENDING_RESTORE.get()
            if pending is not None:
                _PENDING_RESTORE.set(None)
                await self.wda_client._set_snapshot_depth(*pending)

    async def _tap_element(
        self,
        label: str | None = None,
        label_contains: str | None = None,
        label_prefix: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        udid: str | None = None,
        skip_stability_check: bool = False,
        source_timeout: float | None = None,
        value: str | None = None,
        scroll_to_find: bool | None = None,
        snapshot_depth: int | None = None,
        duration: float | None = None,
        deepen: bool = True,
    ) -> dict:
        """Find an element by label/identifier and tap its center.

        With `duration`, the tap is a long press of that many seconds (#251),
        on every path below: the selector fast path, a web element, and the
        tree.

        Uses adaptive timing with stability checking to handle animations:
        - Checks element position after 100ms
        - If position changed (animating), waits 300ms more
        - Taps final position for accuracy

        Returns:
            {"status": "ok", "tapped": {...}} for single match
            {"status": "ambiguous", "matches": [...], "message": "..."} for multiple
        Raises:
            DeviceError for 0 matches
        """
        hold = _hold(duration)
        any_label = label or label_contains or label_prefix
        if not any_label and not identifier:
            raise DeviceError(
                "Either label/label_contains/label_prefix or identifier "
                "is required for tap-element",
                tool="quern",
            )

        # Android fast path: tap by native selector, skipping the full UI-tree
        # dump. dump_hierarchy() scrolls CoordinatorLayout/RecyclerView content
        # out of view on some screens (e.g. cache-detail), so resolving an
        # identifier via the tree can scroll the target away before the tap. A
        # native selector read finds the one element and a press at its centre taps it, with
        # no such side effect, and is faster. Restricted to unambiguous cases
        # (exact identifier/label, no type/value/substring filters); anything
        # else falls through to the dump-based path below.
        resolved_fast = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved_fast)
        # Declared before the Android fast path below, not just before the iOS
        # block: both of them swipe, and a caller has to be told about either.
        #
        # The platform goes in immediately, because a miss that never reaches
        # either sweep still produces a report -- an Android `tap_element` with
        # `value` set, or `identifier` plus `element_type`, skips the fast path
        # and is then skipped by the iOS block too. Without this it was handed
        # the iOS advice: "add `scrollable: true` to the screen's
        # knowledge-base entry", on a platform where no path reads that field.
        sweep: dict = {
            "attempted": False,
            "platform": "android" if self._is_android(resolved_fast) else "ios",
        }
        if (
            self._is_android(resolved_fast)
            and value is None
            and not label_contains
            and not label_prefix
            and not element_type
            and (identifier or label)
        ):
            backend = self._ui_backend(resolved_fast)
            # Moments after a change, confirm the target is at rest first
            # (#514): the dump path re-reads its position and the iOS path
            # settles, and this path had neither. Free otherwise.
            # A successful tap is itself a change, so a second tap within
            # 1.5s pays it too -- as on iOS. `skip_stability_check` skips it,
            # as it skips the iOS settle (review).
            since_change = time.monotonic() - self._last_ui_change.get(
                resolved_fast, float("-inf"))
            just_changed = not skip_stability_check and since_change < self._RECENT_CHANGE_S
            try:
                tapped = await backend.tap_by_selector(
                    resolved_fast, identifier=identifier, label=label, **hold,
                    confirm_rest=just_changed,
                )
            except BaseException:
                # Raised, so whether it pressed is unknown: stale (#879). Not a
                # finally: a deferred answer pressed nothing and keeps it.
                self._invalidate_ui_cache(resolved_fast)
                raise
            # More than one match, or matches it could not count, and nothing
            # pressed (#512). The dump path below decides, and answers
            # `ambiguous` with the candidates -- the same answer a call with
            # `element_type` gets. Not a miss, so no scroll.
            deferred = _selector_deferred(tapped)
            if deferred:
                if tapped.get("defer") == "vanished":
                    _FAST_PATH_NOTE.set(_VANISHED_NOTE)
                    self._invalidate_ui_cache(resolved_fast)  # read the tree afresh
                tapped = None
            # Not in the current view — auto-scroll to it and retry. Uses the
            # selector-based swipe loop (no dump_hierarchy), so it inherits the
            # no-dump-induced-scroll property of the fast path.
            # `is not False`, so unset keeps Android's existing behaviour.
            #
            # The tri-state below is scoped to iOS deliberately. This is the
            # no-tree-read fast path, and asking the knowledge base costs
            # exactly the tree read it exists to avoid -- so making Android
            # default-off here would either degrade it silently or make it slow.
            # The iOS sweep is the one that prompted #274. Android's
            # `scroll_into_view` swipes for real too and deserves the same
            # treatment; it needs a cheaper way to identify the screen first.
            if tapped is None and not deferred and scroll_to_find is not False:
                # Recorded even though the knowledge base is not consulted on
                # this path: the swipe is just as real, and a response saying
                # `attempted: False` after the device was swiped is the exact
                # defect this object exists to prevent, reintroduced on the
                # other platform.
                sweep["attempted"] = True
                try:
                    found = await backend.scroll_into_view(
                        resolved_fast, identifier=identifier, label=label, report=sweep,
                    )
                finally:
                    # It swiped, found or not, and a miss falls through to a
                    # tree read that must not come from the cache (#879).
                    self._invalidate_ui_cache(resolved_fast)
                if found is not None:
                    # Let the scroll settle before clicking -- a tap landing
                    # while the list is still coming to rest gets absorbed as a
                    # scroll-stop instead of a click (observed intermittently).
                    # The at-rest check below (#514) does that, reading the
                    # target until it stops, so the fixed 0.4s sleep that stood
                    # here goes (#515). It stays for a caller who turned the
                    # check off: a list coming to rest still swallows a tap.
                    if skip_stability_check:
                        await asyncio.sleep(0.4)
                    try:
                        tapped = await backend.tap_by_selector(
                            resolved_fast, identifier=identifier, label=label, **hold,
                            # The sweep just moved the screen -- unless the caller
                            # opted out, as for the first call (CodeRabbit).
                            confirm_rest=not skip_stability_check,
                        )
                    except BaseException:
                        # As the first: the sweep's invalidation is not enough,
                        # since a read meanwhile can have refilled it (#879).
                        self._invalidate_ui_cache(resolved_fast)
                        raise
                    if _selector_deferred(tapped):
                        if tapped.get("defer") == "vanished":
                            _FAST_PATH_NOTE.set(_VANISHED_NOTE)
                            self._invalidate_ui_cache(resolved_fast)  # read the tree afresh
                        tapped = None
            if tapped is not None:
                self._invalidate_ui_cache(resolved_fast)
                rest = tapped.pop("rest", None)
                result = {"status": "ok", "tapped": tapped}
                if rest is not None:
                    result["waited_for_rest_ms"] = rest["waited_ms"]
                    if not rest["settled"]:
                        # Pressed anyway, as the iOS settle does; the caller is
                        # told, since the tap may have reached what moved in.
                        # `warning`, singular, as every other tap_element
                        # warning is (review).
                        result["target_moving"] = True
                        result["warning"] = (
                            f"the target was still moving after "
                            f"{rest['waited_ms']}ms; it was tapped where "
                            f"uiautomator last found it, which may not be where "
                            f"it is now -- check the screen before relying on "
                            f"this tap.")
            # A tap that succeeded only *because* the screen scrolled has
            # moved the screen, and the caller cannot see that from
            # `status: ok` alone. Same defect as the Android branch reporting
            # `attempted: False` -- a gesture the caller cannot see -- on the
            # path where it is easiest to forget, because nothing went wrong.
            # Omitted entirely when no sweep ran, so a plain tap is unchanged.
                if sweep.get("attempted"):
                    result["scroll"] = _scroll_report(sweep, scroll_to_find)
                return result
            # Not found even after scrolling — fall through to the dump-based path.

        # Traditional path: fetch full UI tree
        filter_label = _effective_filter_label(label, label_contains, label_prefix)
        cache_hits_before = self._cache_hits
        depth_for = await self.resolve_udid(udid)
        read_depth = self._read_depth(depth_for, snapshot_depth)
        _begin_lookup()
        # The lookup itself may come from the tree push (#664, phase 2b); the
        # sweep and the miss's screen context below keep WDA's action depth.
        elements, resolved = await self.get_ui_elements(
            depth_for,
            filter_label=filter_label,
            filter_identifier=identifier,
            filter_type=element_type,
            source_timeout=source_timeout,
            snapshot_depth=self._read_depth(depth_for, snapshot_depth, lookup=True),
            deepen_on_miss=_deepen_allowed(snapshot_depth, deepen),
            lookup=True,
        )
        pushed = _READ_BY.get() == self.coredevice_ax.TOOL_NAME
        served_from_cache = self._cache_hits > cache_hits_before
        # A deep hit changes what is reported, never the depth of the reads
        # after it: escalating them sent the context read, the sweep and the
        # stability checks to the full depth -- an unfiltered deep /source on
        # a long list (#470 review).
        shallow_depth = read_depth
        deepened = _DEEPENED.get()
        deepen_tried = _DEEPEN_TRIED.get()
        deep_timed_out = _DEEP_TIMED_OUT.get()

        # Use shared search helper
        matches = find_element(
            elements, label=label, label_contains=label_contains,
            label_prefix=label_prefix, identifier=identifier,
            element_type=element_type, merged_labels=pushed,
        )
        if not matches and (web := await self._web_pages_on_miss(
                depth_for, filter_label=filter_label, filter_identifier=identifier,
                filter_type=element_type, source_timeout=source_timeout)) is not None:
            elements = web
            matches = find_element(
                elements, label=label, label_contains=label_contains,
                label_prefix=label_prefix, identifier=identifier,
                element_type=element_type)
        # Read now: a sweep below reads again, without the page search, and
        # would clear the report this is about.
        web_cut_short = not matches and self._web_search_incomplete()
        # Through WDA, a match is not yet a tap target: WDA reports every cell
        # of a table, on screen or not, and elements under the keyboard. Only
        # one whose centre is on screen and that XCUITest calls hittable is
        # tapped; the rest are treated as not found, so the sweep below (or the
        # not-found answer) handles them as it does on the accessibility tree,
        # where they are simply absent (F32).
        # Not for a pushed read: the push holds only what VoiceOver can reach --
        # nothing off screen, nothing under a toolbar -- so it is already the
        # reachable set, and asking WDA would start it for nothing (#664).
        unreachable: list[dict] = []
        if matches and not pushed and self._served_by_wda(resolved):
            matches, unreachable = await self._wda_reachable_only(resolved, matches)
        if not matches:
            # Nothing to tap: what follows is the sweep or the not-found report,
            # whose first read sets no depth of its own (#470 review).
            await self._done_with_deep_element(resolved, shallow_depth)
        elif deepened is not None:
            # The value check and the stability re-check look the element up
            # again at the session depth; the wrapper restores after the tap
            # (CodeRabbit, #474).
            _PENDING_RESTORE.set((resolved, shallow_depth))

        # iOS off-screen retry: on a tree-path miss, scroll the target into view
        # and retry. Android selector-misses are handled by the fast path above,
        # so this is scoped to iOS. Only exact label/identifier can be scrolled
        # to (scroll_to_element's contract); contains/prefix/type-only fall
        # through to not_found.
        all_elements: list[UIElement] | None = None
        # Tracked beside the elements, because identification is only honest
        # against the whole tree. `_all_elements_for_context` falls back to the
        # *filtered* list when the full read fails, and landmarks compared with
        # the target's own matches name a confident wrong screen -- the
        # scrollability path 40 lines down already refuses on this flag, and
        # this one has to refuse on it too.
        all_elements_complete: bool = True
        if (
            len(matches) == 0
            and not self._is_android(resolved)
            and (label or identifier)
        ):
            # Whether to sweep at all. Tri-state: an explicit True or False is
            # the caller's decision and is obeyed. Unset asks the knowledge
            # base, and sweeps only on a screen recorded as scrolling.
            #
            # The default used to be True, so a miss swiped a screen that could
            # not scroll -- twice, because "nothing moved going down" does not
            # distinguish an unscrollable screen from the bottom of a list, and
            # the second probe is the pull-to-refresh and sheet-dismiss drag.
            # Detecting it first is not possible: the tree quern reads exposes
            # interactive leaves, not containers, and Settings and Safari both
            # scroll while reporting no scroll container at all. So it is
            # recorded per screen instead of rediscovered per tap. See #274.
            should_sweep = scroll_to_find
            if should_sweep is None:
                # The full tree, which the not-found path below fetches anyway.
                # Doing it here instead pays for identification and that context
                # at once, and `identify_screen` needs no device read of its own.
                # After a timed-out deeper query WDA may still be walking; a
                # full read queued behind it times out in turn (#470 review).
                all_elements, complete = (elements, False) if deep_timed_out else (
                    await self._all_elements_for_context(
                        resolved, elements, filter_label, identifier, element_type,
                        snapshot_depth=read_depth, pushed=pushed,
                    ))
                all_elements_complete = complete
                if not complete:
                    # The full read failed and this is the *filtered* list --
                    # the target's matches, or nothing. Identifying against it
                    # would compare landmarks with a handful of elements and
                    # conclude "no known screen", which reads as "you have not
                    # recorded this" when the truth is "quern could not look".
                    hint, screen_name, why, candidates = None, None, "read_failed", None
                else:
                    hint, screen_name, why, candidates = self._scrollable_hint(
                        all_elements,
                    )
                should_sweep = hint is True
                sweep["screen"] = screen_name
                sweep["known_scrollable"] = hint
                sweep["why"] = why
                sweep["candidates"] = candidates
            if should_sweep:
                # The miss above is only authoritative if that read reached the
                # device. With the cache live it can be served from an entry up
                # to the TTL old, and an element that appeared in that window
                # would be skipped entirely if the scroll loop also declined to
                # look.
                sweep["attempted"] = True
                scrolled = await self._ios_scroll_to_element(
                    resolved, label=label, identifier=identifier, max_swipes=10,
                    # A pushed miss is the sweep's own kind of read now that it
                    # sweeps through the push (#678), so it is not taken again;
                    # read through WDA it proved nothing about WDA's tree
                    # (CodeRabbit on #672).
                    target_known_absent=not served_from_cache,
                    report=sweep, snapshot_depth=read_depth,
                    deepen=_deepen_allowed(snapshot_depth, deepen), pushed=pushed,
                )
                if scrolled is not None:
                    # Found by the sweep, which read through the push when the
                    # lookup did (#678): still the push's settled read, so
                    # nothing after this asks WDA. A sweep through WDA was
                    # never pushed (#664 phase 2b review).
                    # Found deep by the sweep: the checks below look it up
                    # again at the session depth, which the sweep left there;
                    # the wrapper puts the shallow depth back (#475 review).
                    deepened = _DEEPENED.get()
                    if deepened is not None and shallow_depth is not None:
                        _PENDING_RESTORE.set((resolved, shallow_depth))
                    # The sweep finds by label or identifier alone, so the
                    # element it lands on must still pass the type rule. It
                    # used to replace the matches unchecked: a Button request
                    # tapped a StaticText, and matched_via then reported the
                    # pairing spec §1.3 forbids as if it were an equivalence.
                    matches = find_element(
                        [scrolled], label=label, label_contains=label_contains,
                        label_prefix=label_prefix, identifier=identifier,
                        element_type=element_type,
                        # By the rule the pushed sweep found it by: a row's
                        # title matches its merged label (#685 review).
                        merged_labels=pushed,
                    )
                    if matches and not pushed and self._served_by_wda(resolved):
                        # On screen after the sweep is not the same as
                        # reachable: the keyboard or a sheet can still be
                        # over it. A pushed row is reachable already: the push
                        # holds only what VoiceOver can reach (#672).
                        matches, unreachable = await self._wda_reachable_only(
                            resolved, matches,
                        )
                # The tree moved, so context gathered before the sweep is stale.
                all_elements = None

        if len(matches) == 0:
            search_desc = (
                f"label='{label}'" if label
                else f"label_contains='{label_contains}'" if label_contains
                else f"label_prefix='{label_prefix}'" if label_prefix
                else f"identifier='{identifier}'"
            )
            if element_type:
                search_desc += f", type='{element_type}'"
            if all_elements is None:
                all_elements, all_elements_complete = (elements, False) if deep_timed_out else (
                    await self._all_elements_for_context(
                        resolved, elements, filter_label, identifier,
                        element_type, snapshot_depth=read_depth, pushed=pushed,
                    )
                )
            screen_context = _build_screen_context(all_elements)
            if all_elements_complete:
                # Only against the whole tree. On a failed full read this is
                # the filtered list, and identifying against it produces
                # "identified_as: null, confidence: none" -- "I looked and
                # recognised nothing" when nothing was looked at -- or worse, a
                # named match that is simply wrong, because a screen defined by
                # an absent landmark matches a list that is missing everything.
                screen_context.update(
                    await self._identify_for_miss(resolved, all_elements),
                )
            screenshot = await ui_lookup._capture_screenshot(
                self, resolved, "tap_not_found",
            )
            if screenshot:
                screen_context["screenshot"] = screenshot
            result = {
                "status": "not_found",
                "detail": f"No element found matching {search_desc}",
                "screen_context": screen_context,
                # Always present, and always says which of the three happened.
                # A swipe is a real gesture -- the upward sweep is the
                # pull-to-refresh and sheet-dismiss drag -- so a caller that
                # cannot see it acts next against a screen it does not know has
                # moved. And when no sweep ran, the reason decides the caller's
                # next move: retrying with `scroll_to_find=true` is worth it on
                # an unknown screen and worthless on one recorded as fixed.
                "scroll": _scroll_report(sweep, scroll_to_find),
            }
            # Only against the whole tree, for the reason given above.
            hint = self._web_hint_for(resolved, all_elements) if all_elements_complete else None
            if hint:
                result["web_content_hint"] = hint
                result["detail"] += f". {hint}"
            if web_cut_short:
                result["web_pages_note"] = WEB_CUT_SHORT_MISS_NOTE
                result["detail"] += f". {WEB_CUT_SHORT_MISS_NOTE}"
            if note := self.read_note():
                result["warning"] = note
            if pushed:
                # Swept or not: a pushed sweep reads the push too (#678).
                result["detail"] += PUSHED_MISS_DETAIL
            elif read_depth is not None and self._served_by_wda(resolved):
                # A shallow read is a reason something can be missing, so the
                # answer says how deep it looked and how to look deeper --
                # otherwise "not found" reads as "not there".
                result["snapshot_depth"] = read_depth
                result["detail"] += _depth_detail(
                    read_depth, tried=deepen_tried, timed_out=deep_timed_out,
                    opted_out=not deepen,
                )
            if unreachable:
                # Found, but not tappable -- a different fact from "not there",
                # and the one that decides what the caller does next.
                result["unreachable"] = unreachable
                result["detail"] = (
                    f"Found {search_desc}, but not where a tap can reach it: "
                    + "; ".join(u["why"] for u in unreachable)
                )
                if web_cut_short:
                    # Still true, and still the caller's to know: the page
                    # search ran out before the sweep, so a reachable copy on a
                    # page was not ruled out (CodeRabbit on #855).
                    result["detail"] += f". {WEB_CUT_SHORT_MISS_NOTE}"
            return result

        # One control and its own parts -- an icon, a title -- are one match.
        folded: list[UIElement] = []
        if len(matches) > 1:
            matches, folded = _fold_nested_matches(matches)

        # Several, on a simulator: drop the ones a tap could not reach before
        # calling it ambiguous (#816). With Settings' search open the root's
        # "Accessibility" row stays in the tree behind the suggestion of the
        # same name, and only the suggestion can be tapped.
        excluded: list[UIElement] = []
        marked: list[UIElement] | None = None
        narrowed = False
        if len(matches) > 1 and not pushed and self._checks_landing(resolved):
            matches, excluded, marked = await self._drop_occluded(resolved, matches)
            narrowed = len(matches) == 1

        if len(matches) == 1:
            el = matches[0]

            # A web element comes from the overlay, not the tree, so it gets its
            # own path: confirm it is still where it was read, then tap. The
            # stability re-fetch below cannot help here -- re-reading the tree
            # returns the same overlay, because the tree never saw the page.
            if (el.extra_attrs or {}).get("source") in ("web-inspector", "web-probe"):
                if not await self._web_element_still_there(resolved, el):
                    self._web_overlay.pop(resolved, None)
                    return {
                        "status": "not_found",
                        "reason": "stale_web_content",
                        "message": (
                            f"'{el.label}' was read from web content that has since "
                            "moved, been covered or navigated away. The stale "
                            "elements have been dropped; call get_web_content again "
                            "to re-read the page."
                        ),
                    }
                cx, cy = get_tap_point(el)
                # A transition still running swallows a tap on web content as
                # surely as on native; the position check above cannot see it.
                web_settled_ms = None
                if self._checks_landing(resolved) and not skip_stability_check:
                    web_settled_ms = await self._settle_if_just_changed(resolved)
                try:
                    await self._input_backend(resolved).tap(resolved, cx, cy, **hold)
                finally:
                    self._invalidate_ui_cache(resolved)  # it may have landed (#879)
                result = {
                    "status": "ok",
                    "tapped": {
                        "type": el.type, "label": el.label,
                        "x": cx, "y": cy,
                        "source": (el.extra_attrs or {}).get("source"),
                    },
                }
                if web_settled_ms is not None:
                    result["waited_for_settle_ms"] = web_settled_ms
                _note_collapsed(result, folded)
                _note_excluded(result, excluded)
                _note_equivalence(result, element_type, el)
                _note_deepened(result, deepened, shallow_depth)
                if sweep.get("attempted"):
                    result["scroll"] = _scroll_report(sweep, scroll_to_find)
                return result

            # Value check for switches/toggles: skip tap if already in desired state
            if value is not None and not el.value and self._served_by_wda(resolved):
                # WDA's element query carries no values, so the match read
                # here has none -- and treating that as "not set" taps a switch
                # that may already be on, toggling it off (F36). Ask for the
                # attribute itself; if even that cannot be read, refuse rather
                # than guess, since a guess flips real state.
                read = await self.wda_client.element_value(
                    resolved, identifier=el.identifier, label=el.label or None,
                    center=get_center(el),
                )
                if read is None:
                    raise DeviceError(
                        f"Could not read the current value of "
                        f"{el.label or el.identifier!r} through WDA, so a "
                        f"value-aware tap cannot tell whether it is already "
                        f"{value!r}. Tap without value= to toggle it.",
                        tool=self._backend_name(resolved),
                    )
                el = el.model_copy(update={"value": read})
            if value is not None:
                current_value = el.value or ""
                if current_value == value:
                    result = {
                        "status": "already_set",
                        "value": current_value,
                        "element": {
                            "label": el.label,
                            "type": el.type,
                            "identifier": el.identifier,
                        },
                    }
                    _note_collapsed(result, folded)
                    _note_excluded(result, excluded)
                    return result

            cx, cy = get_tap_point(el)

            # Home indicator obstruction check: if the element's tap point
            # falls in the bottom safe area (home indicator zone), try to
            # scroll it into view before tapping.
            screen_height = self._get_screen_height_from_elements(elements)
            screen_width = self._get_screen_width_from_elements(elements)
            # A filtered element list may not include the Application
            # element, in which case the height is unknown and the
            # home-indicator check below is skipped rather than guessed. The
            # per-model table that used to answer here was wrong for every
            # model it listed (#210) and has been removed.
            screen_width = screen_width or 393
            if screen_height and self._is_obscured_by_home_indicator(el, screen_height):
                logger.info(
                    "tap_element: element '%s' obscured by home indicator — scrolling into view",
                    el.label or el.identifier,
                )
                scrolled_el = await self._scroll_element_into_view(
                    resolved, label, label_contains, label_prefix,
                    identifier, element_type,
                    screen_height, screen_width, pushed=pushed,
                )
                if scrolled_el is not None:
                    el = scrolled_el
                    cx, cy = get_tap_point(el)
                else:
                    logger.warning(
                        "tap_element: scroll-into-view failed for '%s' (fixed-position). "
                        "Tapping at original coordinates.",
                        el.label or el.identifier,
                    )

            # Stability check: ensure element has stopped moving/animating
            # Skip for static elements (tab bars, nav bars) to avoid expensive tree fetches
            unsettled_ms: int | None = None
            # Not after a pushed read: the push reader answers only once the
            # device has stopped sending changes (or with the newest complete
            # tree after its settle bound), so the read is already the settled
            # screen, and a second ~2 s read would only repeat it (#664).
            if not skip_stability_check and not pushed:
                # Get initial position
                initial_frame = el.frame
                await asyncio.sleep(0.1)

                async def recheck() -> list[UIElement]:
                    """The element again, uncached. Found only deep: re-queried
                    there, the session still at that depth, with no /source
                    fallback -- a shallow miss would fall back to an unfiltered
                    read that cannot see it either. Both re-checks use this
                    (CodeRabbit, #474)."""
                    if deepened is not None:
                        found, _ = await self._wda_direct_query(
                            resolved, label=filter_label, identifier=identifier,
                            element_type=element_type,
                        )
                        return found
                    found, _ = await self.get_ui_elements(
                        resolved,
                        use_cache=False,
                        filter_label=filter_label,
                        filter_identifier=identifier,
                        filter_type=element_type,
                        snapshot_depth=read_depth,
                    )
                    return found

                # Re-fetch UI and find element again (bypass cache to detect changes!)
                elements_check = await recheck()

                matches_check = find_element(
                    elements_check, label=label,
                    label_contains=label_contains,
                    label_prefix=label_prefix,
                    identifier=identifier,
                    element_type=element_type,
                )

                # Folded as the first read was, or a part listed before its
                # control is taken for the target (#490 review, CodeRabbit).
                matches_check, _ = _fold_nested_matches(matches_check)
                def gone_again() -> dict:
                    """The fast path saw the target vanish, and a re-check finds
                    it gone too: pressing where an earlier read put it would
                    tap whatever is there now, and answer ok (CodeRabbit)."""
                    result = {
                        "status": "not_found",
                        "detail": (f"'{el.label or el.identifier or el.type}' moved or "
                                   "vanished while quern looked for it, and is not on "
                                   "screen now -- read the screen and try again"),
                    }
                    if sweep.get("attempted"):
                        result["scroll"] = _scroll_report(sweep, scroll_to_find)
                    return result

                def lost_among(fresh: list[UIElement]) -> dict:
                    """A target chosen from several moved, and a fresh read
                    cannot say which of its matches it is now: tapping the
                    first would be a guess (CodeRabbit on #838)."""
                    result = {
                        "status": "ambiguous",
                        "matches": [{"label": m.label, "type": m.type,
                                     "identifier": m.identifier} for m in fresh],
                        "message": (f"'{el.label or el.identifier or el.type}' moved "
                                    "while quern looked for it, and a fresh read could "
                                    "not tell which match it is now -- read the screen "
                                    "and try again"),
                    }
                    _note_excluded(result, excluded)
                    return result

                async def follow(fresh: list[UIElement],
                                 chosen: UIElement) -> list[UIElement] | dict:
                    """`fresh`, or for a target chosen from several only the
                    one it is -- or the answer to give when it is gone or
                    cannot be told apart."""
                    if not narrowed:
                        return fresh
                    kept = await self._still_chosen(resolved, fresh, chosen)
                    if kept is None:
                        return lost_among(fresh)
                    return kept or gone_again()

                followed = await follow(matches_check, el)
                if isinstance(followed, dict):
                    return followed
                matches_check = followed

                vanished = _FAST_PATH_NOTE.get() == _VANISHED_NOTE
                if not matches_check and vanished:
                    return gone_again()
                if matches_check:
                    # Check if position changed (element is animating)
                    current_frame = matches_check[0].frame
                    if current_frame != initial_frame:
                        logger.debug(
                            "Element position changed (animating), waiting for stability: %s -> %s",
                            initial_frame, current_frame
                        )

                        # The element is known to be moving, so wait for it to
                        # stop rather than guessing how long that takes. If it
                        # never stops the tap still goes ahead -- the position
                        # is re-read below either way, and refusing would make
                        # any screen with an animation untappable.
                        stability = await self.wait_for_settle(udid=resolved, timeout=3.0)
                        if not stability["settled"]:
                            logger.info(
                                "tap_element: screen never settled (%s) — tapping "
                                "the last known position",
                                stability.get("reason"),
                            )

                        # Re-fetch one more time to get final position (bypass cache again)
                        elements_final = await recheck()

                        matches_final = find_element(
                            elements_final, label=label,
                            label_contains=label_contains,
                            label_prefix=label_prefix,
                            identifier=identifier,
                            element_type=element_type,
                        )
                        matches_final, _ = _fold_nested_matches(matches_final)
                        followed = await follow(matches_final, matches_check[0])
                        if isinstance(followed, dict):
                            return followed
                        matches_final = followed
                        if not matches_final and vanished:
                            return gone_again()
                        if matches_final:
                            # Still moving if the target itself moved between
                            # the read before the wait and the one after -- a
                            # check on the target, not the whole screen, so a
                            # spinner elsewhere or a capture that failed does
                            # not count, and a whole-screen settle that was
                            # fooled still does (#529, review). Said on the
                            # answer, not only the log: a bare ok hid it.
                            if matches_final[0].frame != current_frame:
                                unsettled_ms = round(stability.get("elapsed_ms") or 0)
                            el = matches_final[0]
                        else:
                            # Not found again: tap where it was last seen, the
                            # re-check -- not the first read, which the
                            # re-check already showed was out of date (review).
                            # One with no frame has no point to tap: say it
                            # moved or left, not an error (CodeRabbit).
                            if not matches_check[0].frame:
                                return gone_again()
                            el = matches_check[0]
                        cx, cy = get_tap_point(el)

            settled_ms = None
            # A phone read through its tree push can ask the phone what is at
            # the point too (#664): a tap there answered ok for an overlay's.
            # Not the settle wait, which would read through WDA.
            if self._checks_landing(resolved) or pushed:
                if not skip_stability_check and not pushed:
                    settled_ms = await self._settle_if_just_changed(resolved)
                _LANDING_UNCHECKED.set(None)
                obstruction = await self._obstruction(resolved, el, cx, cy, pushed=pushed)
                if obstruction is not None:
                    # Not tapped: what is there would take the tap. Reported
                    # rather than tapped through -- that answered "ok" for a
                    # tap a menu item, a bar or nothing at all received.
                    result = {
                        "status": "obstructed",
                        "target": {"label": el.label, "type": el.type,
                                   "identifier": el.identifier, "x": cx, "y": cy},
                        **obstruction,
                    }
                    _note_collapsed(result, folded)
                    _note_excluded(result, excluded)
                    if settled_ms is not None:
                        result["waited_for_settle_ms"] = settled_ms
                    if unsettled_ms is not None:
                        result["target_moving"] = True
                        result["waited_for_rest_ms"] = unsettled_ms
                    if unsettled_ms is not None and result.get("reason") == "covered":
                        # Not covered: the target never held still, so its last
                        # frame no longer has it under the point (#529). Said
                        # as that, or the detail sends the caller to scroll or
                        # dismiss something that is not there (review). An
                        # off-screen refusal keeps its own reason and remedy
                        # -- nothing covers it (CodeRabbit).
                        result["reason"] = "moving"
                        result["detail"] = (
                            f"'{el.label or el.identifier or el.type}' was still moving "
                            f"after {unsettled_ms}ms, and where it was last read "
                            f"{covering_name(result)} is now: not tapped. Wait for it to "
                            f"stop, then read the screen and tap again.")
                    if sweep.get("attempted"):
                        result["scroll"] = _scroll_report(sweep, scroll_to_find)
                    return result

            # Another control holding the point, layered with the target: the
            # push cannot say which is on top, so the tap goes ahead and says
            # whether the screen changed (#781's dropped-phone run).
            shared: list[UIElement] = []
            shared_before: tuple | None = None
            if pushed:
                cached = self._ui_cache.get(resolved)
                screen = (cached[0] if cached and self._ui_cache_backend.get(resolved)
                          == self.coredevice_ax.TOOL_NAME else None)
                shared = _sharing_the_point(el, cx, cy, screen)
                if shared:
                    shared_before = await self._frame_for_check(resolved)

            try:
                await self._input_backend(resolved).tap(resolved, cx, cy, **hold)
            finally:
                self._invalidate_ui_cache(resolved)  # UI changed, or may have (#879)

            # Future enhancement: Post-tap verification
            # if verify_disappears:
            #     await asyncio.sleep(0.2)
            #     elements_verify, _ = await self.get_ui_elements(resolved)
            #     matches_verify = find_element(
            #         elements_verify, label=label,
            #         identifier=identifier, element_type=element_type,
            #     )
            #     if matches_verify:
            #         logger.warning("Element still present after tap, may have failed")
            #         # Could retry here if retry_attempts > 1

            result = {
                "status": "ok",
                "tapped": {
                    "label": el.label,
                    "type": el.type,
                    "identifier": el.identifier,
                    "x": cx,
                    "y": cy,
                },
            }
            if value is not None:
                result["previous_value"] = el.value or ""
                result["requested_value"] = value
            if settled_ms is not None:
                result["waited_for_settle_ms"] = settled_ms
            if unsettled_ms is not None:
                # The same fields Android's fast path answers with (#514).
                result["target_moving"] = True
                result["waited_for_rest_ms"] = unsettled_ms
                result["warning"] = (
                    f"The target was still moving after {unsettled_ms}ms; it was "
                    f"tapped where it was last read, which may not be where it is "
                    f"now -- check the screen before relying on this tap.")
            if shared:
                await self._note_shared_point(resolved, result, el, cx, cy, shared,
                                              shared_before)
            if unchecked := _LANDING_UNCHECKED.get():
                _LANDING_UNCHECKED.set(None)
                result["landing_unchecked"] = True
                result["warning"] = (f"{result['warning']} {unchecked}"
                                     if result.get("warning") else unchecked)
            _note_collapsed(result, folded)
            _note_excluded(result, excluded)
            _note_equivalence(result, element_type, el)
            _note_merged_label(result, label, el, pushed)
            _note_deepened(result, deepened, shallow_depth)
            if sweep.get("attempted"):
                result["scroll"] = _scroll_report(sweep, scroll_to_find)
            return result

        # A failed tap is never retried here (#74). A tap that timed out may
        # still have landed, and a second one acts twice -- a row opened and
        # closed again, a toggle back where it started -- which reads as
        # success. `CommandOutcomeUnknownError.changes_state` is the rule.

        # Multiple matches — return ambiguous
        match_list = []
        for i, el in enumerate(matches):
            entry: dict = {
                "label": el.label,
                "type": el.type,
                "identifier": el.identifier,
            }
            if el.frame:
                cx, cy = get_center(el)
                entry["center_x"] = cx
                entry["center_y"] = cy
            if marked is not None and i < len(marked) and marked[i].occluded is not None:
                # Checked: which of them a tap would reach (#816). Unset is
                # could-not-tell, as on get_ui_tree occlusion=true.
                entry["occluded"] = marked[i].occluded
                if marked[i].occluded_by is not None:
                    entry["occluded_by"] = marked[i].occluded_by
            match_list.append(entry)

        result = {
            "status": "ambiguous",
            "matches": match_list,
            "message": (
                f"Found {len(matches)} matches, "
                "specify element_type or identifier to narrow"
            ),
        }
        # Android's sweep can find a name below the fold and only then learn
        # it is ambiguous (#512): the swipe happened, so say so (review).
        if sweep.get("attempted"):
            result["scroll"] = _scroll_report(sweep, scroll_to_find)
        return result

    async def wait_for_settle(
        self,
        udid: str | None = None,
        timeout: float = 10.0,
    ) -> dict:
        """Wait until the screen stops changing.

        The answer no sleep can give: the same screen settles in a fraction of a
        second when cached and takes arbitrarily longer on a cold load, so a
        constant is always both too long and too short.
        """
        from server.device.settle import wait_settled

        resolved = await self.resolve_udid(udid)

        async def capture() -> bytes | None:
            try:
                # Raw, not the processed screenshot: this decodes and downscales
                # each frame itself, so paying to resize and re-encode first is
                # ~62ms of waste on a ~114ms capture, three times per wait.
                return await self.raw_screenshot(resolved)
            except Exception:
                logger.debug("settle: screenshot failed", exc_info=True)
                return None

        result = await wait_settled(capture, timeout=timeout)
        return {
            "settled": result.settled,
            "elapsed_ms": round(result.elapsed_ms, 1),
            "frames": result.frames,
            "last_change": (round(result.last_change, 5)
                            if result.last_change is not None else None),
            "reason": result.reason,
            "udid": resolved,
        }

    async def swipe(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration: float = 0.5,
        udid: str | None = None,
        edge: str | None = None,
        press: float = 0.0,
        hold: float = 0.0,
    ) -> str:
        """Swipe gesture. Returns the resolved udid.

        With `edge`, a swipe from that screen edge -- back, home, Control
        Centre, the notification shade (#251). It must start at the edge, on
        every backend, so it means the same thing on each.

        With `press`, the finger is held down at the start that many seconds
        before it moves: a press-then-drag, which drag-and-drop and reordering
        need and a plain swipe is not (#769). With `hold`, it rests still at
        the end before it lifts: a drag held at the screen edge, so the page
        turns under it, or a scroll that stops where the finger does. A
        backend that cannot hold still at either end (`press_drag`) refuses
        rather than sending a swipe that does something else.
        """
        if edge is not None:
            gestures.check_edge(edge)
        resolved = await self.resolve_udid(udid)
        backend = self._input_backend(resolved)
        name = getattr(backend, "TOOL_NAME", type(backend).__name__)
        if edge is not None and getattr(backend, "edge_swipes", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"the {name} backend cannot send an edge swipe: a swipe from the edge "
                f"of a simulator is only the system's when the event says so, and "
                f"{name} has no way to (#251)", tool=name)
        # An iOS simulator takes an edge swipe only from an event flagged as
        # one, which only sim-bridge sets: WDA driving a simulator would drag
        # from the edge, answer ok, and nothing would happen (review).
        if (edge is not None and self._device_type(resolved) == DeviceType.SIMULATOR
                and getattr(backend, "edge_flag", False) is not True):
            raise DeviceOperationUnsupportedError(
                f"an edge swipe on a simulator needs sim-bridge, which flags the event "
                f"as one; the {name} backend cannot (#251)", tool=name)
        if (press or hold) and getattr(backend, "press_drag", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"the {name} backend cannot hold a finger still before or after it "
                f"drags, so a swipe with press or hold would arrive as an ordinary "
                f"one", tool=name)
        await self._warn_if_input_is_suppressed(resolved)
        extra: dict = {"edge": edge} if edge is not None else {}
        if press:
            extra["press"] = float(press)
        if hold:
            extra["hold"] = float(hold)
        try:
            await backend.swipe(resolved, start_x, start_y, end_x, end_y, duration, **extra)
        finally:
            # UI changed, and a swipe that raised may have landed (#879).
            self._invalidate_ui_cache(resolved)
        return resolved

    async def gesture(
        self,
        kind: str,
        *,
        x: float | None = None,
        y: float | None = None,
        label: str | None = None,
        identifier: str | None = None,
        element_type: str | None = None,
        scale: float | None = None,
        degrees: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        distance: float | None = None,
        angle: float | None = None,
        duration: float | None = None,
        count: int | None = None,
        interval: float | None = None,
        udid: str | None = None,
    ) -> dict:
        """Pinch, rotate, two-finger pan, double tap or two-finger tap (#252).

        Centred on (x, y), or on the element `label` / `identifier` names.
        The geometry is laid out by `server.device.gestures`; the backend only
        moves fingers, and one that cannot move several at once refuses rather
        than sending one -- a pinch that silently arrives as a drag is worse
        than a refusal.

        Returns where the fingers went, so a caller that asked for a scale or
        an angle can see what was sent: a recogniser reports a little less,
        since it starts measuring only once the fingers pass its threshold.
        """
        params = {"scale": scale, "degrees": degrees, "dx": dx, "dy": dy,
                  "distance": distance, "angle": angle, "duration": duration,
                  "count": count, "interval": interval}
        if (x is None) != (y is None):
            raise InvalidDeviceRequestError(
                "a gesture at a point needs both x and y", tool="quern")
        has_point = x is not None
        has_target = bool(label or identifier)
        if has_point == has_target:
            raise InvalidDeviceRequestError(
                "a gesture needs x and y, or the label or identifier of the element "
                "to centre it on -- one of the two, not both", tool="quern")
        # Every argument is checked before a device is looked for: a bad scale
        # is a fact about the call, whatever is plugged in.
        gestures.plan(kind, 0.0, 0.0, **params)

        resolved = await self.resolve_udid(udid)
        # As a tap or swipe is chosen: over CoreDevice HID on a phone it
        # serves, which falls back to WDA only for what it cannot send. By
        # `_ui_backend`, every gesture on an iOS 27 phone went to WDA (#769).
        backend = self._input_backend(resolved)
        name = getattr(backend, "TOOL_NAME", type(backend).__name__)
        if getattr(backend, "multitouch", False) is not True:
            raise DeviceOperationUnsupportedError(
                f"{kind} needs several fingers at once, and the {name} backend cannot "
                f"send them. Multi-finger gestures are implemented for iOS simulators "
                f"(sim-bridge), physical iPhones (CoreDevice HID on iOS 27, WDA before) "
                f"and Android (#252).", tool=name)
        await self._warn_if_input_is_suppressed(resolved)

        element = None
        if has_target:
            element, resolved = await self.get_element(
                label=label, identifier=identifier, element_type=element_type, udid=resolved)
            frame = element.get("frame")
            if not frame:
                # A match with no frame -- a duplicate the tree lists without
                # geometry -- has no centre. It raised a TypeError, a bare 500.
                raise InvalidDeviceRequestError(
                    f"the element matching {label or identifier!r} has no frame, so a "
                    f"gesture cannot be centred on it; pass x and y", tool=name)
            x = frame["x"] + frame["width"] / 2
            y = frame["y"] + frame["height"] / 2
        defaults: dict = {}
        if hasattr(backend, "gesture_defaults"):
            defaults = dict(await backend.gesture_defaults(resolved))
        warning = defaults.pop("warning", None)
        laid_out = gestures.plan(kind, float(x), float(y), **defaults, **params)
        try:
            carried = await backend.perform_gesture(resolved, laid_out)
        finally:
            # UI changed, and a gesture that raised may have landed (#879).
            self._invalidate_ui_cache(resolved)
        if isinstance(carried, str):
            name = carried                  # HID, or the WDA it fell back to

        result = {"udid": resolved, "gesture": kind, "backend": name,
                  "center": [round(float(x), 1), round(float(y), 1)], **laid_out.geometry()}
        if warning:
            result["warnings"] = [warning]
        if element is not None:
            result["element"] = {k: element.get(k) for k in
                                 ("label", "identifier", "type", "frame", "match_count")
                                 if element.get(k) is not None}
        return result

    async def press_button(self, button: str, udid: str | None = None) -> str:
        """Press a hardware button. Returns the resolved udid."""
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        try:
            await self._input_backend(resolved).press_button(resolved, button)
        finally:
            # Home, lock, volume: the screen changed (and a tap straight after
            # a Home press lands mid-transition), so the cached tree is stale.
            # So too after a press that raised, which may have landed (#879).
            self._invalidate_ui_cache(resolved)
        return resolved

    #: How long a Home press on a simulator has to bring SpringBoard to the
    #: front of sim-bridge's reads. Measured on an iOS 27.2 simulator (#808):
    #: reads showed the app that left for ~0.9 s after the press returned,
    #: and past 2 s on one just booted, so the launch check's 3 s.
    HOME_FRONT_TIMEOUT_S = 3.0
    HOME_FRONT_INTERVAL_S = 0.1

    async def home_in_front(self, udid: str) -> bool | None:
        """After a Home press: did sim-bridge's reads reach SpringBoard?

        True once a read shows SpringBoard in front; False when every read
        that could tell showed an app until the deadline; None where no read
        could tell -- not a simulator, or a backend that does not name the
        process it read (only sim-bridge does). Until it is True, a read
        returns the app that left, so a tap aimed from one lands on the home
        screen and reports success (#808).
        """
        if self._is_android(udid) or self._is_physical(udid):
            return None
        deadline = time.monotonic() + self.HOME_FRONT_TIMEOUT_S
        seen_app = False
        while True:
            try:
                elements, _ = await self.get_ui_elements(
                    udid, use_cache=False, filter_type="Application",
                    probe_containers=False,
                )
            except Exception:    # noqa: BLE001 - a read that fails is not a verdict
                elements = None
            # A read with no root (mid-transition, or empty) says nothing.
            if elements and any(e.type == "Application" for e in elements):
                front = front_process(elements)
                if front is None:
                    if not seen_app:
                        # The backend does not say whose tree it read:
                        # asking again will not change that.
                        return None
                    # It did a moment ago, so the backend changed mid-poll
                    # (sim-bridge to idb): this read says nothing, and the
                    # app seen earlier is no verdict before the deadline.
                elif front["springboard"]:
                    return True
                else:
                    seen_app = True
            if time.monotonic() >= deadline:
                return False if seen_app else None
            await asyncio.sleep(self.HOME_FRONT_INTERVAL_S)

    async def screenshot_annotated(
        self,
        udid: str | None = None,
        scale: float = 0.5,
        quality: int = 85,
        grid: int | None = None,
    ) -> tuple[bytes, str]:
        """Capture an annotated screenshot with accessibility overlays.

        Returns (image_bytes, media_type).
        """
        resolved = await self.resolve_udid(udid)
        if self._is_android(resolved):
            raw_png = await self.adb.screenshot(resolved)
        elif self._is_physical(resolved):
            raw_png = await self.pmd3.screenshot(
                resolved, os_version=self.wda_client._device_os_versions.get(resolved))
        else:
            display = await self._lit_display(resolved)
            raw_png = await self.simctl.screenshot(resolved, display=display)
        elements, _ = await self.get_ui_elements(resolved)
        return annotate_screenshot(raw_png, elements, scale=scale, quality=quality, grid=grid)
