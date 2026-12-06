"""A Safari page element under Safari's chrome is not where a tap lands.

Safari draws the page under its translucent bar, and the bar takes every touch
below the page's viewport, across the whole width. The bar's background is no
accessibility element, so the hit-test sees through it to the page, and
`tap_element` answered ok for taps the bar took: "Learn more" on example.com,
centred at y=870 on an 874 pt screen, tapped and nothing happened.

Measured on iOS 27.2, iPhone 17 Pro, with a page that logs the y of every
touch: the viewport ran from y=62 to 776 with the toolbar expanded and to 816
with it collapsed, and no touch below that reached the page, whatever its x.
Only the page knows where its viewport is, so it is asked, and only for a page
element near the chrome.

What goes wrong here is an answer the page did not give: a refusal when the
page could not be asked, a pass when it could not, or a question asked on every
tap.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.device.controller import DeviceController
from server.device.controller_ui import (
    _page_viewport,
    _safari_bars,
    _safari_side,
)
from server.models import DeviceType, UIElement
from tests.test_scroll_sweep_behaviour import ROW, SCREEN, TOP, ListScreen

SIM = "SAFARI-0001"


def el(type_, label, x, y, w, h, *, web=False, identifier=None):
    return UIElement(type=type_, label=label, identifier=identifier,
                     frame={"x": x, "y": y, "width": w, "height": h},
                     web_page=True if web else None)


APP = el("Application", "Safari", 0, 0, 402, 874)
#: The expanded toolbar, as sim-bridge lists it.
TOOLBAR = [el("Button", "Back", 34, 792, 48, 48, identifier="BackButton"),
           el("TextField", "Address", 168, 806, 66, 20, identifier="TabBarItemTitle"),
           el("Button", "Tabs", 320, 792, 48, 48, identifier="TabOverviewButton")]
ROOT = el("Group", "buttons", 0, 62, 402, 2000, web=True)
MID = el("Button", "Mid", 40, 652, 160, 24, web=True)      # tap point 664
NEAR = el("Button", "Near", 40, 750, 160, 24, web=True)    # 762: near, inside
UNDER = el("Button", "Under", 40, 790, 160, 24, web=True)  # 802: under the bar
TREE = [APP, *TOOLBAR, ROOT, MID, NEAR, UNDER]


def answer(scroll_y=0, inner_h=714, scale=1, doc_h=2000, **extra):
    return {"threw": False, "type": "string",
            "value": json.dumps([scroll_y, inner_h, scale, doc_h]), **extra}


# -- when the page is asked --------------------------------------------------------


def test_a_page_element_near_the_bar_asks():
    assert _safari_side(UNDER, 802, TREE) == "below"
    assert _safari_side(NEAR, 762, TREE) == "below"


def test_a_page_element_clear_of_the_chrome_does_not():
    """Most taps: the inspector is not touched for them."""
    assert _safari_side(MID, 664, TREE) is None


def test_a_page_element_under_the_status_bar_asks():
    top = el("Link", "Top", 20, 40, 80, 20, web=True)
    assert _safari_side(top, 50, [*TREE, top]) == "above"


def test_a_native_element_never_asks():
    """The toolbar's own buttons are the chrome, not under it."""
    assert _safari_side(TOOLBAR[0], 816, TREE) is None


def test_another_app_does_not_ask():
    other = [el("Application", "Probe", 0, 0, 402, 874), *TREE[1:]]
    assert _safari_side(UNDER, 802, other) is None


def test_the_collapsed_bar_is_found_by_its_address_field():
    """Collapsed, the bar is one narrow field at y=837, and the viewport ends
    at 816: an element at 800 is near enough to ask about."""
    field = el("TextField", "Address", 176, 837, 49, 14, identifier="TabBarItemTitle")
    tree = [APP, field, ROOT, UNDER]
    assert _safari_side(UNDER, 802, tree) == "below"
    assert _safari_side(MID, 664, tree) is None


