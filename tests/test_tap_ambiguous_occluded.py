"""A tap that matches several drops the ones it could not reach (#816).

With Settings' search open the root's "Accessibility" row stays in the tree
behind the suggestion of the same name, so `tap_element Accessibility` was
refused as ambiguous although only one copy can be tapped. On a simulator the
matches are hit-tested first: when exactly one is not shown to be covered or
off screen it is tapped, and the answer lists the others as
`excluded_occluded`. Otherwise the tap stays ambiguous, each candidate saying
whether a tap would reach it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from server.device.controller import DeviceController
from server.models import DeviceType, UIElement

SIM = "AAAA-1111"


def row(y, identifier, label="Accessibility"):
    return UIElement(type="Button", label=label, identifier=identifier,
                     frame={"x": 16, "y": y, "width": 370, "height": 52})


def itself(el):
    return {"type": el.type, "AXLabel": el.label, "AXUniqueId": el.identifier,
            "frame": dict(el.frame)}


#: The root's row, under the suggestion over it, and the suggestion.
ROOT = row(400, "com.apple.settings.accessibility")
SUGGESTION = row(200, None)
#: What answers at the root row's centre (201, 426): the overlay, which
#: overlaps it without either holding the other.
OVERLAY = {"type": "Button", "AXLabel": "Developer",
           "frame": {"x": 0.0, "y": 410.0, "width": 402.0, "height": 40.0}}
ROOT_POINT, SUGGESTION_POINT = (201, 426), (201, 226)


def _controller(points, *, screen=(ROOT, SUGGESTION), kind=DeviceType.SIMULATOR):
    ctrl = DeviceController()
    ctrl._device_type_cache[SIM] = kind
    ctrl.resolve_udid = AsyncMock(return_value=SIM)
    ctrl.get_ui_elements = AsyncMock(side_effect=lambda *a, **k: (list(screen), SIM))
    ctrl._warn_if_input_is_suppressed = AsyncMock()
    ctrl._settle_if_just_changed = AsyncMock(return_value=None)

    async def describe_point(udid, x, y):
        answer = points.get((round(x), round(y)))
        if isinstance(answer, Exception):
            raise answer
        return answer
    backend = MagicMock()
    backend.tap = AsyncMock()
    backend.describe_point = AsyncMock(side_effect=describe_point)
    ctrl._ui_backend = MagicMock(return_value=backend)
    ctrl.wait_for_settle = AsyncMock(return_value={"settled": True})
    return ctrl, backend


async def _tap(ctrl, skip=True, **kwargs):
    with patch("server.device.controller_ui._capture_screenshot", AsyncMock(return_value=None)):
        return await ctrl.tap_element(skip_stability_check=skip, **kwargs)


def _tapped_y(backend):
    return backend.tap.await_args.args[2]


async def test_the_one_a_tap_would_reach_is_tapped_and_the_other_reported():
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION)})
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 226
    assert result["excluded_occluded"] == [{
        "type": "Button", "label": "Accessibility",
        "identifier": "com.apple.settings.accessibility",
        "occluded_by": {"type": "Button", "label": "Developer", "identifier": None},
    }]


async def test_the_settle_recheck_does_not_bring_the_covered_copy_back():
    """The re-read before the tap finds both again; its first match is the
    root's row, which would be taken for the target moving and tapped."""
    screen = (ROOT, SUGGESTION)  # the root's row first, as in the tree
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION)},
                                screen=screen)
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 226
    ctrl.wait_for_settle.assert_not_awaited()


async def test_two_a_tap_would_reach_stay_ambiguous_and_say_so():
    ctrl, backend = _controller({ROOT_POINT: itself(ROOT), SUGGESTION_POINT: itself(SUGGESTION)})
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ambiguous"
    assert [m["occluded"] for m in result["matches"]] == [False, False]
    backend.tap.assert_not_called()


async def test_none_a_tap_would_reach_stay_ambiguous_with_what_covers_each():
    over_suggestion = dict(OVERLAY, frame={"x": 0.0, "y": 210.0, "width": 402.0, "height": 40.0})
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: over_suggestion})
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ambiguous"
    assert [m["occluded"] for m in result["matches"]] == [True, True]
    assert all(m["occluded_by"]["label"] == "Developer" for m in result["matches"])
    backend.tap.assert_not_called()


async def test_a_check_that_cannot_run_leaves_it_ambiguous_as_before():
    gone = RuntimeError("sim-bridge gone")
    ctrl, backend = _controller({ROOT_POINT: gone, SUGGESTION_POINT: gone})
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ambiguous"
    assert all("occluded" not in m for m in result["matches"])
    assert "excluded_occluded" not in result
    backend.tap.assert_not_called()


