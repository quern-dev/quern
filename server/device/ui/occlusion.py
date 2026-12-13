"""Whether a tap will land where it is aimed (#816).

The landing and occlusion checks `tap_element`, `wait_for_element`,
`mark_occlusion` and scrolling share, so they all judge a point the same way.
"""

from __future__ import annotations

import asyncio
import logging
import time

from server.device.ui.hit_testing import (
    _AMBIGUOUS_CHECKED,
    _LANDING_UNCHECKED,
    _TREE_FRESH_S,
    _VISIBLE_CHECKED,
    _covering_element,
    _hit_at,
    _occlusion_of,
    _same_element,
)
from server.device.ui.safari import (
    _BAR_NAMES,
    _SAFARI_BUNDLE,
    _VIEWPORT_LOCK_WAIT_S,
    _VIEWPORT_SCRIPT,
    _VIEWPORT_TIMEOUT_S,
    _outside_viewport,
    _page_viewport,
    _safari_cover,
    _safari_side,
)
from server.device.ui_elements import (
    _INTERACTIVE_TYPES,
    get_tap_point,
)
from server.models import (
    DeviceType,
    UIElement,
)

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


class OcclusionMixin:
    """Whether a tap will land where it is aimed (#816).

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    def _checks_landing(self, udid: str) -> bool:
        """Where tap_element confirms what a tap will land on: an iOS simulator
        read through the accessibility tree, where hit-testing was measured."""
        return (self._device_type(udid) == DeviceType.SIMULATOR
                and not self._served_by_wda(udid))

    async def _frame_for_check(self, udid: str) -> tuple | None:
        """A frame of the screen for a before-and-after check, or None."""
        from server.device import frames

        try:
            return await frames.capture_for_check(self, udid)
        except Exception:  # noqa: BLE001 -- no frame is "could not tell"
            logger.debug("frame before a shared-point tap failed", exc_info=True)
            return None

    async def _note_shared_point(self, udid: str, result: dict, target: UIElement,
                                 x: float, y: float, shared: list[UIElement],
                                 before: tuple | None) -> None:
        """Say which controls shared the tap point, and whether the tap
        changed the screen: the one sign of which of them took it."""
        from server.device import frames

        verdict: dict = {"screen_changed": None, "screen_change": {
            "waited_s": 0.0, "reason": "no frame of the screen could be taken before the tap"}}
        if before is not None and before[0] is not None:
            await asyncio.sleep(frames.VERIFY_WAIT_S)
            try:
                after = await frames.capture_for_check(self, udid, source=before[2])
                verdict = frames.changed_verdict(before, after)
            except Exception:  # noqa: BLE001 -- the tap is delivered; the check is advice
                logger.debug("shared-point check after the tap failed", exc_info=True)
                verdict = {"screen_changed": None, "screen_change": {
                    "waited_s": frames.VERIFY_WAIT_S,
                    "reason": "the frames could not be compared"}}
        result.update(verdict)
        result["shares_point_with"] = [
            {"type": o.type, "label": o.label or "", "identifier": o.identifier,
             "frame": o.frame} for o in shared]
        name = target.label or target.identifier or target.type
        others = ", ".join(f"{o.type} '{o.label}'".replace(" ''", "") for o in shared[:3])
        said = (f"'{name}' shares ({x:.0f}, {y:.0f}) with {others}: one is drawn over "
                "the other -- a search, sheet or menu over the screen -- and the tree "
                "does not say which.")
        changed = verdict.get("screen_changed")
        if changed is False:
            # Not "tap again": a tap can take effect with nothing on screen to
            # show it, and a repeat is not always harmless (CodeRabbit on #793).
            said += (" The screen did not change: what is on top may have taken the "
                     "tap, or it did something the screen does not show. Read the "
                     "screen before tapping again, and dismiss what is on top if it "
                     "is still there.")
        elif changed is True:
            said += " The screen changed: read it to see which one took the tap."
        else:
            said += (" Whether the screen changed could not be told: read it before "
                     "relying on this tap.")
        result["warning"] = " ".join(w for w in (result.get("warning"), said) if w)

    async def _safari_viewport(self, udid: str) -> tuple[float, float] | None:
        """Safari's page viewport on screen, asked of the page through the Web
        Inspector, or None when it cannot be had -- no inspector, no single
        page on screen, a zoomed page, a root that is not the document, a
        screen that cannot be read.

        The root is placed by a read taken after the page answered, never a
        cached one: the viewport is the root's y plus the live scroll, and a
        root read before the page last scrolled is off by however far it
        scrolled (CodeRabbit on #856).
        """
        from server.device.web.scripts import run_script

        try:
            # Not behind another web call: a tap, an occlusion read or a
            # `visible` wait would otherwise wait out an evaluate_web_js of up
            # to a minute before its own check began (CodeRabbit on #856).
            answer = await self._on_simulator_page(
                udid, _SAFARI_BUNDLE, None, _VIEWPORT_TIMEOUT_S,
                lambda page: run_script(page.send, _VIEWPORT_SCRIPT),
                wait=_VIEWPORT_LOCK_WAIT_S)
        except Exception:
            logger.debug("could not ask Safari's page for its viewport", exc_info=True)
            return None
        elements = await self._current_tree(udid)
        if elements is None:
            return None
        return _page_viewport(elements, answer)

    async def _safari_landing(self, udid: str, target: UIElement, x: float, y: float,
                              elements: list[UIElement] | None) -> dict | None:
        """The obstruction for a Safari page element whose tap point is
        outside the page's viewport, which Safari's chrome takes; None when it
        is inside, or the question does not arise.

        When the page could not say, the tap goes ahead as it always did, and
        `_LANDING_UNCHECKED` carries a warning to the answer: an ok that no
        check stood behind must not read like one that did. So does a screen
        that could not be read (`elements` None): whether the page is Safari's,
        and where its bars are, is then unknown, not known to be clear.
        """
        if elements is None:
            _LANDING_UNCHECKED.set(
                "This element is on a web page, and the screen could not be read "
                "to tell whether Safari's toolbar or status bar covers it, so the tap may "
                "not have reached it. Check what it should have done -- a request "
                "sent, a value changed -- not only the screen, since a tap can act "
                "without changing what is shown. Tap again, after scroll_to_element, "
                "only if it did not act.")
            return None
        side = _safari_side(target, y, elements)
        if side is None:
            return None
        viewport = await self._safari_viewport(udid)
        if viewport is None:
            _LANDING_UNCHECKED.set(
                "This element is on a Safari page, close enough to Safari's "
                f"{_BAR_NAMES[side]} that it may be "
                "under it, and the page could not be asked where it shows, so the tap may "
                "not have reached it. Check what it should have done -- a request "
                "sent, a value changed -- not only the screen, since a tap can act "
                "without changing what is shown. Tap again, after scroll_to_element, "
                "only if it did not act.")
            return None
        crossed = _outside_viewport(side, y, viewport)
        if crossed is None:
            return None
        name = target.label or target.identifier or target.type
        cover = _safari_cover(crossed)
        top, bottom = viewport
        return {
            "reason": "covered",
            "covered_by": cover,
            "detail": (f"'{name}' is on the page at ({x:.0f}, {y:.0f}), outside the part "
                       f"Safari shows (y {top:.0f} to {bottom:.0f}): {cover['label']} "
                       "would take the tap, although the page is drawn beneath it. "
                       "Scroll it into view (scroll_to_element) and tap again."),
        }

    async def _obstruction(self, udid: str, target: UIElement,
                           x: float, y: float, *, pushed: bool = False) -> dict | None:
        """Why a tap at (x, y) would not reach `target`, or None if nothing
        says it would not. `pushed`: the target was found in a phone's tree
        push, and the phone's own hit-test is asked (#664)."""
        name = target.label or target.identifier or target.type
        bounds = self._screen_bounds.get(udid)
        if bounds:
            # The app's own frame, origin included: on iPad Split View or a
            # windowed app it does not start at (0, 0), and checking from the
            # origin refused everything right of the window's width.
            ox, oy, w, h = bounds
            if not (ox <= x <= ox + w and oy <= y <= oy + h):
                return {
                    "reason": "off_screen",
                    "detail": (f"'{name}' is off screen at ({x:.0f}, {y:.0f}); the app spans "
                               f"({ox:.0f}, {oy:.0f}) to ({ox + w:.0f}, {oy + h:.0f}). Scroll "
                               "it into view (scroll_to_element, or scroll_to_find=true) "
                               "and tap again."),
                }
        if not pushed and target.web_page:
            # Safari's chrome takes touches the hit-test sees through to the
            # page, so for a page element near it the page itself decides.
            cached = self._ui_cache.get(udid)
            tree = (cached[0] if cached and time.time() - cached[1] <= _TREE_FRESH_S
                    else None)
            if tree is None:
                tree = await self._current_tree(udid)
            covered = await self._safari_landing(udid, target, x, y, tree)
            if covered is not None:
                return covered
        try:
            reader = self.coredevice_ax if pushed else self._ui_backend(udid)
            hit = _hit_at(await reader.describe_point(udid, x, y), x, y)
        except Exception:
            # Could not ask is not "something is there": tap as before.
            logger.debug("hit-test before tap failed", exc_info=True)
            return None
        try:
            # The screen the lookup cached, to tell whose the hit is: the
            # phone's flat push (`screen`), or any other read in tree order
            # with depths (`tree`, #816). The tree only while it is fresh: an
            # entry outlives its screen, and a target still at the same frame
            # on an old read would be judged by what was there then.
            cached = self._ui_cache.get(udid)
            pushed_cache = self._ui_cache_backend.get(udid) == self.coredevice_ax.TOOL_NAME
            screen = cached[0] if cached and pushed and pushed_cache else None
            tree = (cached[0] if cached and not pushed and not pushed_cache
                    and time.time() - cached[1] <= _TREE_FRESH_S else None)
            covering = _covering_element(target, hit, leaf=pushed, screen=screen, tree=tree)
            # The cached read predates the hit-test, and nothing in it can
            # show it is still the screen: a part of the target that has moved
            # to where an overlay was, saying what the overlay said, matches
            # the overlay in every field. So a refusal only the tree makes is
            # confirmed on a read taken now, after the hit-test, and a read
            # that cannot be had does not refuse (CodeRabbit on #824). Paid
            # only on that path, which is rare.
            if (covering is not None and tree is not None
                    and _covering_element(target, hit, leaf=pushed, screen=screen) is None):
                current = await self._current_tree(udid)
                covering = (_covering_element(target, hit, leaf=pushed, tree=current)
                            if current else None)
        except Exception:
            # A shape the comparison did not expect is a check that could not
            # run, and that must not refuse a tap any more than a failed ask.
            logger.debug("could not compare the hit-test result", exc_info=True)
            return None
        if covering is None:
            return None
        what = f"{covering['type'] or 'an element'} '{covering['label']}'".replace(" ''", "")
        return {
            "reason": "covered",
            "covered_by": covering,
            "detail": (f"'{name}' is under {what} at ({x:.0f}, {y:.0f}), which would take "
                       "the tap. It may be scrolled under a bar, or covered by a menu, "
                       "sheet or keyboard: scroll it into view (scroll_to_element) or "
                       "dismiss what is on top, then tap again."),
        }

    async def _current_tree(self, udid: str) -> list[UIElement] | None:
        """A read of the screen taken now, in tree order with depths, or None
        when one cannot be had -- the read failed, or came from the phone's
        push, which has no depths (#816)."""
        try:
            elements, _ = await self.get_ui_elements(udid, use_cache=False)
        except Exception:
            logger.debug("could not re-read the screen before refusing a tap", exc_info=True)
            return None
        if self._ui_cache_backend.get(udid) == self.coredevice_ax.TOOL_NAME:
            return None
        return elements or None

    async def mark_occlusion(self, udid: str, elements: list[UIElement], *,
                             interactive_only: bool = True) -> dict:
        """Set `occluded` / `occluded_by` on the interactive elements of a read
        just made, and say what was checked (#816).

        Each element's tap point is hit-tested and the answer placed in the
        read, by the rule `tap_element` refuses by, judged against one read of
        the whole screen taken after every hit-test (`_occlusion_of`). An
        element the check cannot tell about is left unset and counted, never
        called clear: clear is only a hit shown to be the element's.

        Only on an iOS simulator read through the accessibility tree, where
        `tap_element` checks its landings too; elsewhere nothing is set and the
        answer says why. It marks the elements it is given, so a caller holding
        the cached read passes copies. `interactive_only=False` checks every
        element with a frame: a wait for `visible` checks what it matched,
        whatever its type.
        """
        if not self._checks_landing(udid):
            return {"checked": 0, "occluded": 0, "could_not_check": 0,
                    "note": ("occlusion is checked on an iOS simulator read through "
                             "the accessibility tree only; nothing was checked here")}
        targets = [e for e in elements if e.frame
                   and (not interactive_only or e.type.lower() in _INTERACTIVE_TYPES)]
        bounds = self._screen_bounds.get(udid)
        reader = self._ui_backend(udid)
        hits: list[tuple[UIElement, dict]] = []
        unknown = 0
        # Safari's page under its chrome (see `_safari_landing`): the whole
        # screen's tree and the page's viewport, each fetched once, and only
        # when a page element needs them. False: asked, and could not tell.
        safari_tree: list[UIElement] | bool | None = None
        safari_viewport: tuple[float, float] | bool | None = None
        for el in targets:
            el.occluded = el.occluded_by = None
            try:
                x, y = get_tap_point(el)
                if bounds:
                    ox, oy, w, h = bounds
                    if not (ox <= x <= ox + w and oy <= y <= oy + h):
                        el.occluded, el.occluded_by = True, "off_screen"
                        continue
                if el.web_page:
                    if safari_tree is None:
                        cached = self._ui_cache.get(udid)
                        safari_tree = ((cached[0] if cached and time.time() - cached[1]
                                        <= _TREE_FRESH_S else None)
                                       or await self._current_tree(udid) or False)
                    if safari_tree is False:
                        unknown += 1  # whether Safari's bars cover it: unknown
                        continue
                    side = _safari_side(el, y, safari_tree)
                    if side is not None:
                        if safari_viewport is None:
                            safari_viewport = await self._safari_viewport(udid) or False
                        if safari_viewport is False:
                            unknown += 1  # the page could not say: not clear
                            continue
                        if crossed := _outside_viewport(side, y, safari_viewport):
                            cover = _safari_cover(crossed)
                            el.occluded = True
                            el.occluded_by = {k: cover[k] for k in ("type", "label", "identifier")}
                            continue
                hit = _hit_at(await reader.describe_point(udid, x, y), x, y)
            except Exception:
                logger.debug("occlusion hit-test failed", exc_info=True)
                unknown += 1
                continue
            if hit is None:
                unknown += 1  # no answer, or none holding the point: cannot tell
                continue
            hits.append((el, hit))
        # Every hit is judged against one read of the whole screen taken
        # after the hit-tests, never the read being marked: that read predates
        # them, and with children_of it holds only the subtree, so an overlay
        # outside it could not be seen and the row beneath would read clear
        # (CodeRabbit on #834). Without that read, only what the frames alone
        # say stands; whatever needed the tree is unknown.
        current = await self._current_tree(udid) if hits else None
        for el, hit in hits:
            try:
                state, by = _occlusion_of(el, hit, current)
            except Exception:
                logger.debug("could not compare an occlusion hit", exc_info=True)
                state, by = None, None
            if state is None:
                unknown += 1
                continue
            el.occluded, el.occluded_by = state, by
        checked = [e for e in targets if e.occluded is not None]
        return {"checked": len(checked),
                "occluded": sum(1 for e in checked if e.occluded),
                "could_not_check": unknown}

    async def _first_reachable(self, udid: str, matches: list[UIElement]) -> UIElement:
        """For a wait on `visible` (#816): the first of `matches`, in tree
        order, that a tap would reach -- marked by `mark_occlusion`, on a copy
        -- or, when every one checked is covered or off screen, the first,
        marked so. With Settings' search open the root's rows stay in the tree
        behind the suggestions, so "Accessibility" is there twice, and only
        the suggestion can be tapped.

        At most `_VISIBLE_CHECKED` matches are hit-tested, a quarter-second
        each. A check that fails leaves the first match unmarked, which reads
        as visible, as it did before.
        """
        candidates = [m.model_copy() for m in matches[:_VISIBLE_CHECKED]]
        try:
            await self.mark_occlusion(udid, candidates, interactive_only=False)
        except Exception:
            logger.debug("could not check a visible wait's matches", exc_info=True)
            return matches[0]
        # A match with no frame is never visible, so it is never the one taken
        # over a later one that is (CodeRabbit on #837).
        return next((c for c in candidates if c.frame is not None and c.occluded is not True),
                    candidates[0])

    async def _drop_occluded(
        self, udid: str, matches: list[UIElement],
    ) -> tuple[list[UIElement], list[UIElement], list[UIElement] | None]:
        """For a tap that matched several (#816): hit-test them, as
        `get_ui_tree occlusion=true` does, and when exactly one is not shown
        to be covered or off screen, keep only it.

        Returns the matches to go on with, the marked copies of those dropped,
        and the marked copies of all of them, index for index, or None when
        nothing was checked. A match the check cannot tell about is kept: only
        one shown to be unreachable is dropped, so a check that cannot run
        leaves the tap ambiguous, as before. More than `_AMBIGUOUS_CHECKED`
        matches are not checked; a quarter-second each is too much to spend
        on a label every row shares.
        """
        if len(matches) > _AMBIGUOUS_CHECKED:
            return matches, [], None
        copies = [m.model_copy() for m in matches]
        try:
            await self.mark_occlusion(udid, copies, interactive_only=False)
        except Exception:
            logger.debug("could not check an ambiguous tap's matches", exc_info=True)
            return matches, [], None
        # A match with no frame has no point to tap, so it is never the one
        # left (as a visible wait skips one, CodeRabbit on #837).
        reachable = [i for i, c in enumerate(copies)
                     if c.frame is not None and c.occluded is not True]
        if len(reachable) != 1:
            return matches, [], copies
        return ([matches[reachable[0]]],
                [c for c in copies if c.occluded is True], copies)

    async def _still_chosen(
        self, udid: str, fresh: list[UIElement], chosen: UIElement,
    ) -> list[UIElement] | None:
        """For a tap that chose one of several (#816): `chosen` in a fresh
        read, followed by what it is rather than by where it comes in the
        read. The first fresh match is not it: that is how a frameless copy,
        or a covered one that moved and so no longer looks like the one
        dropped, was taken for the target and tapped (CodeRabbit on #838).

        Found where it was, it is the one. Otherwise something moved, and the
        fresh matches are hit-tested again as the first were. Returns the one
        a tap would reach, [] when none is left, or None when the fresh read
        cannot say which: several are left, too many to check, or the check
        failed.
        """
        same = [m for m in fresh if _same_element(m, chosen)]
        if same:
            return same[:1]
        if not fresh:
            return []
        if len(fresh) > _AMBIGUOUS_CHECKED:
            return None
        copies = [m.model_copy() for m in fresh]
        try:
            await self.mark_occlusion(udid, copies, interactive_only=False)
        except Exception:
            logger.debug("could not re-check a chosen tap's matches", exc_info=True)
            return None
        reachable = [m for m, c in zip(fresh, copies)
                     if c.frame is not None and c.occluded is not True]
        return None if len(reachable) > 1 else reachable