def test_with_no_chrome_listed_the_foot_of_the_screen_is_the_bar():
    tree = [APP, ROOT, MID, UNDER]
    assert _safari_side(UNDER, 820, tree) == "below"
    assert _safari_side(MID, 664, tree) is None


# -- what the page's answer says ---------------------------------------------------


def test_the_viewport_is_the_root_top_plus_the_scroll():
    """Measured: a root at y=-441 on a page scrolled 503 put the viewport's top
    at 62, where the page's own touches placed it."""
    scrolled = el("Group", "probe", 0, -441, 402, 3000, web=True)
    assert _page_viewport([APP, scrolled], answer(503, 714, 1, 3000)) == (62, 776)


def test_a_root_that_is_not_the_document_is_not_believed():
    assert _page_viewport(TREE, answer(doc_h=1200)) is None


def test_a_zoomed_page_is_not_believed():
    assert _page_viewport(TREE, answer(scale=1.5)) is None


@pytest.mark.parametrize("bad", [
    None,
    {"threw": True, "exception": "ReferenceError"},
    {"threw": False, "type": "string", "value": "not json"},
    {"threw": False, "type": "string", "value": "[1, 2]"},
    {"threw": False, "type": "number", "value": 3},
])
def test_an_answer_that_is_not_one_is_not_believed(bad):
    assert _page_viewport(TREE, bad) is None


def test_no_page_root_is_no_viewport():
    assert _page_viewport([APP, *TOOLBAR], answer()) is None


# -- tap_element ------------------------------------------------------------------


def _controller(target, page_answer, tree=TREE, *, full_read_fails=False):
    """`page_answer`: what the page says, or an exception the ask raises.
    `full_read_fails`: a read of the whole screen fails, a filtered one not."""
    ctrl = DeviceController()
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl._screen_bounds[SIM] = (0.0, 0.0, 402.0, 874.0)
    ctrl.resolve_udid = AsyncMock(return_value=SIM)

    async def read(udid=None, use_cache=True, filter_label=None, **_k):
        if filter_label:
            return [e for e in tree if e.label == filter_label], SIM
        if full_read_fails:
            raise RuntimeError("the read timed out")
        return list(tree), SIM
    ctrl.get_ui_elements = AsyncMock(side_effect=read)
    ctrl._warn_if_input_is_suppressed = AsyncMock()
    backend = MagicMock()
    backend.tap = AsyncMock()
    # The hit-test sees the page through the bar, as measured.
    backend.describe_point = AsyncMock(side_effect=lambda _u, x, y: {
        "type": target.type, "AXLabel": target.label, "frame": target.frame})
    ctrl._ui_backend = MagicMock(return_value=backend)

    async def on_page(udid, bundle_id, page_id, timeout, act, *, wait=None):
        assert bundle_id == "com.apple.mobilesafari"
        ctrl.waits.append(wait)
        if isinstance(page_answer, Exception):
            raise page_answer
        return page_answer
    ctrl.waits = []
    ctrl._on_simulator_page = AsyncMock(side_effect=on_page)
    return ctrl, backend


async def _tap(ctrl, label):
    with patch("server.device.controller_ui._capture_screenshot",
               AsyncMock(return_value=None)):
        return await ctrl.tap_element(label=label, skip_stability_check=True,
                                      scroll_to_find=False)


async def test_an_element_under_the_toolbar_is_not_tapped():
    ctrl, backend = _controller(UNDER, answer())
    result = await _tap(ctrl, "Under")

    assert result["status"] == "obstructed", result
    assert result["reason"] == "covered"
    assert result["covered_by"]["label"] == "Safari's toolbar"
    assert "776" in result["detail"] and "scroll_to_element" in result["detail"]
    backend.tap.assert_not_called()


async def test_an_element_near_the_toolbar_but_inside_the_page_is_tapped():
    ctrl, backend = _controller(NEAR, answer())
    result = await _tap(ctrl, "Near")

    assert result["status"] == "ok", result
    assert "landing_unchecked" not in result
    backend.tap.assert_awaited_once()
    ctrl._on_simulator_page.assert_awaited_once()


