"""An input that raised may still have reached the screen (#879).

A sim-bridge timeout on a swipe that landed, a gesture whose reply was lost:
the device moved, and the call failed anyway. The cached tree and web overlay
are then from before the move, and a lookup inside the cache's freshness
window would tap where things used to be. So every write that can move the
screen invalidates the cache whether it returned or raised.

Each test fails its backend after the call and asserts the cache was dropped.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.device.controller import DeviceController
from server.models import DeviceError, DeviceType, UIElement
from tests.test_device_controller import _feed_reads

UDID = "AAAA-1111"


class Landed(DeviceError):
    """The write went through, and the reply did not."""


def _ctrl() -> DeviceController:
    ctrl = DeviceController()
    ctrl._device_type_cache[UDID] = DeviceType.SIMULATOR
    ctrl.resolve_udid = AsyncMock(return_value=UDID)
    ctrl._warn_if_input_is_suppressed = AsyncMock()
    ctrl._invalidate_ui_cache = MagicMock()
    return ctrl


class _FailingInput:
    """A backend whose every write raises after it would have landed."""

    TOOL_NAME = "fake"
    press_drag = True
    multitouch = True

    async def swipe(self, *a, **k):
        raise Landed("swipe timed out", tool="fake")

    async def perform_gesture(self, *a, **k):
        raise Landed("gesture timed out", tool="fake")


async def test_a_swipe_that_raised_still_drops_the_cache():
    ctrl = _ctrl()
    ctrl._input_backend = MagicMock(return_value=_FailingInput())
    with pytest.raises(Landed):
        await ctrl.swipe(200, 600, 200, 200, udid=UDID)
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


async def test_a_gesture_that_raised_still_drops_the_cache():
    ctrl = _ctrl()
    ctrl._input_backend = MagicMock(return_value=_FailingInput())
    with pytest.raises(Landed):
        await ctrl.gesture("double_tap", x=200, y=400, udid=UDID)
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


async def test_an_android_scroll_that_raised_still_drops_the_cache():
    ctrl = _ctrl()
    ctrl._device_type_cache[UDID] = DeviceType.ANDROID_DEVICE
    backend = MagicMock()
    backend.scroll_into_view = AsyncMock(side_effect=Landed("scroll failed", tool="fake"))
    ctrl._ui_backend = MagicMock(return_value=backend)
    with pytest.raises(Landed):
        await ctrl.scroll_to_element(identifier="row_40", udid=UDID)
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


async def test_an_ios_sweep_that_raised_still_drops_the_cache():
    ctrl = _ctrl()
    ctrl._ios_scroll_to_element = AsyncMock(side_effect=Landed("sweep failed", tool="fake"))
    ctrl._device_tree_reader = MagicMock(return_value=None)
    with pytest.raises(Landed):
        await ctrl.scroll_to_element(identifier="row_40", udid=UDID)
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


def _row(y: float) -> UIElement:
    return UIElement(type="Button", label="Row", identifier="row_40",
                     frame={"x": 100.0, "y": y, "width": 120.0, "height": 40.0})


async def test_the_sweeps_own_drag_drops_the_cache_when_it_raises():
    # Called directly: through scroll_to_element, the outer finally would
    # drop the cache and hide a drag that did not.
    ctrl = _ctrl()
    backend = MagicMock()
    backend.swipe = AsyncMock(side_effect=Landed("swipe timed out", tool="fake"))
    ctrl._ui_backend = MagicMock(return_value=backend)
    _feed_reads(ctrl, *[([_row(1000)], UDID)] * 4)
    with pytest.raises(Landed):
        await ctrl._ios_scroll_to_element(UDID, label=None, identifier="row_40",
                                          max_swipes=3)
    backend.swipe.assert_awaited()
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


async def test_scrolling_out_from_under_the_home_indicator_drops_the_cache_when_it_raises():
    ctrl = _ctrl()
    backend = MagicMock()
    backend.swipe = AsyncMock(side_effect=Landed("swipe timed out", tool="fake"))
    ctrl._ui_backend = MagicMock(return_value=backend)
    # Below the safe zone, so it swipes.
    ctrl.get_ui_elements = AsyncMock(return_value=([_row(830)], UDID))
    with pytest.raises(Landed):
        await ctrl._scroll_element_into_view(
            UDID, label=None, label_contains=None, label_prefix=None,
            identifier="row_40", element_type=None, screen_height=852)
    backend.swipe.assert_awaited()
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


def _android_ctrl() -> DeviceController:
    ctrl = _ctrl()
    ctrl._device_type_cache[UDID] = DeviceType.ANDROID_EMULATOR
    return ctrl


async def test_tap_elements_android_sweep_drops_the_cache_when_it_raises():
    ctrl = _android_ctrl()
    backend = MagicMock()
    backend.tap_by_selector = AsyncMock(return_value=None)  # off-screen
    backend.scroll_into_view = AsyncMock(side_effect=Landed("scroll failed", tool="fake"))
    ctrl._ui_backend = MagicMock(return_value=backend)
    with pytest.raises(Landed):
        await ctrl.tap_element(identifier="row_40")
    ctrl._invalidate_ui_cache.assert_called_with(UDID)


async def test_tap_elements_android_sweep_that_missed_reads_the_tree_afresh():
    # It swiped and found nothing; the tree read it falls through to must not
    # be the one from before the swipes.
    ctrl = _android_ctrl()
    order: list[str] = []
    ctrl._invalidate_ui_cache = MagicMock(side_effect=lambda u: order.append("invalidate"))
    backend = MagicMock()
    backend.tap_by_selector = AsyncMock(return_value=None)
    backend.scroll_into_view = AsyncMock(return_value=None)
    ctrl._ui_backend = MagicMock(return_value=backend)

    async def read(*_a, **_k):
        order.append("read")
        return ([], UDID)

    ctrl.get_ui_elements = read
    with patch("server.device.ui.lookup._capture_screenshot", AsyncMock(return_value=None)):
        result = await ctrl.tap_element(identifier="row_40")
    assert result["status"] == "not_found"
    assert "read" in order
    assert order.index("invalidate") < order.index("read")
