"""tap_element refuses a tap that an overlay sitting inside the target would take (#816).

The pre-tap hit-test counted any hit whose frame lay inside the target's as
the target -- its own label, say. Settings' floating search field (28,808
346x28) lies inside the StandBy row (16,796 370x52), so a tap the field took
answered "ok", and StandBy never opened. Measured on an iOS 27.2 simulator.

A simulator's read is flattened in tree order with each element's depth, so
the target's own parts are the run of elements after it that sit deeper. A hit
inside the target is the target's only if it belongs to that run.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

from server.device.controller import DeviceController
from server.device.controller_ui import _covering_element
from server.device.ui.hit_testing import _hit_is_the_targets
from server.models import DeviceType, UIElement

SIM = "AAAA-1111"


def el(label, x, y, w, h, type_="Button", depth=None, identifier=None):
    return UIElement(type=type_, label=label, identifier=identifier, depth=depth,
                     frame={"x": x, "y": y, "width": w, "height": h})


def hit(label, x, y, w, h, type_="Button"):
    return {"type": type_, "AXLabel": label, "frame": {"x": x, "y": y, "width": w, "height": h}}


# Settings' root, iOS 27.2 simulator, as a read in tree order: the list holds
# the rows, each row its own text, and the search field floats in a container
# of its own, after the list.
APP = el("Settings", 0, 0, 402, 874, "Application", 0)
LIST = el("", 0, 0, 402, 874, "Table", 1)
STANDBY = el("StandBy", 16, 796, 370, 52, "Button", 2, "com.apple.settings.standBy")
STANDBY_TEXT = el("StandBy", 64, 810, 90, 22, "StaticText", 3)
STANDBY_ICON = el("", 24, 806, 32, 32, "Image", 3)
NEXT_ROW = el("Siri", 16, 848, 370, 52, "Button", 2)
SEARCH_BAR = el("", 16, 800, 370, 44, "Group", 1)
SEARCH_FIELD = el("Search", 28, 808, 346, 28, "SearchField", 2)
TREE = [APP, LIST, STANDBY, STANDBY_TEXT, STANDBY_ICON, NEXT_ROW, SEARCH_BAR, SEARCH_FIELD]

FIELD_HIT = hit("Search", 28, 808, 346, 28, "SearchField")


# -- whose the hit is --------------------------------------------------------------

def test_an_overlay_inside_the_target_covers_it_when_the_tree_says_so():
    covering = _covering_element(STANDBY, FIELD_HIT, tree=TREE)
    assert covering is not None
    assert covering["label"] == "Search" and covering["type"] == "SearchField"


def test_without_a_tree_the_frames_still_decide():
    """The behaviour before #816, kept where there is no tree to ask: a hit
    inside the target reads as its child."""
    assert _covering_element(STANDBY, FIELD_HIT) is None


def test_the_targets_own_text_is_still_the_target():
    assert _covering_element(STANDBY, hit("StandBy", 64, 810, 90, 22, "StaticText"),
                             tree=TREE) is None
    assert _covering_element(STANDBY, hit("", 24, 806, 32, 32, "Image"), tree=TREE) is None


def test_an_overlay_saying_what_the_target_says_still_covers_it():
    """A hit with the target's label that sits inside it reads as the target
    read a moment apart (#709), unless the tree places it elsewhere: a
    suggestion titled like the row, floating over it (CodeRabbit on #824)."""
    suggestion = el("StandBy", 28, 808, 346, 28, "Button", 2)
    tree = [APP, LIST, STANDBY, STANDBY_ICON, NEXT_ROW, SEARCH_BAR, suggestion]
    covering = _covering_element(STANDBY, hit("StandBy", 28, 808, 346, 28), tree=tree)
    assert covering is not None and covering["label"] == "StandBy"
    assert _covering_element(STANDBY, hit("StandBy", 28, 808, 346, 28)) is None


def test_a_hit_the_tree_does_not_list_belongs_to_the_smallest_element_holding_it():
    """A part the read left out, inside the row's text, is the row's."""
    assert _covering_element(STANDBY, hit("", 70, 812, 20, 10, "Image"), tree=TREE) is None


def test_the_next_rows_parts_are_not_the_targets():
    """A sibling row's text sits after the target in the read but no deeper:
    the target's run ends at the first element as shallow as it is."""
    tall = el("StandBy", 16, 796, 370, 120, "Button", 2)
    siri_text = el("Siri", 64, 862, 40, 22, "StaticText", 3)
    tree = [APP, LIST, tall, STANDBY_TEXT, NEXT_ROW, siri_text]
    assert _hit_is_the_targets(tall, siri_text.frame, tree) is False


def test_a_wrapper_the_same_size_as_the_target_is_not_on_top():
    """Ties go to the element first in the read, which can be a wrapper around
    the target with the same frame: a container, never an overlay."""
    wrapper = el("", 16, 796, 370, 52, "Cell", 2)
    row = el("StandBy", 16, 796, 370, 52, "Button", 3)
    text = el("StandBy", 64, 810, 90, 22, "StaticText", 4)
    tree = [APP, LIST, wrapper, row, text]
    assert _covering_element(row, hit("", 30, 800, 5, 5, "Other"), tree=tree) is None


def test_a_tree_that_cannot_say_leaves_the_frames_to_decide():
    """Not in the tree, no depths, or the hit's owner placed by probing: each
    is a check that could not run, which must not refuse a tap."""
    assert _hit_is_the_targets(STANDBY, FIELD_HIT["frame"], [APP, LIST, SEARCH_FIELD]) is None
    flat = [e.model_copy(update={"depth": None}) for e in TREE]
    assert _hit_is_the_targets(flat[2], FIELD_HIT["frame"], flat) is None
    probed = SEARCH_FIELD.model_copy(update={"depth": None})
    assert _hit_is_the_targets(STANDBY, FIELD_HIT["frame"],
                               [APP, LIST, STANDBY, STANDBY_TEXT, probed]) is None
    assert _covering_element(STANDBY, FIELD_HIT, tree=[APP, LIST, SEARCH_FIELD]) is None


def test_the_phone_path_is_unchanged():
    """The phone's push is flat and judged by `screen` (#664); `tree` is the
    simulator's, and a leaf hit-test never reaches it."""
    push = [APP, STANDBY.model_copy(update={"depth": None}),
            SEARCH_FIELD.model_copy(update={"depth": None})]
    target = push[1]
    for h in (FIELD_HIT, hit("StandBy", 64, 810, 90, 22, "StaticText")):
        assert (_covering_element(target, h, leaf=True, screen=push, tree=TREE)
                == _covering_element(target, h, leaf=True, screen=push))


# -- the controller ----------------------------------------------------------------

def _controller(*, cache=None, cached_at=None, backend_name="sim-bridge"):
    ctrl = DeviceController()
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl.resolve_udid = AsyncMock(return_value=SIM)
    ctrl.get_ui_elements = AsyncMock(return_value=([STANDBY], SIM))
    ctrl._warn_if_input_is_suppressed = AsyncMock()
    backend = MagicMock()
    backend.tap = AsyncMock()
    backend.describe_point = AsyncMock(return_value=FIELD_HIT)
    ctrl._ui_backend = MagicMock(return_value=backend)
    ctrl.wait_for_settle = AsyncMock(return_value={"settled": True})
    if cache is not None:
        ctrl._ui_cache[SIM] = (cache, time.time() if cached_at is None else cached_at)
        ctrl._ui_cache_backend[SIM] = backend_name
    return ctrl, backend


async def _tap(ctrl, **kwargs):
    with patch("server.device.controller_ui._capture_screenshot", AsyncMock(return_value=None)):
        return await ctrl.tap_element(skip_stability_check=True, **kwargs)


def _reads(ctrl, current, backend=None):
    """The lookup reads the target; a read taken uncached is the screen now,
    and records which backend served it, as a real read does."""
    async def read(udid=None, use_cache=True, **kwargs):
        if use_cache:
            return [STANDBY], SIM
        if isinstance(current, Exception):
            raise current
        if backend is not None:
            ctrl._ui_cache_backend[SIM] = backend
        return current, SIM
    ctrl.get_ui_elements = AsyncMock(side_effect=read)


async def test_standby_under_the_search_field_is_not_tapped():
    ctrl, backend = _controller(cache=TREE)
    _reads(ctrl, TREE)
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "obstructed", result
    assert result["reason"] == "covered"
    assert result["covered_by"]["type"] == "SearchField"
    backend.tap.assert_not_called()
    # Confirmed on a read taken after the hit-test, not the cached one alone.
    assert any(c.kwargs.get("use_cache") is False for c in ctrl.get_ui_elements.await_args_list)


async def test_an_overlay_gone_since_the_cached_read_does_not_refuse():
    """The cached read has the search field; since then it has gone and a part
    of the row sits exactly where it was, saying what it said. Nothing in the
    old read can tell them apart, so the read taken now decides (CodeRabbit
    on #824)."""
    lookalike = el("Search", 28, 808, 346, 28, "SearchField", 3)
    now = [APP, LIST, STANDBY, STANDBY_TEXT, lookalike, NEXT_ROW]
    ctrl, backend = _controller(cache=TREE)
    _reads(ctrl, now)
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()


async def test_a_read_that_cannot_be_had_does_not_refuse():
    ctrl, backend = _controller(cache=TREE)
    _reads(ctrl, RuntimeError("sim-bridge gone"))
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()


async def test_a_stale_read_does_not_decide():
    """An entry outlives its screen: one older than the bound is not asked,
    and the tap goes ahead as it did before #816."""
    ctrl, backend = _controller(cache=TREE, cached_at=time.time() - 3600)
    _reads(ctrl, TREE)  # a fresh read would confirm, so only the guard keeps it ok
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()


async def test_the_phones_push_is_not_read_as_a_tree():
    """A cached push is flat and has no depths to place a hit by; the
    simulator's tap path must not take it for a tree."""
    ctrl, backend = _controller(cache=TREE, backend_name="coredevice")
    # The read taken now is the simulator's and would confirm: only the guard
    # on the cached push keeps the tap ok.
    _reads(ctrl, TREE, backend="sim-bridge")
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()


def test_a_tree_that_does_not_hold_the_hit_does_not_refuse():
    """The read predates the hit-test. If the overlay has gone and a part of
    the target has moved, the hit is that part at its new frame, which the
    old read would place inside the overlay that is no longer there. The
    tree must hold the hit itself to refuse (CodeRabbit on #824)."""
    moved_text = hit("StandBy", 64, 812, 90, 22, "StaticText")
    assert _hit_is_the_targets(STANDBY, moved_text["frame"], TREE) is None
    assert _covering_element(STANDBY, moved_text, tree=TREE) is None
    # Within half a point it is still the overlay, and still covers.
    assert _covering_element(STANDBY, hit("Search", 28.3, 808, 346, 28, "SearchField"),
                             tree=TREE) is not None


def test_a_part_moved_to_where_the_overlay_was_does_not_refuse():
    """The overlay has gone and a part of the target now sits exactly where it
    was. The frame matches the old read's overlay; what the hit says does not,
    so the tree cannot tell them apart and must not refuse (CodeRabbit on
    #824)."""
    moved = hit("StandBy", 28, 808, 346, 28, "StaticText")
    assert _hit_is_the_targets(STANDBY, moved["frame"], TREE, moved) is None
    assert _covering_element(STANDBY, moved, tree=TREE) is None
    unnamed = hit("", 28, 808, 346, 28, "SearchField")
    assert _covering_element(STANDBY, unnamed, tree=TREE) is None
    # The overlay itself, still there, still covers.
    assert _hit_is_the_targets(STANDBY, FIELD_HIT["frame"], TREE, FIELD_HIT) is False


def test_an_overlay_the_same_size_as_a_part_of_the_target_still_covers():
    """A part of the target listed before an overlay of the same frame wins a
    tie by size; what the hit says picks the overlay (CodeRabbit on #824)."""
    text = STANDBY_TEXT.model_copy(update={"frame": dict(SEARCH_FIELD.frame)})
    tree = [APP, LIST, STANDBY, text, STANDBY_ICON, NEXT_ROW, SEARCH_BAR, SEARCH_FIELD]
    assert _hit_is_the_targets(STANDBY, FIELD_HIT["frame"], tree, FIELD_HIT) is False
    assert _covering_element(STANDBY, FIELD_HIT, tree=tree) is not None
    # The part itself, hit, is still the target's.
    part = hit("StandBy", 28, 808, 346, 28, "StaticText")
    assert _hit_is_the_targets(STANDBY, part["frame"], tree, part) is True
    # Alike in every field, one the target's and one not: the tree cannot say.
    twin = SEARCH_FIELD.model_copy(update={"depth": 3})
    tree = [APP, LIST, STANDBY, twin, NEXT_ROW, SEARCH_BAR, SEARCH_FIELD]
    assert _hit_is_the_targets(STANDBY, FIELD_HIT["frame"], tree, FIELD_HIT) is None


async def test_a_fresh_read_from_the_push_is_not_read_as_a_tree():
    """The confirming read has no depths if the push served it, so it cannot
    confirm a refusal (#816)."""
    ctrl, backend = _controller(cache=TREE)
    _reads(ctrl, TREE, backend="coredevice")
    result = await _tap(ctrl, label="StandBy", element_type="Button")

    assert result["status"] == "ok", result
    backend.tap.assert_awaited_once()