async def test_the_collapsed_toolbar_gives_the_page_more_room():
    """Collapsed, the viewport runs to 816: the same element is now inside."""
    ctrl, backend = _controller(UNDER, answer(inner_h=754))
    result = await _tap(ctrl, "Under")
    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()


async def test_an_element_clear_of_the_chrome_does_not_ask_the_page():
    ctrl, backend = _controller(MID, answer())
    result = await _tap(ctrl, "Mid")

    assert result["status"] == "ok", result
    ctrl._on_simulator_page.assert_not_called()


#: Bars close together: a top bar ending at 400 and a bottom bar from 440, with
#: the page between 410 and 430. A point at 405 is in reach of both.
CLOSE = [APP, el("RadioButton", "Tab", 70, 360, 120, 40),
         el("Button", "Back", 34, 440, 48, 48, identifier="BackButton"),
         el("Group", "buttons", 0, 410, 402, 2000, web=True)]
EDGE = el("Button", "Edge", 40, 395, 160, 20, web=True)       # tap point 405


async def test_a_point_in_reach_of_both_bars_is_checked_at_both_edges():
    """It was checked only at the bottom edge, and 405 is above the page's
    top, under the top bar: tapped, the bar took it (CodeRabbit on #856)."""
    assert _safari_side(EDGE, 405, [*CLOSE, EDGE]) == "both"
    ctrl, backend = _controller(EDGE, answer(inner_h=20), tree=[*CLOSE, EDGE])
    result = await _tap(ctrl, "Edge")

    assert result["status"] == "obstructed", result
    assert result["covered_by"]["label"] == "the status bar"
    backend.tap.assert_not_called()


async def test_a_page_that_cannot_be_asked_taps_and_says_so():
    """Could not ask is not "under the bar": the tap goes ahead, as it always
    did, and the answer says no check stood behind it."""
    ctrl, backend = _controller(UNDER, RuntimeError("no inspector"))
    result = await _tap(ctrl, "Under")

    assert result["status"] == "ok", result
    assert result["landing_unchecked"] is True
    assert "toolbar" in result["warning"]
    backend.tap.assert_awaited_once()


async def test_an_answer_that_cannot_be_placed_taps_and_says_so():
    ctrl, backend = _controller(UNDER, answer(doc_h=1200))
    result = await _tap(ctrl, "Under")
    assert result["status"] == "ok", result
    assert result["landing_unchecked"] is True


async def test_the_unchecked_warning_does_not_outlive_its_tap():
    ctrl, _ = _controller(UNDER, RuntimeError("no inspector"))
    assert (await _tap(ctrl, "Under"))["landing_unchecked"] is True
    ctrl._on_simulator_page.side_effect = None
    ctrl._on_simulator_page.return_value = answer()
    mid = await _tap(ctrl, "Mid")
    assert "landing_unchecked" not in mid and "warning" not in mid


async def test_an_unchecked_tap_refused_for_another_reason_leaves_no_warning_behind():
    """The page could not be asked, and the ordinary hit-test then refused the
    tap: the warning was never delivered, and must not ride on the next tap."""
    ctrl, backend = _controller(UNDER, RuntimeError("no inspector"))
    backend.describe_point.side_effect = lambda _u, x, y: {
        "type": "Button", "AXLabel": "Banner",
        "frame": {"x": 100, "y": 795, "width": 150, "height": 30}}
    assert (await _tap(ctrl, "Under"))["status"] == "obstructed"

    backend.describe_point.side_effect = lambda _u, x, y: {
        "type": MID.type, "AXLabel": MID.label, "frame": MID.frame}
    mid = await _tap(ctrl, "Mid")
    assert mid["status"] == "ok", mid
    assert "landing_unchecked" not in mid and "warning" not in mid


async def test_a_screen_that_cannot_be_read_taps_and_says_so():
    """The target was found by a filtered read, and the whole screen could not
    be read: whether Safari's bar is there is unknown, which is not clear
    (CodeRabbit on #856)."""
    ctrl, backend = _controller(UNDER, answer(), full_read_fails=True)
    result = await _tap(ctrl, "Under")

    assert result["status"] == "ok", result
    assert result["landing_unchecked"] is True
    assert "could not be read" in result["warning"]
    backend.tap.assert_awaited_once()


