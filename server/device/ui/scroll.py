"""Scrolling an element into view, and the sweep that finds one off screen.

`scroll_to_element`, the iOS sweep (`_ios_scroll_to_element`) and the
simpler scroll that brings an element clear of the screen's edges.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, cast

from server.device.ui import lookup as ui_lookup
from server.device.ui.hit_testing import (
    _TREE_FRESH_S,
)
from server.device.ui.lookup import (
    _DEEP_TIMED_OUT,
    _DEEPEN_TRIED,
    _DEEPENED,
    _READ_BY,
    DEEP_QUERY_TIMEOUT,
    PUSHED_MISS_DETAIL,
    _begin_lookup,
    _deepen_allowed,
    _depth_detail,
    _effective_filter_label,
)
from server.device.ui.safari import (
    _SAFARI_BAR_REACH,
    _SAFARI_MIN_DRAG,
    _SAFARI_SLOP_ABOVE,
    _SAFARI_SLOP_BELOW,
    _outside_viewport,
    _safari_bars,
    _safari_side,
)
from server.device.ui.scroll_geometry import (
    _FOOTER_DRAG_MARGIN,
    _footer,
    _footer_key,
    _header_bottom,
    _sweep_drag,
)
from server.device.ui_elements import (
    find_element,
    get_tap_point,
)
from server.models import (
    DeviceError,
    UIElement,
)

if TYPE_CHECKING:
    from PIL.Image import Image

    #: What a sweep read compares between swipes: the tree's fingerprint, or
    #: through WDA a frame of the screen (None when one could not be taken).
    _Fingerprint = dict[tuple, list[tuple]]
    _Reading = _Fingerprint | Image | None

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


_INDEXED = re.compile(r"(.*?)(\d+)")


def _index_direction(identifier: str | None, fingerprint: object) -> bool | None:
    """True when an indexed row lies below the numbered rows on screen, False
    above them, None when that cannot be told.

    `row_3` against `row_140`..`row_152` is above. It takes an identifier
    ending in a number and at least two on screen with the same prefix, and
    the target outside their range; inside it, or with nothing to compare, the
    sweep stays blind. `fingerprint` is the sweep's, keyed (type, id, label);
    a WDA read's is a frame, and says nothing.
    """
    if not identifier or not isinstance(fingerprint, dict):
        return None
    m = _INDEXED.fullmatch(identifier)
    if not m:
        return None
    prefix, wanted = m.group(1), int(m.group(2))
    seen = []
    for key in fingerprint:
        ident = key[1] if isinstance(key, tuple) and len(key) > 1 else ""
        n = _INDEXED.fullmatch(ident or "")
        if n and n.group(1) == prefix:
            seen.append(int(n.group(2)))
    if len(seen) < 2:
        return None
    if wanted > max(seen):
        return True
    if wanted < min(seen):
        return False
    return None


class ScrollMixin:
    """Scrolling an element into view, and the sweep that finds one off screen.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    # Top safe inset (status bar / navigation bar). The iOS accessibility tree
    # includes elements that have scrolled *under* the top chrome — they carry
    # real, in-bounds frames but aren't visible or tappable. scroll_to_element
    # treats a target whose top edge is above this inset as not-yet-in-view.
    _TOP_SAFE_INSET = 50  # points

    # Where a sweep swipe may start. The chrome a drag must not begin on is a
    # fixed number of points on every device, while the endpoints below are
    # fractions of the screen, so a fraction that clears the chrome on a tall
    # phone lands on it on a short one.
    #
    # Measured: on an 874pt screen the fixture app's header band runs y=62..116,
    # and 0.13 * 874 = 114 is inside it. Every upward sweep swipe began on the
    # header, moved nothing, and the sweep reported the list unscrollable and
    # gave up after two swipes -- from the bottom of a 200-row list, with the
    # target 180 rows above. A status bar and a large-title navigation bar come
    # to about 140pt together, which clears it.
    _TOP_CHROME_CLEARANCE = 140  # points

    # The same at the other end: a tab bar (49) over a home indicator (34),
    # with a margin. This one is arithmetic rather than measured -- 0.88 * 667
    # on an SE-sized screen is 3pt inside a standard tab bar.
    _BOTTOM_CHROME_CLEARANCE = 100  # points

    # Maximum scroll-into-view attempts before giving up
    _MAX_SCROLL_ATTEMPTS = 3

    async def _scroll_element_into_view(
        self,
        resolved: str,
        label: str | None,
        label_contains: str | None,
        label_prefix: str | None,
        identifier: str | None,
        element_type: str | None,
        screen_height: float,
        screen_width: float = 393,
        pushed: bool = False,
    ) -> UIElement | None:
        """Scroll an obscured element into the tappable area.

        Performs a small upward swipe, re-fetches the element, and checks
        whether it moved. If it moved into the safe zone, returns the updated
        element. If it didn't move (fixed-position element), returns None
        to signal the caller that scrolling won't help.

        Over CoreDevice when the caller looked the element up in the push
        (#678): swiped over HID, and found again by the push's rule.
        """
        backend = self.coredevice_input if pushed else self._ui_backend(resolved)
        safe_bottom = screen_height - self._HOME_INDICATOR_INSET
        scroll_amount = 100  # points to scroll per attempt
        mid_x = screen_width / 2

        filter_lbl = _effective_filter_label(label, label_contains, label_prefix)

        for attempt in range(self._MAX_SCROLL_ATTEMPTS):
            # Get element position before scroll
            elements_before, _ = await self.get_ui_elements(
                resolved, use_cache=False,
                filter_label=filter_lbl, filter_identifier=identifier,
                filter_type=element_type, lookup=pushed,
            )

            matches_before = find_element(
                elements_before, label=label,
                label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
                merged_labels=pushed,
            )
            if not matches_before:
                return None

            before_frame = matches_before[0].frame
            _, before_cy = get_tap_point(matches_before[0])

            # Already in safe zone?
            if before_cy <= safe_bottom:
                return matches_before[0]

            # Swipe up (start lower, end higher)
            swipe_start_y = screen_height * 0.7
            swipe_end_y = swipe_start_y - scroll_amount
            own = _sweep_drag(backend)
            try:
                await backend.swipe(
                    resolved, mid_x, swipe_start_y, mid_x, swipe_end_y,
                    scroll_amount / own[0] if own else 0.3,
                    **({"hold": own[1]} if own else {}),
                )
            finally:
                self._invalidate_ui_cache(resolved)  # it may have landed (#879)

            # Re-fetch and check
            elements_after, _ = await self.get_ui_elements(
                resolved, use_cache=False,
                filter_label=filter_lbl, filter_identifier=identifier,
                filter_type=element_type, lookup=pushed,
            )

            matches_after = find_element(
                elements_after, label=label,
                label_contains=label_contains, label_prefix=label_prefix,
                identifier=identifier, element_type=element_type,
                merged_labels=pushed,
            )
            if not matches_after:
                return None

            after_frame = matches_after[0].frame

            # Did the element move? If not, it's fixed — scrolling won't help
            if after_frame == before_frame:
                logger.info("scroll-into-view: element did not move (fixed-position), aborting")
                return None

            _, after_cy = get_tap_point(matches_after[0])
            if after_cy <= safe_bottom:
                logger.info(
                    "scroll-into-view: success after %d attempt(s) (y: %.1f -> %.1f)",
                    attempt + 1, before_cy, after_cy,
                )
                return matches_after[0]

            logger.info(
                "scroll-into-view attempt %d: element moved (y: %.1f -> %.1f) but still obscured",
                attempt + 1, before_cy, after_cy,
            )

        logger.warning(
            "scroll-into-view: failed after %d attempts", self._MAX_SCROLL_ATTEMPTS,
        )
        return None

    #: Wall-clock ceiling for one scroll sweep, whatever the swipe budget says.
    #:
    #: A swipe count is not a time bound: the same 75 steps cost 25s or 500s
    #: depending on what a tree read costs on the day, and #84 produced sweeps
    #: of 413s and 523s against a caller that had given up at 180s. Past a
    #: couple of minutes the answer is worthless anyway -- the screen it
    #: describes has moved on -- so spending longer only occupies a device
    #: someone else is waiting for.
    _SCROLL_DEADLINE_S = 120.0

    #: How long a sweep swipe keeps the finger down before lifting. 0.15s was
    #: enough to stop the fling entirely on iOS 18.6; see doSwipe in
    #: sim-bridge.swift.
    _SWIPE_HOLD_S = 0.15

    #: Through WDA, the share of the content area's pixels that must change
    #: across a swipe for the list to count as having moved (#475). Measured:
    #: a swipe that moved a list changed 0.038-0.12 on a simulator and
    #: 0.32-0.40 on an iPhone 11; a swipe at either end, 0 -- except a pull at
    #: the top of Settings, which changes 0.0051 (simulator) and 0.0017 (phone)
    #: with the list not moving. Below that, the sweep read the top of Settings
    #: as movement on every pull and spent its whole budget there.
    #:
    #: Not higher: a sparse list moves less. Review measured 1.10% for a page
    #: of text-only rows shifted by whole rows and 1.16% for a list in a 200pt
    #: region, and a real move read as none turns the sweep round mid-list --
    #: a wrong answer, where a pull read as a move only costs swipes. So this
    #: sits between the two, nearer the artefact. A list of identical rows
    #: shifted by exactly whole rows still reads as unmoved (0%); nothing in
    #: a frame can tell those apart.
    _SWEEP_FRAME_MOVED = 0.008

    #: Through WDA, how far an element scroll travels, as a share of its
    #: container: measured at 629pt on a simulator and 662pt on an iPhone 11,
    #: about the step a sweep drag takes (#475).
    _WDA_SCROLL_DISTANCE = 0.75

    async def _ios_scroll_to_element(
        self,
        resolved: str,
        label: str | None,
        identifier: str | None,
        max_swipes: int,
        target_known_absent: bool = False,
        deadline_s: float | None = None,
        report: dict | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = False,
        pushed: bool = False,
    ) -> UIElement | None:
        """Scroll an iOS scroll container until the target element is on-screen.

        The controller-level analog of Android's U2Backend.scroll_into_view
        swipe loop (#50/#54): a bounded, coordinate-swipe loop that re-checks the
        target by selector after each swipe. iOS accessibility snapshots are
        side-effect-free (unlike Android's dump_hierarchy, see #49), so matching
        against the tree is safe. Two scroller behaviours are handled:

        - Laid-out scrollers (UIScrollView / SwiftUI ScrollView) keep off-screen
          subviews in the tree with frames outside the viewport. When the target
          is located but off-screen we know its direction, so we swipe straight
          toward it and stop once its frame stops moving (end of travel).
        - Lazy/recycling scrollers (UITableView / UICollectionView / SwiftUI
          List) drop off-screen rows from the tree entirely -- the target simply
          isn't matched -- so we sweep blind: down until the list stops moving,
          then up until it stops again.

        Every swipe is controlled -- held at the end, so the list stops where
        the finger does -- and covers 75% of the screen, which is less than the
        visible area, so no row can be passed over. Every read is taken at rest.
        Together those make a sighting final: the confirm-and-swipe-back logic
        that #84 needed, because a fling could carry a sighted row away, has
        nothing left to do and is gone.

        Whether the list moved is judged from the same read that looks for the
        target: a tree unchanged by a swipe means that end has been reached.
        That replaced a hit-test check which ran once, before the sweep, and on
        a physical device cost six full tree reads -- WDA has no hit-test of its
        own -- while the sweep still spent its whole downward budget swiping at
        the bottom of a list whose target was above.

        Budget: up to `2 * max_swipes` swipes down and `3 * max_swipes` in all.
        A controlled swipe travels less than a flung one did, so the downward
        share is larger than the old even split to keep the reach a given
        `max_swipes` used to have. The deadline bounds all of it.

        Returns the on-screen UIElement, or None if it never became visible.

        `report`, when given, is filled in with `swipes` and `moved` so the
        caller can tell the agent that the screen was touched. Every swipe here
        is a real gesture on a real device -- the upward sweep is the
        pull-to-refresh and sheet-dismiss drag -- and a caller that gets
        `not_found` with no mention of them acts next against a screen it does
        not know has changed. See #274.

        `deepen`: through WDA, the depth was not the caller's choice, so the
        target may be looked for below it (#475). The opening lookup looks once
        more at the full depth after a miss at the shallow one, and the sweep
        looks at the depths that lookup found necessary. A row on screen but
        nested below the action depth -- iOS 26's Settings, from depth 20 --
        otherwise reads as absent, and the sweep swipes away from it.

        Through WDA the sweep reads no tree at all (#475). Measured on iOS 26,
        every lazy list -- Settings, a SwiftUI List, a UICollectionView list --
        nests its rows at 17-18 or deeper, so a read at the action depth saw
        neither the target nor the list move, and gave up after two swipes
        saying nothing scrolled. A deep /source sees them but costs 34s on an
        iPhone 11's 200-row table, and nothing cheap tells the two kinds of
        list apart in advance. So the two jobs a read did are split: the target
        is found by an id query (0.07s on a simulator, 0.4s on the phone, at any
        depth) and movement by comparing screenshots of the content area
        (0.1s, depth-blind).
        """
        # The viewport comes from the Application element, which is the
        # device's own answer. A *targeted* query (filter_type) -- on physical
        # this routes to a WDA predicate query for the root element, avoiding
        # the full /source read that can time out and restart WDA on dense
        # screens.
        #
        # This used to prefer a table of hardcoded per-model dimensions and
        # fall back to asking. The table was wrong for every model in it
        # (#210): it put an iPhone 16 at 402x844, where the device reports
        # 393x852 -- so the geometry below, which is entirely derived from the
        # screen, was computed from numbers off by 9pt and 8pt on exactly the
        # devices the table claimed to know. It has been removed.
        crashes_at_start = self._push_crashes(resolved)
        if pushed:
            # The whole screen: a push lookup reads all of it anyway, and the
            # header it shows decides where an upward swipe may start.
            screen_els, _ = await self.get_ui_elements(
                resolved, use_cache=False, whole_screen=True,
                # A lookup's fallback: should the push fail, WDA reads at the
                # action depth, not the full walk (CodeRabbit on #704).
                lookup=True)
            app_els = [e for e in screen_els if e.type == "Application"]
        else:
            screen_els = []
            app_els, _ = await self.get_ui_elements(
                resolved, use_cache=False, filter_type="Application",
                # Nothing container probing can reveal is the root element, and
                # probing is 92% of a simulator tree read (#196). The old table
                # lookup cost nothing, so this query has to stay cheap to replace
                # it.
                probe_containers=False, lookup=pushed,
            )
        app_frame = next((e.frame for e in app_els if e.frame), None)
        screen_height = app_frame["height"] if app_frame else None
        screen_width = app_frame["width"] if app_frame else None
        screen_height = screen_height or 852
        screen_width = screen_width or 393

        top_safe = self._TOP_SAFE_INSET
        # Above the home indicator, and above a bar along the bottom where the
        # screen shows one: a row under a tab bar is no row to tap (#709).
        footer_top, footer_items = _footer(screen_els, screen_height, screen_width)
        bottom_safe = min(screen_height - self._HOME_INDICATOR_INSET, footer_top)
        mid_x = screen_width / 2
        # Swipe endpoints: near the bottom (y_far) and near the top (y_near).
        # Swiping y_far -> y_near reveals content below; y_near -> y_far reveals
        # content above.
        #
        # 75% of the screen, which is only safe because the swipe is controlled
        # (see _swipe): the list moves by about the drag and no further,
        # measured at 625pt for this 694pt drag on a 932pt screen. That is less
        # than the visible content area, so every row is on screen after some
        # swipe. The endpoints stay clear of the chrome a drag must not start
        # on -- 0.13 is below a collapsed navigation bar, 0.88 above a tab bar.
        # Over CoreDevice (#678): swipes over HID, reads from the push. The
        # caller says so, having read through the push itself; a device the
        # push has crashed an app on sweeps through WDA as it reads.
        backend = self.coredevice_input if pushed else self._ui_backend(resolved)

        def _push_or_stop(what: str) -> None:
            """Stop a pushed sweep whose read was not the push's (#685 review).

            A push read that fails falls back to WDA: after a crash (#669) that
            reads SpringBoard, where a match is an icon the tap would open and
            answer ok for; after a bare tree it is a full-depth /source per
            step, starting WDA on a phone without it. Neither is a sweep worth
            finishing, and mixing readers also breaks the at-rest and movement
            reasoning, which assume one.
            """
            # A crash under a read with no WDA to fall back on leaves a push
            # read of what the crash left, still the push's: counted, so the
            # sweep does not go on through SpringBoard (CodeRabbit on #707).
            if pushed and (_READ_BY.get() != self.coredevice_ax.TOOL_NAME
                           or self._push_crashes(resolved) != crashes_at_start):
                note = self.read_note()
                raise DeviceError(
                    f"The scroll sweep stopped: its {what} could not be read through "
                    "the accessibility push, or the read crashed the app"
                    + (f" ({note})" if note else "")
                    + ". Nothing was tapped; read the screen before acting.",
                    tool=self.coredevice_ax.TOOL_NAME)

        _push_or_stop("first read of the screen")

        # idb cannot hold a swipe, so its swipes still fling and a read after
        # one can catch the list in flight. It keeps a settle per step; the
        # controlled backends do not need one.
        controlled = getattr(backend, "swipe_is_controlled", True) is not False
        if controlled:
            y_far = screen_height * 0.88
            y_near = screen_height * 0.13
        else:
            # A flung swipe travels well past its drag -- 2.6x measured for an
            # unheld sim-bridge swipe. idb's own factor is unmeasured: its HID
            # path does not work under Xcode 27, where this was written. A 75%
            # drag flung 2.6x passes over nearly half the rows of a list, so
            # idb drags a quarter of the screen, which keeps a fling of up to
            # ~3x inside the visible area. If idb flings less than that, the
            # step covers less ground, and its budget is tripled below so the
            # sweep still reaches the end of a long list.
            y_far = screen_height * 0.62
            y_near = screen_height * 0.37
        # Both endpoints are kept off the chrome. A fraction alone is not
        # enough: see _TOP_CHROME_CLEARANCE.
        y_near = max(y_near, self._TOP_CHROME_CLEARANCE,
                     _header_bottom(screen_els, self._TOP_CHROME_CLEARANCE, screen_height))
        y_far = min(y_far, screen_height - self._BOTTOM_CHROME_CLEARANCE,
                    footer_top - _FOOTER_DRAG_MARGIN)
        safari_no_room: tuple[float, float] | None = None
        if not pushed and app_els and (app_els[0].label or "") == "Safari":
            # A drag that starts on Safari's bottom bar opens the tab overview,
            # and the page is gone. At the largest text size on an iPhone SE
            # the bar reached up to y=540, above the 567 the fractions chose.
            # The page's viewport ended within 40 pt of the bars everywhere
            # measured, so a drag kept _SAFARI_BAR_REACH clear of them starts
            # on the page.
            cached = self._ui_cache.get(resolved)
            tree = ((cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                     else None) or await self._current_tree(resolved) or [])
            if (bars := _safari_bars(tree)) is not None:
                _, top_bar, bar = bars
                y_far = min(y_far, bar - _SAFARI_BAR_REACH)
                y_near = max(y_near, top_bar + _SAFARI_BAR_REACH)
                if y_far - y_near < _SAFARI_MIN_DRAG:
                    # Too little page between the bars to drag on: a drag
                    # there ran backwards, or started on a bar (CodeRabbit on
                    # #856). Nothing is dragged; see the sweep's first check.
                    safari_no_room = (top_bar, bar)
        step = y_far - y_near
        budget_scale = 1 if controlled else 3
        # WDA's swipe returns only once the app is idle, so the first read
        # after it is already at rest -- measured at the end of a list, where a
        # bounce would show, with nothing moving after the call returned. That
        # matters because a WDA read is a full /source, 3-7s on a physical
        # device, and taking each one twice would double the sweep.
        at_rest = getattr(backend, "swipe_returns_at_rest", False) is True
        # A push read answers only a settled screen -- it waits for the pushes
        # to go quiet (#676) -- so its first read after a swipe is at rest too,
        # and taking two per step would double a ~2.5 s read.
        at_rest = at_rest or pushed

        # By the backend serving the sweep, which is the question: are its
        # reads WDA's? (Also what keeps a fake screen without a WDA client off
        # this path.)
        via_wda = backend is getattr(self, "wda_client", None)
        #: The depths the sweep looks for the target at, through WDA; settled
        #: after the opening lookup, from what it learned.
        target_depths: list[int | None] = [snapshot_depth]
        #: Through WDA, the depth the last read found the target at.
        found_depth: int | None = None
        #: Through WDA, frames in a row that could not be taken (finding 6 of
        #: the #475 review: blind, the sweep swiped to the end of its budget).
        blind_frames = 0

        async def _frame() -> Image | None:
            """The content area as a small grayscale image, or None.

            Cropped to between the chrome: the status-bar clock ticks, and a
            tab bar or navigation bar stays put while the list under it moves.
            """
            from server.device.settle import _prepare

            nonlocal blind_frames
            try:
                png = await self.wda_client.screenshot(resolved)
            except Exception as exc:
                _note(f"  screenshot failed ({type(exc).__name__})")
                blind_frames += 1
                return None
            image = _prepare(png)
            if image is None:
                blind_frames += 1
                return None
            blind_frames = 0
            top = int(image.height * top_safe / screen_height)
            bottom = max(top + 1, int(image.height * bottom_safe / screen_height))
            return image.crop((0, top, image.width, bottom))

        async def _wda_read() -> tuple[UIElement | None, Image | None]:
            """The target, by query at each depth in turn, and a frame."""
            from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

            nonlocal found_depth
            found = None
            found_depth = None
            for depth in list(target_depths):
                deep = depth == SNAPSHOT_MAX_DEPTH and depth != snapshot_depth
                if depth is not None:
                    await self.wda_client._set_snapshot_depth(resolved, depth)
                earlier = _DEEP_TIMED_OUT.get()
                _DEEP_TIMED_OUT.set(False)
                els, took = await self._wda_direct_query(
                    resolved, label=label, identifier=identifier,
                    **({"timeout": DEEP_QUERY_TIMEOUT, "no_resend": True} if deep else {}),
                )
                timed_out = _DEEP_TIMED_OUT.get()
                _DEEP_TIMED_OUT.set(earlier or timed_out)
                if deep and (timed_out or (not els and took > ui_lookup.SLOW_DEEP_MISS_SECONDS)):
                    # The guards of the opening lookup (#470), per read.
                    target_depths.remove(depth)
                    _note(
                        f"  the query at {depth} "
                        f"{'timed out' if timed_out else f'took {took:.1f}s'}; "
                        "not looking that deep again"
                    )
                found = _pick(find_element(els, label=label, identifier=identifier))
                if found is not None:
                    found_depth = depth
                    break
            return found, await _frame()

        def _frames_moved(before: Image | None, after: Image | None) -> bool:
            """Did the content move between two frames?

            Trusted one way only. Frames that match mean nothing moved, which
            ends that direction of the sweep; anything animating can only make
            them differ, which costs swipes, never a wrong answer. A frame that
            could not be taken counts as moved for the same reason.
            """
            from server.device.settle import changed_fraction

            if before is None or after is None:
                return True
            change = changed_fraction(before, after)
            _note(f"  frame change {change:.4f}")
            return change >= self._SWEEP_FRAME_MOVED

        async def _fetch(probe: bool = False) -> UIElement | None:
            """The cold lookup: filtered, and probing.

            Filtered because on a physical device a filter is a WDA predicate
            query (~0.3s) where the whole tree is a /source (3-7s), and a target
            already on screen should cost the former.

            Probing because a caller may ask to scroll to an element that only
            probing can see -- a tab-bar item is exactly that -- and skipping
            the probe here would hide it from the one read that could have found
            it without scrolling at all. The sweep's own reads skip it: the
            container probe is 92% of a `describe_all` (~200ms fetch against
            ~3.5s), and what the sweep hunts is a row in a scroll container,
            always present in the static tree.
            """
            if pushed:
                els, _ = await self.get_ui_elements(
                    resolved, use_cache=False,
                    filter_label=label, filter_identifier=identifier, lookup=True,
                )
                _push_or_stop("lookup")
                return _pick(find_element(els, label=label, identifier=identifier,
                                          merged_labels=True))
            if deepen:
                _begin_lookup()
            try:
                els, _ = await self.get_ui_elements(
                    resolved, use_cache=False,
                    filter_label=label, filter_identifier=identifier,
                    probe_containers=probe, snapshot_depth=snapshot_depth,
                    deepen_on_miss=deepen,
                )
            finally:
                if deepen:
                    # Nothing after this looks the element up again -- the
                    # sweep judges it by its frame -- so the shallow depth goes
                    # back now, before any read or swipe of the sweep's.
                    await self._done_with_deep_element(resolved, snapshot_depth)
            return _pick(find_element(els, label=label, identifier=identifier))

        def _pick(matches: list[UIElement]) -> UIElement | None:
            # A frame-less duplicate listed first used to hide a visible
            # target entirely: the sweep saw "no frame" and gave up.
            return next((m for m in matches if m.frame), matches[0] if matches else None)

        def _fingerprint(els: list[UIElement]) -> _Fingerprint:
            """Where each element on screen is, keyed by what it is."""
            where: dict[tuple, list[tuple]] = {}
            for e in els:
                if e.frame:
                    where.setdefault(
                        (e.type, e.identifier or "", e.label or ""), [],
                    ).append((round(e.frame["x"]), round(e.frame["y"])))
            for positions in where.values():
                positions.sort()
            return where

        def _moved(before: _Reading, after: _Reading) -> bool:
            """Did the content move between two reads?

            Yes if anything present in both changed position. Identity is
            (type, id, label), because a lazy list scrolled by a whole number
            of rows puts different rows at the same positions.

            Also yes if content appeared or disappeared -- a pager or a
            page-snapping scroll view replaces everything but the chrome, and
            the chrome never moves -- *unless* the only change is a label
            changing in place: the same kind of element, with the same id, at
            the same position, saying something new. That is a running timer
            or a progress percentage, and counting it as movement stopped end
            detection outright and kept the at-rest check from ever seeing two
            reads agree (review of #204: 20 downward swipes at the bottom of a
            list, 182 reads for one sweep).

            Judged as a share of the screen, not a count: one clock among
            twenty rows is a clock, but every row replaced in place is a page
            turning. An absolute limit of two put five "N min ago" labels
            ticking together straight back into the old failure mode.
            """
            # Which kind of reading this is follows `via_wda`, which the type
            # checker cannot see.
            if via_wda:
                return _frames_moved(cast("Image | None", before),
                                     cast("Image | None", after))
            before, after = cast("_Fingerprint", before), cast("_Fingerprint", after)
            if any(before[k] != after[k] for k in before.keys() & after.keys()):
                return True
            appeared = [k for k in after if k not in before]
            in_place = 0
            for gone in (k for k in before if k not in after):
                twin = next(
                    (k for k in appeared
                     if k[:2] == gone[:2] and after[k] == before[gone]),
                    None,
                )
                if twin is None:
                    return True
                appeared.remove(twin)
                in_place += 1
            return bool(appeared) or (in_place > 0 and in_place * 4 >= len(before))

        async def _read(probe: bool) -> tuple[UIElement | None, _Reading]:
            """The whole tree: the target if it is there, and the fingerprint.

            Unfiltered, because the fingerprint needs everything. On a simulator
            that is the same ~50ms read. On a physical device it is the /source
            that a filtered lookup falls back to anyway whenever the target is
            absent, which inside the sweep is nearly every time.
            """
            if via_wda:
                # A query and a frame instead: see the docstring (#475).
                return await _wda_read()
            if pushed:
                # The whole pushed screen, matched by the push's own rule: a
                # row's merged label also answers to its title (#672).
                els, _ = await self.get_ui_elements(resolved, use_cache=False,
                                                    whole_screen=True)
                _push_or_stop("read after a swipe")
                matches = find_element(els, label=label, identifier=identifier,
                                       merged_labels=True)
                return _pick(matches), _fingerprint(els)
            els, _ = await self.get_ui_elements(
                resolved, use_cache=False, probe_containers=probe,
                snapshot_depth=snapshot_depth,
            )
            matches = find_element(els, label=label, identifier=identifier)
            return _pick(matches), _fingerprint(els)

        async def _read_at_rest(probe: bool) -> tuple[UIElement | None, _Reading]:
            """Read the screen once it has stopped moving.

            A controlled swipe leaves nothing moving -- except at the end of a
            list, where the drag pulls the content past its edge and it snaps
            back on release. Measured at the bottom of the fixture list: a read
            straight after release was 91pt from where the rows came to rest.
            Acting on that read taps the wrong place, and comparing it with the
            last one reports movement at an end that has been reached.

            So reads repeat until two agree. That is ~50ms each on a simulator,
            against ~1.5s for a screenshot settle -- and it is judged on the
            tree, so a playing video elsewhere on screen does not hold it up.
            """
            if not controlled:
                # Clamped to what is left of the deadline. A settle that can
                # run its full 2.5s after the loop's last deadline check is
                # 2.5s spent past a deadline the caller was promised; this is
                # the one step inside an iteration that takes a timeout, so it
                # is the one that can be told about the deadline.
                remaining = deadline - time.perf_counter()
                if remaining > 0:
                    settle = await self.wait_for_settle(
                        udid=resolved, timeout=min(2.5, remaining),
                    )
                    if not settle["settled"]:
                        _note(
                            "  did not settle before reading "
                            f"({settle.get('reason')})"
                        )
            previous = await _read(probe)
            if at_rest:
                return previous
            for _ in range(5):
                current = await _read(probe)
                if not _moved(previous[1], current[1]):
                    return current
                previous = current
            _note("  the screen never came to rest; using the last read")
            return previous

        #: The top of Safari's page viewport, when the page last said where it
        #: is. A row between the sweep's own top bound and this is under
        #: Safari's top bar (in landscape, and on an iPad), so the swipe toward
        #: it is chosen by whichever is lower on the screen.
        page_view: tuple[float, float] | None = None

        def _top_bound() -> float:
            return top_safe if page_view is None else max(top_safe, page_view[0])

        def _centre_bound() -> float:
            # The lowest a target's tap point may rest and still be in view.
            if page_view is None:
                return bottom_safe
            return min(bottom_safe, page_view[1] - _SAFARI_SLOP_BELOW)

        async def _visible(el: UIElement) -> bool:
            nonlocal page_view
            # In view = the top edge clears the top chrome (not scrolled under
            # the nav/status bar) AND the tap point clears the home indicator.
            # The iOS a11y tree lists occluded rows with in-bounds frames, so a
            # top-edge bound is needed to reject them (a bare center check gives
            # false positives for rows tucked under the nav bar).
            if el.frame is None:
                return False
            _, cy = get_tap_point(el)
            if _footer_key(el) in footer_items:
                # A tab is on the bar, not under it: the target may be one
                # (CodeRabbit on #712).
                return cy <= screen_height - self._HOME_INDICATOR_INSET
            if not (el.frame["y"] >= top_safe and cy <= bottom_safe):
                return False
            if el.web_page and not pushed:
                # A Safari page element near the chrome is in view only inside
                # the page's viewport, which only the page knows: otherwise the
                # sweep stops on one the tap then refuses, and scroll_to_element
                # calls in view what tap_element calls covered.
                cached = self._ui_cache.get(resolved)
                tree = (cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                        else None) or await self._current_tree(resolved)
                side = _safari_side(el, cy, tree or [])
                if side is not None:
                    viewport = await self._safari_viewport(resolved)
                    if viewport is not None:
                        page_view = viewport
                    if viewport is not None and _outside_viewport(side, cy, viewport):
                        _note(f"  on the page but under Safari's chrome (viewport "
                              f"{viewport[0]:.0f}-{viewport[1]:.0f}, y={cy:.0f})")
                        return False
            return True

        async def _swipe(y1: float, y2: float) -> None:
            # Held at the end so the list stops where the finger does. Without
            # it every swipe flung the list 1020pt on iOS 18.6 -- more than the
            # visible area -- so a row could land under the nav bar after one
            # swipe and be out of the tree after the next, and the sweep hunted
            # past it for 105s. Measured with the hold: the drag distance, and
            # at rest on release.
            # A backend whose fast drag overshoots names its own speed (#678).
            own = _sweep_drag(backend)
            duration = abs(y1 - y2) / own[0] if own else 0.3
            hold = own[1] if own else self._SWIPE_HOLD_S
            if getattr(backend, "TOOL_NAME", "") == "wda":
                # WDA's drag stops where the finger does, so it never needed
                # the hold, and ignored it; a hold there is now a different
                # drag at a different speed (#769). As it always was.
                hold = 0.0
            try:
                await backend.swipe(resolved, mid_x, y1, mid_x, y2, duration, hold=hold)
            finally:
                # A drag that raised may have landed (a sim-bridge timeout on
                # one that moved the list): stale either way (#879).
                self._invalidate_ui_cache(resolved)

        #: Through WDA, the list's scroll container, looked up the first time a
        #: drag seems not to have moved anything: (element id, depth), False
        #: when there is none or it stopped working, None before the lookup.
        container: tuple[str, int] | bool | None = None

        async def _scroll_instead(y1: float, y2: float) -> bool | None:
            """Redo a drag that seems to have moved nothing as an element scroll.

            Through WDA only (#475). Measured on a simulator and an iPhone 11:
            the app ignored up to half of WDA's drags -- which drags depended on
            the list, the gap between them and where the drag ended, so no wait
            avoided it everywhere -- and a dropped drag reads exactly like the
            end of the list. WDA's element scroll was never dropped, returned at
            rest and travelled the same every time, at 1.5-2x a drag's cost. So
            drags do the work and the scroll settles each doubt: if it moves
            nothing either, the end really has been reached.

            True when the scroll ran, so that whatever the next read says can
            be believed; False when there is no container to scroll, and the
            sweep falls back on asking twice; None when the scroll failed in a
            way that may still have scrolled -- the screen is read again before
            anything else is sent, or a drag on top of it could carry a row
            past (#478 review).
            """
            nonlocal container, swipes
            if container is None:
                from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                depths = tuple(dict.fromkeys(
                    d for d in (snapshot_depth, SNAPSHOT_MAX_DEPTH) if d is not None))
                found = await self.wda_client.find_scroll_container(
                    resolved, depths, point=(mid_x, (y_far + y_near) / 2),
                )
                container = found or False
                _note(f"  scroll container: {found or 'none found'}")
            if container is False:
                return False
            element_id, depth = container
            swipes += 1
            direction = "down" if y1 > y2 else "up"
            # A full step is the measured 0.75; a shorter move toward a located
            # target, proportionally less.
            distance = min(1.0, max(0.05, self._WDA_SCROLL_DISTANCE * abs(y1 - y2) / step))
            _note(f"swipe {swipes}/{total_budget} element scroll ({direction}) {distance:.2f}")
            try:
                # WDA looks the container up again at the session depth.
                await self.wda_client._set_snapshot_depth(resolved, depth)
                await self.wda_client.scroll_element(resolved, element_id, direction, distance)
            except DeviceError as exc:
                container = False
                _note(f"  element scroll failed ({exc}); trusting drags from here")
                return None
            finally:
                self._invalidate_ui_cache(resolved)
            return True

        sweep_trace: list[str] = []
        sweep_started = time.perf_counter()
        swipes = 0
        down_swipes = 0
        if report is not None:
            # Seeded now, not on the way out: every exit from the sweep -- found,
            # gave up, deadline, exception -- has to leave the caller able to say
            # what happened to the screen, and only the ones someone remembered
            # would if this were written at the return.
            report["swipes"] = 0
            report["moved"] = False
        down_budget = max_swipes * 2 * budget_scale
        total_budget = max_swipes * 3 * budget_scale
        # Set before the cold lookup, not at the loop, so that lookup falls
        # inside the budget: it is cheap on a simulator and is not on a physical
        # device, where a single /source read has been measured at 10.7s.
        #
        # The screen-dimension reads above run *before* this and are not
        # covered. Said plainly because an earlier version of this comment
        # claimed otherwise.
        deadline_budget = (
            self._SCROLL_DEADLINE_S if deadline_s is None else deadline_s
        )
        deadline = sweep_started + deadline_budget

        def _note(event: str) -> None:
            sweep_trace.append(f"{time.perf_counter() - sweep_started:7.2f}s {event}")
            if report is not None:
                report["swipes"] = swipes

        def _finish(element: UIElement) -> UIElement:
            """Return a found element, and say how it was found if it was slow.

            The trace used to be emitted only on the way out of a failure, which
            left the worst diagnosable case silent: a sweep that succeeds and
            takes five times as long as usual logs nothing at all, so the reason
            has to be reconstructed from scattered [PERF] lines afterwards.
            Measured on iOS 18.6 -- the same test passed in 24s, 24s and 113s,
            and only the settle timeouts in between explained the third.

            Threshold is a quarter of the deadline rather than a constant, so it
            scales if the budget is ever retuned instead of becoming a number
            nobody revisits.
            """
            elapsed = time.perf_counter() - sweep_started
            if elapsed >= deadline_budget / 4:
                _note(f"FOUND, but slowly: {elapsed:.1f}s")
                logger.info(
                    "ios scroll-to-element: found %s after %d swipe(s) in %.1fs "
                    "— slower than expected\n  %s",
                    identifier or label, swipes, elapsed,
                    "\n  ".join(sweep_trace),
                )
            return element

        def _give_up(reason: str) -> None:
            """Log the whole sweep at the point it fails, and say why.

            One block rather than N lines: the interesting thing is the shape of
            the sweep -- how far each step travelled and what each read saw --
            and that only reads as a sequence.
            """
            _note(f"GIVING UP: {reason}")
            # swipes, not len(sweep_trace): the trace holds several lines per
            # swipe, so reporting its length reads as a step count several times
            # the real one and makes the budget look wrong.
            logger.info(
                "ios scroll-to-element: %s after %d swipe(s) in %.1fs, "
                "target %s\n  %s",
                reason, swipes, time.perf_counter() - sweep_started,
                identifier or label, "\n  ".join(sweep_trace),
            )

        _note(
            f"start: target={identifier or label!r} max_swipes={max_swipes} "
            f"budget={down_budget} down, {total_budget} in all "
            f"screen={screen_width:.0f}x{screen_height:.0f} "
            f"swipe y {y_far:.0f}->{y_near:.0f}"
        )

        def _toward(y: float, height: float = 0.0) -> tuple[float, float]:
            """A swipe that brings a located element's top to just below the
            top chrome, and no further than one step.

            A full step toward a located row can carry a tall one straight past
            the window it has to land in: a row of 400pt or more has a visible
            window shorter than the step, and the sweep oscillated around it.
            The ~10% a controlled swipe loses to touch slop is added back.
            """
            aim = _top_bound() + 20
            # A target too tall for that: its tap point, the centre, would rest
            # below where it is in view, and the sweep swung between two
            # positions both out of view until its budget ran out (CodeRabbit
            # on #856). Its top is aimed high enough to keep the centre in view.
            aim = max(top_safe, min(aim, _centre_bound() - 10 - height / 2))
            distance = min(max(abs(y - aim) / 0.9, 80.0), step)
            # Where its top may rest and be in view. The 80 pt minimum can
            # carry a target clean across a band narrower than that, and back
            # on the next swipe: a 1350 pt target at 100, with the band 50-95
            # in a page from 180, went to 28 and back to 100 until the budget
            # ran out (CodeRabbit on #856). Short of the band's far edge, it
            # is aimed at the middle instead.
            lo = top_safe if page_view is None else max(
                top_safe, page_view[0] + _SAFARI_SLOP_ABOVE - height / 2)
            hi = _centre_bound() - height / 2
            if lo < hi:
                up = y >= aim
                rest = y - 0.9 * distance if up else y + 0.9 * distance
                if (up and rest < lo) or (not up and rest > hi):
                    # A target outside the band, so its middle is the way
                    # the swipe was already going.
                    distance = min(max(abs(y - (lo + hi) / 2) / 0.9, 20.0), step)
            if y >= aim:
                return y_far, y_far - distance
            return y_near, y_near + distance

        async def _sweep() -> UIElement | None:
            nonlocal swipes, down_swipes
            # tap_element has just run the identical filtered query and found
            # nothing, so repeating it here spends a lookup re-learning what
            # the caller already knows. scroll_to_element calls in cold with no
            # prior read, so it still needs this check.
            if time.perf_counter() >= deadline:
                _give_up("deadline reached before the first lookup")
                return None
            el = None if target_known_absent else await _fetch(probe=True)
            if el is not None and await _visible(el):
                return _finish(el)
            if via_wda and deepen:
                # Where the opening lookup -- this one, or tap_element's own --
                # had to look: deep only for a target found only deep, both for
                # one found at neither, and the action depth alone when the
                # deeper look did not run (found shallow, or a dense screen) or
                # timed out.
                from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                if _DEEPEN_TRIED.get() and not _DEEP_TIMED_OUT.get():
                    target_depths[:] = (
                        [SNAPSHOT_MAX_DEPTH] if _DEEPENED.get() is not None
                        else [snapshot_depth, SNAPSHOT_MAX_DEPTH]
                    )
                    _note(f"  looking for the target at depth {target_depths}")

            # The baseline the first swipe is compared against, and the read
            # that tells whether the sweep can skip probing.
            #
            # Skipping it is only sound for a target the static tree can see.
            # If the cold lookup located the target and a plain read cannot, the
            # target is probe-only (a tab-bar or nav-bar item), and a sweep that
            # stops probing loses it after the first swipe and hunts for
            # something no swiping reveals. Measured in review: 30 swipes and 31
            # reads where main gave up after 2. So that target keeps probing; it
            # then stays located, does not move -- chrome does not scroll -- and
            # the stall check ends the sweep after two swipes, which is the
            # right answer for an element scrolling cannot bring into view.
            sweep_probe = False
            plain, last_fingerprint = await _read(probe=False)
            if el is not None and plain is None:
                sweep_probe = True
                _note("  target is probe-only; the sweep will keep probing")
            elif plain is not None:
                el = plain
                if await _visible(el):
                    return _finish(el)

            going_down = True
            # Which way an indexed row lies, from the rows on screen (#664): a
            # blind sweep goes down first, and from row 150 back to row 3 that
            # cost five swipes to the bottom before the 16 up -- past the
            # deadline at a pushed read's ~5.8 s a step.
            toward = _index_direction(identifier, last_fingerprint)
            if toward is not None:
                going_down = toward
                _note(f"  {identifier} is {'below' if toward else 'above'} the "
                      f"numbered rows on screen; sweeping {'down' if toward else 'up'} first")
            went_down = going_down
            moved_at_all = False
            last_cy: float | None = None
            stalls = 0
            # Through WDA, "nothing moved" is believed once an element scroll
            # says so too, or on a second drag where there is no container: a
            # dropped drag says it as well (see _scroll_instead), and taking it
            # for the end of the list turned the sweep round part way down.
            unmoved = 0

            while True:
                if via_wda and blind_frames >= 2:
                    _give_up(
                        "two screenshots in a row failed, so whether the list "
                        "moves cannot be seen"
                    )
                    return None
                if via_wda and not target_depths:
                    _give_up("the target can only be looked for deeper, and that query timed out")
                    return None
                if el is not None and el.frame is None:
                    # Matched, but with nowhere to be: no swipe changes that,
                    # and sweeping on spent the whole budget finding it out.
                    _give_up("the target has no frame, so no swipe can bring it into view")
                    return None
                if el is not None and el.frame["height"] / 2 >= bottom_safe - top_safe:
                    # _visible needs the top below the chrome and the centre
                    # above the home indicator, which an element this tall can
                    # never satisfy at once; the sweep swung around it until
                    # the budget ran out.
                    _give_up(
                        f"the target is {el.frame['height']:.0f}pt tall, too tall "
                        "to be brought fully into view"
                    )
                    return None
                if time.perf_counter() >= deadline:
                    _give_up(
                        f"deadline of {deadline - sweep_started:.0f}s reached "
                        f"after {swipes} swipe(s)"
                    )
                    return None
                if swipes >= total_budget:
                    _give_up(f"budget of {total_budget} swipes exhausted")
                    return None

                if safari_no_room is not None:
                    _give_up(
                        f"Safari's bars leave too little of the page to drag on "
                        f"(the top bar ends at y={safari_no_room[0]:.0f}, the bottom "
                        f"bar starts at y={safari_no_room[1]:.0f})"
                    )
                    return None
                if el is not None:
                    # Located but off-screen: swipe toward it, by as much as it
                    # needs. Direction mirrors _visible's two out-of-view cases.
                    _, cy = get_tap_point(el)
                    going_down = el.frame["y"] >= top_safe
                    # End-of-travel guard: frame stopped moving across swipes.
                    if last_cy is not None and abs(cy - last_cy) < 2:
                        stalls += 1
                        if stalls >= 2:
                            _give_up(f"container won't scroll further (cy={cy:.0f})")
                            return None
                    else:
                        stalls = 0
                    last_cy = cy
                    y1, y2 = _toward(el.frame["y"], el.frame["height"])
                    kind = "toward target"
                else:
                    # Not located: sweep blind. If the target was located and
                    # then lost, `going_down` still says which way it was, and
                    # the sweep carries on that way rather than restarting
                    # downward -- the restart is how a 105s sweep kept swiping
                    # away from a row it had seen above it.
                    last_cy = None
                    stalls = 0
                    if going_down and down_swipes >= down_budget:
                        going_down = False
                        _note("  downward budget spent; sweeping up")
                    y1, y2 = (y_far, y_near) if going_down else (y_near, y_far)
                    kind = "blind"

                swipes += 1
                if y1 > y2:
                    # Downward travel on its own count: after an upward start
                    # that turned back at the top, the way down still gets its
                    # whole budget (CodeRabbit on #704).
                    down_swipes += 1
                _note(
                    f"swipe {swipes}/{total_budget} {kind} "
                    f"({'down' if y1 > y2 else 'up'}) {y1:.0f}->{y2:.0f}"
                )
                await _swipe(y1, y2)

                el, fingerprint = await _read_at_rest(sweep_probe)
                moved = _moved(last_fingerprint, fingerprint)
                trusted = False
                if (via_wda and not moved and swipes < total_budget
                        and time.perf_counter() < deadline):
                    redone = await _scroll_instead(y1, y2)
                    if redone is not False:
                        # Read again either way; a failed scroll that may have
                        # run is looked at, not trusted (#478 review).
                        trusted = redone is True
                        el, fingerprint = await _read_at_rest(sweep_probe)
                        moved = _moved(last_fingerprint, fingerprint)
                        if moved:
                            _note("  the drag was dropped; the element scroll moved it")
                last_fingerprint = fingerprint
                # Here, not in the one branch that used to set it. `moved` is
                # computed on every iteration and was only recorded when the
                # target was still absent, so a sweep that located the target
                # and kept scrolling toward it reported "nothing moved" --
                # measured at 3 swipes and 150pt of travel, reported
                # `{'swipes': 3, 'moved': False}`. Telling a caller the screen
                # did not move when it did is worse than saying nothing.
                if report is not None and moved:
                    report["moved"] = True

                if el is not None and await _visible(el):
                    _note("  found, at rest and visible — returning")
                    return _finish(el)
                if el is not None:
                    _note(
                        f"  found but not visible (y={el.frame['y']:.0f} "
                        f"top_safe={top_safe:.0f})" if el.frame
                        else "  found, but it has no frame"
                    )
                    continue

                if moved:
                    moved_at_all = True
                    unmoved = 0
                    _note("  not in tree")
                    continue

                unmoved += 1
                if via_wda and not trusted and unmoved < 2:
                    # No container to settle it: ask a second time instead.
                    _note("  not in tree, and nothing moved; swiping again to be sure")
                    continue
                unmoved = 0

                # A swipe that changed nothing: that end of the list is reached.
                if going_down:
                    going_down = False
                    _note("  not in tree, and nothing moved: at the bottom; sweeping up")
                    continue
                if not went_down:
                    # Up first, on the rows' numbering, and not there: an app's
                    # numbering need not run down the list, so the rest of it
                    # is swept too, as a blind sweep would have.
                    going_down = went_down = True
                    _note("  not in tree, and nothing moved: at the top; sweeping down")
                    continue
                _give_up(
                    "reached the top without finding it" if moved_at_all
                    else "screen unchanged after a swipe — nothing scrollable"
                )
                return None

        result: UIElement | None = None
        try:
            result = await _sweep()
            return result
        except BaseException as exc:
            # A read or a swipe failing mid-sweep, or the caller cancelling,
            # used to take the trace of every step before it down with it.
            _give_up(f"stopped by {type(exc).__name__}: {exc!r}")
            raise
        finally:
            if via_wda and snapshot_depth is not None:
                if result is not None and found_depth is None and _DEEPENED.get() is not None:
                    # Found by the opening lookup's deeper query.
                    from server.device.ios.wda_client import SNAPSHOT_MAX_DEPTH

                    found_depth = SNAPSHOT_MAX_DEPTH
                deep_hit = result is not None and found_depth not in (None, snapshot_depth)
                if result is not None:
                    _DEEPENED.set(found_depth if deep_hit else None)
                try:
                    # A deep hit stays at its depth while the caller still uses
                    # the element -- tap_element's value, reachability and
                    # stability checks look it up again at the session depth
                    # -- and the caller puts the shallow depth back (#475
                    # review, finding 1; the rule #474 set for the lookup).
                    # Anything else goes back now: the next read that sets no
                    # depth inherits whatever is left.
                    await self.wda_client._set_snapshot_depth(
                        resolved, found_depth if deep_hit else snapshot_depth,
                    )
                except DeviceError as exc:
                    # Never in place of the sweep's own answer or error: a
                    # swipe that may have run must still be reported as such.
                    logger.warning(
                        "ios scroll-to-element: could not set the WDA depth after "
                        "the sweep on %s: %s", resolved[:8], exc,
                    )

    async def scroll_to_element(
        self,
        label: str | None = None,
        identifier: str | None = None,
        udid: str | None = None,
        max_swipes: int | None = None,
        snapshot_depth: int | None = None,
        deepen: bool = True,
    ) -> dict:
        """Scroll until an element is in view, without interacting with it.

        `max_swipes` unset is each platform's own default: 10 on iOS, and
        Android's `DEFAULT_MAX_SWIPES` (30), since an Android swipe covers
        fewer rows (#232).

        A bounded, coordinate swipe loop that re-checks the target by selector
        after each swipe (no full-tree dump-induced scroll — see #49). Works
        across each platform's mix of scroll containers where native
        scroll-into-view is unreliable (Android: View RecyclerView, Compose
        LazyColumn, Compose-in-ScrollView — see #50). Backends:
        - Android: U2Backend.scroll_into_view (`.exists` re-check).
        - iOS (physical WDA + simulator): _ios_scroll_to_element, which also
          handles laid-out scrollers by swiping directly toward an off-screen
          but located target.

        Returns {"status": "ok", "element": {...}} once visible, or
        {"status": "not_found", ...} if it never appeared.
        """
        # Checked before resolving a device, deliberately: rejecting bad
        # arguments should not first go looking for hardware, and the error is
        # about the call rather than the device.
        #
        # Which is why it is not labelled with a backend. It read `tool="u2"`
        # unconditionally, so a missing argument on a physical iPhone was
        # reported as a failure of Android's driver (#186) -- but naming the
        # backend that *would* have run is equally untrue, because none did.
        # `quern` follows the existing non-hardware labels like `pool`.
        if not label and not identifier:
            raise DeviceError(
                "Either label or identifier is required for scroll-to-element",
                tool="quern",
            )

        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        target = f"identifier='{identifier}'" if identifier else f"label='{label}'"

        if self._is_android(resolved):
            from server.device.android.u2_client import DEFAULT_MAX_SWIPES

            if max_swipes is None:
                max_swipes = DEFAULT_MAX_SWIPES
            report: dict = {}
            try:
                found = await self._ui_backend(resolved).scroll_into_view(
                    resolved, identifier=identifier, label=label, max_swipes=max_swipes,
                    report=report,
                )
            finally:
                # Scrolling changes the viewport, and a failed scroll may have
                # moved it before it failed (#879).
                self._invalidate_ui_cache(resolved)
            if found is None:
                ends = report.get("ends") or []
                if report.get("no_progress"):
                    why = "the screen did not move when swiped either way: it does not scroll here"
                elif report.get("timed_out"):
                    why = (f"the sweep stopped at its {report.get('deadline_s', 0):.0f}s deadline "
                           f"after {report.get('swipes', 0)} swipes, before it had looked "
                           "everywhere -- it may be there")
                elif ends:
                    why = f"the list reached its {' and '.join(ends)} without it"
                    if "bottom" not in ends:
                        why += (f", but not its bottom within {max_swipes} swipes down -- "
                                "it may be further down")
                else:
                    why = ""
                return {
                    "udid": resolved,
                    "backend": self.backend_that_served(resolved),
                    "status": "not_found",
                    "detail": (f"Element not found after scrolling ({target})"
                               + (f"; {why}" if why else "")),
                    "scroll": {k: report[k] for k in
                               ("swipes", "moved", "ends", "no_progress", "timed_out",
                                "deadline_s") if k in report},
                }
            return {
                "udid": resolved,
                "backend": self.backend_that_served(resolved),
                "status": "ok",
                "element": found,
            }

        # iOS (physical WDA + simulator)
        # The same shallow depth as tap_element's sweep. Without it every read
        # in the sweep used whatever depth WDA was last left at -- 25 after any
        # full read, 34s a read on an iPhone 11's 200-row table -- and the
        # sweep ran out of deadline before reaching the row (F35).
        #
        # A miss at that depth gets one deeper look before the first swipe
        # (#475) -- a depth the caller chose included, as a floor (#494) --
        # the rule tap_element's lookup follows (#470).
        read_depth = self._read_depth(resolved, snapshot_depth)
        _begin_lookup()  # the not-found below reports on this sweep's looks only
        # As tap_element's lookups decide (#672): the push unless a WDA depth
        # was asked for (#678).
        pushed = snapshot_depth is None and self._device_tree_reader(resolved) is not None
        try:
            el = await self._ios_scroll_to_element(
                resolved, label=label, identifier=identifier,
                max_swipes=10 if max_swipes is None else max_swipes,
                snapshot_depth=read_depth,
                deepen=_deepen_allowed(snapshot_depth, deepen),
                pushed=pushed,
            )
            # Only its frame is reported, so a deep hit is done with now.
            await self._done_with_deep_element(resolved, read_depth)
        finally:
            # Scrolling changes the viewport, and a sweep that failed partway
            # had already scrolled (#879).
            self._invalidate_ui_cache(resolved)
        if el is None:
            detail = f"Element not found after scrolling ({target})"
            result = {
                "udid": resolved,
                "backend": self.backend_that_served(resolved),
                "status": "not_found",
                "detail": detail,
            }
            if pushed:
                result["detail"] += PUSHED_MISS_DETAIL
            elif read_depth is not None and self._served_by_wda(resolved):
                result["snapshot_depth"] = read_depth
                result["detail"] += _depth_detail(
                    read_depth, tried=_DEEPEN_TRIED.get(), timed_out=_DEEP_TIMED_OUT.get(),
                    opted_out=not deepen,
                )
            return result
        cx, cy = get_tap_point(el)
        return {
            "udid": resolved,
            "backend": self.backend_that_served(resolved),
            "status": "ok",
            "element": {
                "label": el.label,
                "identifier": el.identifier,
                "type": el.type,
                "x": cx,
                "y": cy,
            },
        }
