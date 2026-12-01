"""`wait_for_element visible` is not satisfied by a covered element (#816).

With Settings' search open, the root's rows stay in the tree behind the
suggestions, so "General" is found, has a frame, and was called visible while
a tap on it would reach the "Developer" suggestion. On a simulator, where
`tap_element` checks its landings, a visible wait now hit-tests its matches
and takes the first a tap would reach. A check that cannot tell leaves the
match visible, as before; elsewhere nothing is hit-tested.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from server.models import DeviceType, WaitCondition
from tests.test_wait_probe_when_needed import SIM, _controller, _row, _Sim

#: The root's row, covered by the suggestion over it, and the suggestion of
#: the same name further down, which nothing covers.
COVERED = _row("General", 100, "root-general")
OPEN = _row("General", 400, "suggestion-general")
#: What answers at the covered row's centre (60, 120): the overlay, which
#: overlaps the row without either holding the other.
OVERLAY_HIT = {"type": "Button", "AXLabel": "Developer",
               "frame": {"x": 0.0, "y": 110.0, "width": 400.0, "height": 40.0}}


def _hit_as_itself(row):
    return {"type": row["type"], "AXLabel": row["AXLabel"], "AXUniqueId": row["AXUniqueId"],
            "frame": dict(row["frame"])}


@pytest.fixture(autouse=True)
def _no_screenshot():
    with patch("server.device.controller_ui._capture_screenshot",
               AsyncMock(return_value=None)):
        yield


def _with_hits(ctrl, points):
    """`points` maps a tap point to its hit-test answer, or an exception."""
    async def describe_point(udid, x, y):
        answer = points.get((round(x), round(y)))
        if isinstance(answer, Exception):
            raise answer
        return answer
    backend = ctrl._ui_backend(SIM)
    backend.describe_point = AsyncMock(side_effect=describe_point)
    return backend.describe_point


async def _wait(ctrl, condition=WaitCondition.VISIBLE, timeout=0.3, **kw):
    result, _ = await ctrl.wait_for_element(
        condition=condition, timeout=timeout, interval=0.05, udid=SIM, **kw)
    return result


COVERED_POINT, OPEN_POINT = (60, 120), (60, 420)


async def test_a_covered_element_is_not_visible():
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))
    _with_hits(ctrl, {COVERED_POINT: OVERLAY_HIT})
    result = await _wait(ctrl, label="General")
    assert result["matched"] is False
    state = result["last_state"]
    assert state["occluded"] is True
    assert state["occluded_by"] == {"type": "Button", "label": "Developer", "identifier": None}


async def test_the_copy_a_tap_would_reach_is_the_one_matched():
    ctrl = _controller(_Sim(static=[COVERED, OPEN], probed=[]))
    _with_hits(ctrl, {COVERED_POINT: OVERLAY_HIT, OPEN_POINT: _hit_as_itself(OPEN)})
    result = await _wait(ctrl, label="General")
    assert result["matched"] is True
    assert result["element"]["identifier"] == "suggestion-general"
    assert result["element"]["occluded"] is False
    assert result["match_count"] == 2


async def test_an_element_off_screen_is_not_visible():
    below = _row("General", 900, "below")
    ctrl = _controller(_Sim(static=[below], probed=[]))
    ctrl._screen_bounds[SIM] = (0, 0, 402, 874)
    _with_hits(ctrl, {})
    result = await _wait(ctrl, label="General")
    assert result["matched"] is False
    assert result["last_state"]["occluded_by"] == "off_screen"


async def test_a_hit_test_that_fails_leaves_it_visible_as_before():
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))
    _with_hits(ctrl, {COVERED_POINT: RuntimeError("sim-bridge gone")})
    result = await _wait(ctrl, label="General")
    assert result["matched"] is True
    assert "occluded" not in result["element"]


async def test_other_conditions_hit_test_nothing():
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))
    calls = _with_hits(ctrl, {COVERED_POINT: OVERLAY_HIT})
    result = await _wait(ctrl, condition=WaitCondition.EXISTS, label="General")
    assert result["matched"] is True
    assert calls.await_count == 0


async def test_off_a_simulator_nothing_is_hit_tested():
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))
    calls = _with_hits(ctrl, {COVERED_POINT: OVERLAY_HIT})
    ctrl._checks_landing = lambda udid: False
    result = await _wait(ctrl, label="General")
    assert result["matched"] is True
    assert calls.await_count == 0


async def test_a_wait_that_sees_the_cover_go_matches():
    """The overlay is dismissed between polls: the next poll's hit-test finds
    the row itself, and the wait matches it."""
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))
    answers = iter([OVERLAY_HIT])

    async def describe_point(udid, x, y):
        return next(answers, _hit_as_itself(COVERED))
    ctrl._ui_backend(SIM).describe_point = AsyncMock(side_effect=describe_point)
    result = await _wait(ctrl, label="General", timeout=1)
    assert result["matched"] is True
    assert result["polls"] >= 2
    assert result["element"]["occluded"] is False


async def test_a_label_every_row_shares_hit_tests_a_bounded_number():
    rows = [_row("Detail", 50 * i, f"d{i}") for i in range(1, 11)]
    ctrl = _controller(_Sim(static=rows, probed=[]))
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR

    async def covered(udid, x, y):
        return {"type": "Button", "AXLabel": "Sheet",
                "frame": {"x": 0.0, "y": y - 30, "width": 400.0, "height": 40.0}}
    point = ctrl._ui_backend(SIM).describe_point = AsyncMock(side_effect=covered)
    result = await _wait(ctrl, label="Detail", timeout=0)
    assert result["matched"] is False
    assert point.await_count == 4


async def test_a_match_with_no_frame_is_not_taken_over_one_that_is_visible():
    frameless = dict(COVERED, frame=None)
    ctrl = _controller(_Sim(static=[frameless, OPEN], probed=[]))
    _with_hits(ctrl, {OPEN_POINT: _hit_as_itself(OPEN)})
    result = await _wait(ctrl, label="General")
    assert result["matched"] is True
    assert result["element"]["identifier"] == "suggestion-general"


async def test_hit_tests_that_use_up_the_timeout_end_the_wait():
    """The time the checks take counts: a poll whose hit-tests outlast the
    timeout is the last, and the answer's elapsed time includes them."""
    ctrl = _controller(_Sim(static=[COVERED], probed=[]))

    async def slow(udid, x, y):
        await asyncio.sleep(0.4)
        return OVERLAY_HIT
    ctrl._ui_backend(SIM).describe_point = AsyncMock(side_effect=slow)
    result = await _wait(ctrl, label="General", timeout=0.2)
    assert result["matched"] is False
    assert result["polls"] == 1
    assert result["elapsed_seconds"] >= 0.4