async def test_the_viewport_is_placed_by_a_read_taken_after_the_page_answered():
    """The viewport's place on screen does not move as the page scrolls; the
    root's y does, by the scroll. A root from a cached read taken before the
    page scrolled 503 pt, added to the live scroll, put the viewport's top at
    565 and refused a control at 100 that was in plain view (CodeRabbit on
    #856)."""
    fixed = el("Button", "Fixed", 40, 88, 160, 24, web=True)      # tap point 100
    live = [APP, *TOOLBAR, ROOT.model_copy(update={"frame": {**ROOT.frame, "y": 62 - 503}}),
            fixed]
    stale = [APP, *TOOLBAR, ROOT, fixed]
    ctrl, backend = _controller(fixed, answer(scroll_y=503), tree=live)
    ctrl._ui_cache[SIM] = (stale, time.time())
    result = await _tap(ctrl, "Fixed")

    assert result["status"] == "ok", result
    assert "landing_unchecked" not in result
    backend.tap.assert_awaited_once()


async def test_the_viewport_question_does_not_wait_behind_another_web_call():
    """An evaluate_web_js holding the connection for up to a minute held up
    every near-bar tap, occlusion read and `visible` wait behind it before
    their own 4 s began (CodeRabbit on #856). The question waits a second,
    then the landing goes unchecked -- and the lock is not leaked."""
    ctrl = DeviceController()
    ctrl._booted_simulator_count = AsyncMock(return_value=1)
    lock = ctrl._web_inspector_op_lock
    await lock.acquire()
    try:
        started = time.monotonic()
        viewport = await asyncio.wait_for(ctrl._safari_viewport(SIM), 10)
        assert viewport is None
        assert time.monotonic() - started < 3
    finally:
        lock.release()
    assert not lock.locked()


#: get_web_content's elements, merged into later reads for a minute, with no
#: web_page: they are the page, not Safari's chrome.
OVERLAY = [UIElement(type="Button", label=f"Web {y}", frame={"x": 20, "y": y, "width": 80,
                                                           "height": 37},
                     extra_attrs={"source": source})
           for y, source in ((400, "web-inspector"), (450, "web-probe"))]


def test_a_read_pages_elements_are_not_taken_for_safaris_bars():
    """Taken for chrome, one ending at 437 and one starting at 450 put the
    sweep's drag points at 497 and 390, and every drag ran backwards."""
    assert _safari_bars([*TREE, *OVERLAY]) == _safari_bars(TREE)


# -- get_ui_tree occlusion=true, and wait_for_element visible -----------------------


def _hit_test(tree):
    """The hit-test as measured: it sees through Safari's bars to the page,
    answering the smallest element whose frame holds the point."""
    def describe(_u, x, y):
        holding = [e for e in tree if e.frame
                   and e.frame["x"] <= x <= e.frame["x"] + e.frame["width"]
                   and e.frame["y"] <= y <= e.frame["y"] + e.frame["height"]]
        if not holding:
            return None
        e = min(holding, key=lambda e: e.frame["width"] * e.frame["height"])
        return {"type": e.type, "AXLabel": e.label, "frame": e.frame}
    return describe


async def test_occlusion_marks_the_element_under_the_toolbar():
    ctrl, backend = _controller(UNDER, answer())
    backend.describe_point.side_effect = _hit_test(TREE)
    tree = [e.model_copy() for e in TREE]
    report = await ctrl.mark_occlusion(SIM, tree)

    by = {e.label: e for e in tree}
    assert by["Under"].occluded is True
    assert by["Under"].occluded_by == {"type": "Other", "label": "Safari's toolbar",
                                       "identifier": None}
    # Inside the page, and shown clear by its own hit-test -- not merely
    # left unchecked (CodeRabbit on #856).
    assert by["Near"].occluded is False
    assert report["occluded"] == 1
    ctrl._on_simulator_page.assert_awaited_once()  # once for the whole read