async def test_only_one_shown_covered_drops_only_that_one():
    """Unknown is not unreachable: with one copy covered and the other not
    told about, the other is the one left, as a tap there is let through."""
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: None})
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 226
    assert len(result["excluded_occluded"]) == 1


async def test_off_a_simulator_nothing_is_hit_tested():
    ctrl, backend = _controller({ROOT_POINT: OVERLAY}, kind=DeviceType.DEVICE)
    ctrl._served_by_wda = MagicMock(return_value=False)
    ctrl._device_tree_reader = MagicMock(return_value=None)
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ambiguous"
    assert backend.describe_point.await_count == 0


async def test_a_label_many_rows_share_is_not_checked():
    rows = tuple(row(60 * i, f"r{i}", "Detail") for i in range(1, 9))
    ctrl, backend = _controller({}, screen=rows)
    result = await _tap(ctrl, label="Detail")
    assert result["status"] == "ambiguous"
    assert backend.describe_point.await_count == 0


async def test_a_match_with_no_frame_is_never_the_one_left():
    """Covered row, plus a frameless copy: the frameless one has no point to
    tap, so nothing is left and the tap stays ambiguous."""
    frameless = ROOT.model_copy(update={"frame": None, "identifier": "frameless"})
    ctrl, backend = _controller({ROOT_POINT: OVERLAY}, screen=(ROOT, frameless))
    result = await _tap(ctrl, label="Accessibility")
    assert result["status"] == "ambiguous"
    backend.tap.assert_not_called()


# The rechecks before the tap follow the one chosen by what it is, not by where
# it comes in a fresh read (CodeRabbit on #838).

def _moving(ctrl, moved):
    """From the first recheck on, every read is `moved`."""
    first = ctrl.get_ui_elements.side_effect
    state = {"moved": False}

    def read(*a, **k):
        if k.get("use_cache") is False and "filter_label" in k:
            state["moved"] = True
        return (list(moved), SIM) if state["moved"] else first(*a, **k)
    ctrl.get_ui_elements = AsyncMock(side_effect=read)


async def test_a_frameless_copy_first_is_not_taken_on_the_recheck():
    """It is never covered, so it is not among those dropped; first in the
    re-read, it was taken for the target moving, and had no point to tap."""
    frameless = ROOT.model_copy(update={"frame": None, "identifier": "frameless"})
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION)},
                                screen=(frameless, ROOT, SUGGESTION))
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 226
    ctrl.wait_for_settle.assert_not_awaited()


async def test_a_covered_copy_that_moved_is_not_taken_for_the_target():
    """The root's row moves out from under the overlay; it no longer looks
    like the one dropped, and first in the re-read it would be tapped."""
    moved_root = row(450, "com.apple.settings.accessibility")
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION),
                                 (201, 476): itself(moved_root)})
    _moving(ctrl, (moved_root, SUGGESTION))
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 226


async def test_when_everything_moved_the_one_a_tap_would_reach_is_found_again():
    moved_root, moved_suggestion = row(450, "com.apple.settings.accessibility"), row(250, None)
    overlay_moved = dict(OVERLAY, frame={"x": 0.0, "y": 460.0, "width": 402.0, "height": 40.0})
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION),
                                 (201, 476): overlay_moved,
                                 (201, 276): itself(moved_suggestion)})
    _moving(ctrl, (moved_root, moved_suggestion))
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "ok"
    assert _tapped_y(backend) == 276


async def test_when_a_fresh_read_cannot_tell_them_apart_nothing_is_tapped():
    moved_root, moved_suggestion = row(450, "com.apple.settings.accessibility"), row(250, None)
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION),
                                 (201, 476): itself(moved_root),
                                 (201, 276): itself(moved_suggestion)})
    _moving(ctrl, (moved_root, moved_suggestion))
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "ambiguous"
    assert len(result["excluded_occluded"]) == 1
    backend.tap.assert_not_called()


async def test_when_none_is_left_a_tap_would_reach_nothing_is_tapped():
    moved_suggestion = row(250, None)
    overlay_moved = dict(OVERLAY, frame={"x": 0.0, "y": 260.0, "width": 402.0, "height": 40.0})
    ctrl, backend = _controller({ROOT_POINT: OVERLAY, SUGGESTION_POINT: itself(SUGGESTION),
                                 (201, 276): overlay_moved})
    _moving(ctrl, (ROOT, moved_suggestion))
    result = await _tap(ctrl, skip=False, label="Accessibility")
    assert result["status"] == "not_found"
    backend.tap.assert_not_called()