async def test_occlusion_that_cannot_read_the_screen_does_not_call_it_clear():
    ctrl, _ = _controller(UNDER, answer(), full_read_fails=True)
    tree = [e.model_copy() for e in TREE]
    report = await ctrl.mark_occlusion(SIM, tree)

    by = {e.label: e for e in tree}
    assert by["Under"].occluded is None and by["Near"].occluded is None
    assert report["could_not_check"] >= 2


async def test_occlusion_that_cannot_ask_the_page_does_not_call_it_clear():
    ctrl, _ = _controller(UNDER, RuntimeError("no inspector"))
    tree = [e.model_copy() for e in TREE]
    report = await ctrl.mark_occlusion(SIM, tree)

    by = {e.label: e for e in tree}
    assert by["Under"].occluded is None and by["Near"].occluded is None
    assert report["could_not_check"] >= 2


# -- scroll_to_element -------------------------------------------------------------


class SafariPage(ListScreen):
    """ListScreen's rows as a Safari page: web elements, under a toolbar at
    the foot of the screen, with a viewport that ends above it."""

    def __init__(self, viewport, *, bar_y=SCREEN["height"] - 82, strip_end=None, **kw):
        super().__init__(lazy=False, **kw)
        #: Where a tab strip at the top ends, as in landscape; None for none.
        self.strip_end = strip_end
        self._ui_cache = {}
        self._ui_cache_backend = {}
        self.coredevice_ax = MagicMock(TOOL_NAME="coredevice-ax")
        self.viewport = viewport
        self.bar_y = bar_y
        self.asked = 0
        #: Every drag's (start, end) y.
        self.strokes: list[tuple[float, float]] = []

    def _ui_backend(self, udid):
        backend = super()._ui_backend(udid)
        swipe = backend.swipe.side_effect

        async def recorded(_udid, x1, y1, x2, y2, *a, **k):
            self.strokes.append((y1, y2))
            return await swipe(_udid, x1, y1, x2, y2, *a, **k)
        backend.swipe = AsyncMock(side_effect=recorded)
        return backend

    async def get_ui_elements(self, *a, **kw):
        els, udid = await super().get_ui_elements(*a, **kw)
        if kw.get("filter_type") == "Application":
            return [els[0].model_copy(update={"label": "Safari"})], udid
        rows = [e.model_copy(update={"web_page": True}) for e in els if e.type == "Cell"]
        if kw.get("filter_label") or kw.get("filter_identifier"):
            return rows, udid
        app = UIElement(type="Application", label="Safari",
                        frame={"x": 0, "y": 0, **SCREEN})
        bar = UIElement(type="Button", label="Back", identifier="BackButton",
                        frame={"x": 34, "y": self.bar_y, "width": 48, "height": 48})
        chrome = [bar]
        if self.strip_end is not None:
            chrome.append(UIElement(type="RadioButton", label="", frame={
                "x": 70, "y": self.strip_end - 32, "width": 120, "height": 32}))
        return [app, *chrome, *rows], udid

    async def _safari_viewport(self, udid):
        self.asked += 1
        return self.viewport


async def test_scroll_to_element_does_not_stop_on_a_row_under_the_toolbar():
    """Row 15 rests with its tap point at 782: above the home indicator, so the
    sweep's own rule calls it in view, and under the toolbar, which the page's
    viewport (ending 776) says. Stopping there sends the caller back to a tap
    that is refused, with nothing left to scroll."""
    screen = SafariPage(viewport=(62.0, 776.0))
    assert TOP + 15 * ROW + ROW / 2 == 782
    found = await screen._ios_scroll_to_element("SIM", None, "row_15", max_swipes=5)

    assert found is not None
    assert screen.swipes(), "the sweep stopped on a row under the toolbar"
    _, cy = found.frame["x"], found.frame["y"] + found.frame["height"] / 2
    assert cy < 776
    assert screen.asked >= 1


async def test_the_sweep_never_drags_from_safaris_bar():
    """A drag that starts on Safari's bottom bar opens the tab overview. At the
    largest text size on an iPhone SE the bar reached up to y=540, above where
    the sweep's fractions put the drag (567): the first swipe opened the
    overview and the sweep hunted through it. Every drag keeps clear of it."""
    screen = SafariPage(viewport=(62.0, 560.0), bar_y=600.0)
    await screen._ios_scroll_to_element("SIM", None, "row_40", max_swipes=5)

    assert screen.strokes, "the sweep did not swipe"
    assert all(max(a, b) <= 600.0 - 60.0 for a, b in screen.strokes), screen.strokes


async def test_a_row_above_the_page_is_brought_down_into_it():
    """In landscape the page began at y=110, under a tab strip, and the sweep's
    own top bound is 50. A row between the two is refused as under the strip
    -- and the swipe toward it was chosen by the bound of 50, which put the row
    below the top already, so it was dragged up: further under the strip, on
    every swipe until the budget ran out (CodeRabbit on #856).

    Here the strip ends at 170 and the page begins at 180; row 10 rests at 130."""
    screen = SafariPage(viewport=(180.0, 776.0), strip_end=170.0, offset=410.0)
    assert TOP + 10 * ROW - 410.0 == 130
    found = await screen._ios_scroll_to_element("SIM", None, "row_10", max_swipes=5)

    assert screen.strokes and all(a < b for a, b in screen.strokes), screen.strokes
    assert found is not None
    assert found.frame["y"] + found.frame["height"] / 2 >= 180 + 3


async def test_a_target_taller_than_the_page_band_is_brought_to_rest_in_it():
    """Aimed with its top just under the page's top, a 1350 pt target's centre
    rests below the viewport, and the sweep swung it between two positions
    both out of view until the budget ran out (CodeRabbit on #856). Its centre
    has to land inside: the top is aimed high enough for that."""
    screen = SafariPage(viewport=(180.0, 776.0), row=1350.0, offset=1320.0)
    assert TOP + 1350.0 - 1320.0 == 130
    found = await screen._ios_scroll_to_element("SIM", None, "row_1", max_swipes=6)

    assert found is not None, screen.strokes
    cy = found.frame["y"] + found.frame["height"] / 2
    assert found.frame["y"] >= 50 and cy < 776 - 6


async def test_with_no_room_between_safaris_bars_the_sweep_does_not_drag():
    """A top bar ending at 400 and a bottom bar from 440 leave the drag
    points crossed once each is kept 60 pt clear: a drag there ran the wrong
    way, or started on a bar. The sweep says so and drags nothing."""
    screen = SafariPage(viewport=(410.0, 430.0), strip_end=400.0, bar_y=440.0)
    found = await screen._ios_scroll_to_element("SIM", None, "row_40", max_swipes=5)
    assert found is None
    assert screen.strokes == []


async def test_the_least_swipe_does_not_carry_a_target_across_its_band():
    """A 1350 pt target at 100: its tap point (775) is under the bar, and
    its top may rest between 50 and 95. The least swipe moved it 72 pt, to
    28, and the next back to 100, until the budget ran out (CodeRabbit on
    #856)."""
    screen = SafariPage(viewport=(180.0, 776.0), row=1350.0, offset=1350.0)
    assert TOP + 1350.0 - 1350.0 == 100
    found = await screen._ios_scroll_to_element("SIM", None, "row_1", max_swipes=6)

    assert found is not None, screen.strokes
    assert 50 <= found.frame["y"] < 95
    assert len(screen.strokes) == 1, screen.strokes


async def test_scroll_to_element_stops_on_a_row_inside_the_page():
    screen = SafariPage(viewport=(62.0, 816.0))
    found = await screen._ios_scroll_to_element("SIM", None, "row_15", max_swipes=5)
    assert found is not None
    assert not screen.swipes()


# -- the matrix: the layouts measured on iOS 27.2 ----------------------------------
#
# Each case is the chrome a simulator listed and the viewport its page reported,
# with the touch sweep's own finding: the last point that reached the page and
# the first the chrome took.

def _outside(side, y, viewport):
    from server.device.controller_ui import _outside_viewport
    return _outside_viewport(side, y, viewport)


IPAD = el("Application", "Safari", 0, 0, 820, 1180)
IPAD_CHROME = [el("Button", "Back", 66, 32, 44, 44),
               el("Button", "Address", 230, 32, 360, 44),
               el("RadioButton", "", 12, 88, 156, 32),       # the tab strip, to 120
               el("Button", "Close", 651, 88, 32, 32)]


def test_an_ipads_top_bar_is_asked_past_the_status_bar():
    """The iPad's page began at y=132 under its tab strip -- past a fixed
    100 pt band, which would have left an element at 125 answering ok."""
    under = el("Link", "Under", 20, 115, 80, 20, web=True)    # tap point 125
    tree = [IPAD, *IPAD_CHROME, ROOT, under]
    assert _safari_side(under, 125, tree) == "above"
    assert _outside("above", 125, (132, 1180))
    assert not _outside("above", 140, (132, 1180))


def test_an_ipad_page_with_no_bottom_bar_runs_to_the_foot():
    near_foot = el("Link", "Foot", 20, 1150, 80, 20, web=True)
    tree = [IPAD, *IPAD_CHROME, ROOT, near_foot]
    assert _safari_side(near_foot, 1160, tree) == "below"
    assert not _outside("below", 1160, (132, 1180))


LANDSCAPE = el("Application", "Safari", 0, 0, 874, 402)
LANDSCAPE_CHROME = [el("Button", "Back", 70, 10, 44, 44),
                    el("RadioButton", "", 70, 66, 120, 32)]  # tab strip, to 98


def test_landscape_puts_the_bar_at_the_top():
    """The 17 Pro in landscape: the page began at 110, under a tab strip."""
    under = el("Link", "Under", 200, 95, 80, 20, web=True)    # tap point 105
    tree = [LANDSCAPE, *LANDSCAPE_CHROME, ROOT, under]
    assert _safari_side(under, 105, tree) == "above"
    assert _outside("above", 105, (110, 402))


#: The largest accessibility text size on an iPhone SE (375x667): the bottom
#: bar is two rows, with the address row above the buttons, and the viewport
#: ended at 508.
SE = el("Application", "Safari", 0, 0, 375, 667)
SE_AX5_CHROME = [el("Button", "Page Menu", 20, 540, 44, 56),
                 el("TextField", "Address", 70, 548, 230, 40),
                 el("Button", "Back", 20, 599, 48, 48)]


def test_a_two_row_bar_at_the_largest_text_size_is_asked_from_its_top_row():
    """Only the buttons' row lies in the screen's bottom 15% (from 567), so a
    band measured from it starts at 539 and leaves an element at 520 -- under
    the address row, below the viewport's foot at 508 -- answering ok."""
    under = el("Link", "Under", 20, 510, 80, 20, web=True)    # tap point 520
    tree = [SE, *SE_AX5_CHROME, ROOT, under]
    assert _safari_side(under, 520, tree) == "below"
    assert _outside("below", 520, (20, 508))


def test_the_collapsed_bar_takes_a_few_points_inside_the_viewport():
    """Collapsed, the 17 Pro's page reported its foot at 816, and touches
    stopped reaching it at 812."""
    assert _outside("below", 812, (62, 816))
    assert not _outside("below", 808, (62, 816))


def test_a_collapsed_top_bar_takes_a_couple_of_points_too():
    """Landscape, collapsed: the page reported its top at 109, a touch at
    109 missed it and one at 111 reached it."""
    assert _outside("above", 109, (109, 401))
    assert not _outside("above", 112, (109, 401))


def test_a_root_three_points_taller_than_the_document_is_believed():
    """Measured with the bar collapsed: a root 3003 tall on a 3000 page."""
    root = el("Group", "probe", 0, 62, 402, 3003, web=True)
    assert _page_viewport([APP, root], answer(0, 754, 1, 3000)) == (62, 816)
    far = el("Group", "probe", 0, 62, 402, 3020, web=True)
    assert _page_viewport([APP, far], answer(0, 754, 1, 3000)) is None
