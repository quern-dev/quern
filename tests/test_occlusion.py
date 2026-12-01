"""`get_ui_tree occlusion=true` marks what a tap could not reach (#816).

Each interactive element's tap point is hit-tested and the answer placed in
the read, by the rule tap_element refuses by. Settings' floating search field
lies inside the StandBy row, so StandBy is occluded by it, while the field
itself and the row below are not. An element the check cannot tell about is
left unmarked and counted -- an absent `occluded` is never a pass.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from server.config import ServerConfig
from server.device.controller import DeviceController
from server.device.ui_text import render_ui_text
from server.main import create_app
from server.models import DeviceType, UIElement
from tests.test_tap_covered_inside import (
    FIELD_HIT,
    NEXT_ROW,
    SEARCH_FIELD,
    SIM,
    STANDBY,
    TREE,
    hit,
)

SIRI_HIT = hit("Siri", 16, 848, 370, 52)


def _controller(points: dict, *, current=TREE, bounds=(0, 0, 402, 874)):
    """`points` maps a tap point to what the hit-test answers there: a dict,
    None, or an exception to raise."""
    ctrl = DeviceController()
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl._screen_bounds[SIM] = bounds

    async def describe_point(udid, x, y):
        answer = points.get((round(x), round(y)))
        if isinstance(answer, Exception):
            raise answer
        return answer

    backend = MagicMock()
    backend.describe_point = AsyncMock(side_effect=describe_point)
    ctrl._ui_backend = MagicMock(return_value=backend)

    async def read(udid=None, use_cache=True, **kwargs):
        if isinstance(current, Exception):
            raise current
        return current, SIM
    ctrl.get_ui_elements = AsyncMock(side_effect=read)
    return ctrl


STANDBY_POINT, SIRI_POINT = (201, 822), (201, 874)


def _copy(tree):
    return [e.model_copy() for e in tree]


def _by_label(tree, label):
    return next(e for e in tree if e.label == label and e.type != "StaticText")


async def test_standby_under_the_search_field_is_occluded_and_the_rest_is_not():
    ctrl = _controller({STANDBY_POINT: FIELD_HIT, SIRI_POINT: SIRI_HIT})
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)

    standby = _by_label(tree, "StandBy")
    assert standby.occluded is True
    assert standby.occluded_by == {"type": "SearchField", "label": "Search", "identifier": None}
    assert _by_label(tree, "Search").occluded is False, "the field is what is on top"
    assert _by_label(tree, "Siri").occluded is False
    assert report == {"checked": 3, "occluded": 1, "could_not_check": 0}
    # Confirmed on a read taken after the hit-tests, once for the batch.
    uncached = [c for c in ctrl.get_ui_elements.await_args_list
                if c.kwargs.get("use_cache") is False]
    assert len(uncached) == 1


async def test_a_confirming_read_that_shows_the_overlay_gone_clears_it():
    """The read predates the hit-tests: the field may have gone since, with a
    part of the row now where it was. The read taken after decides."""
    lookalike = SEARCH_FIELD.model_copy(update={"depth": 3})
    now = [e for e in TREE if e is not SEARCH_FIELD]
    now.insert(now.index(STANDBY) + 1, lookalike)
    ctrl = _controller({STANDBY_POINT: FIELD_HIT, SIRI_POINT: SIRI_HIT}, current=now)
    tree = _copy(TREE)
    await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is False


async def test_what_cannot_be_told_is_left_unmarked_and_counted():
    ctrl = _controller({STANDBY_POINT: RuntimeError("sim-bridge gone"), SIRI_POINT: None})
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)

    assert _by_label(tree, "StandBy").occluded is None
    assert _by_label(tree, "Siri").occluded is None
    assert report["could_not_check"] >= 2
    dumped = _by_label(tree, "StandBy").model_dump()
    assert "occluded" not in dumped and "occluded_by" not in dumped


async def test_a_confirming_read_that_fails_leaves_it_unmarked():
    ctrl = _controller({STANDBY_POINT: FIELD_HIT, SIRI_POINT: SIRI_HIT},
                       current=RuntimeError("read failed"))
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is None
    assert report["could_not_check"] == 1 and report["occluded"] == 0


async def test_a_scoped_read_is_judged_against_the_whole_screen():
    """With children_of the read holds only the subtree, and the field that
    covers StandBy is outside it. Judged by that read, the hit's owner is the
    row itself and StandBy reads clear (CodeRabbit on #834)."""
    from tests.test_tap_covered_inside import STANDBY_ICON, STANDBY_TEXT
    ctrl = _controller({STANDBY_POINT: FIELD_HIT})
    scoped = _copy([STANDBY, STANDBY_TEXT, STANDBY_ICON])
    report = await ctrl.mark_occlusion(SIM, scoped)
    assert scoped[0].occluded is True
    assert scoped[0].occluded_by["type"] == "SearchField"
    assert report["occluded"] == 1


async def test_a_hit_that_encloses_the_element_is_not_called_clear():
    """A container answering at the point proves nothing either way, so the
    element is unknown, not `occluded: false` (CodeRabbit on #834)."""
    table = hit("", 0, 0, 402, 874, "Table")
    ctrl = _controller({STANDBY_POINT: table, SIRI_POINT: SIRI_HIT})
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is None
    # The field's tap point is StandBy's, so the table answers for it too.
    assert _by_label(tree, "Search").occluded is None
    assert _by_label(tree, "Siri").occluded is False
    assert report["could_not_check"] == 2


async def test_an_element_gone_from_the_read_after_is_not_called_clear():
    """The read taken after the hit-tests no longer has StandBy, so it cannot
    say whose the hit inside it is (CodeRabbit on #834)."""
    now = [e for e in TREE if e is not STANDBY]
    ctrl = _controller({STANDBY_POINT: FIELD_HIT, SIRI_POINT: SIRI_HIT}, current=now)
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is None
    assert report["could_not_check"] == 1


async def test_a_part_of_the_element_answering_is_clear():
    """Clear is established, not assumed: the row's own text answering inside
    it is placed in the row's subtree by the read."""
    from tests.test_tap_covered_inside import STANDBY_ICON
    detail = UIElement(type="StaticText", label="Off", depth=3,
                       frame={"x": 180, "y": 810, "width": 100, "height": 22})
    screen = [e for e in TREE if e is not SEARCH_FIELD]
    screen.insert(screen.index(STANDBY_ICON) + 1, detail)
    ctrl = _controller({STANDBY_POINT: hit("Off", 180, 810, 100, 22, "StaticText")},
                       current=screen)
    tree = _copy(screen)
    await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is False


async def test_a_hit_the_read_never_saw_is_not_called_clear():
    """The hit sits inside the row's own text, but nothing in the read is the
    hit, so the tree can only guess by what holds it -- the row's part. That
    lets a tap through; it is not a clear (CodeRabbit on #834)."""
    from tests.test_tap_covered_inside import STANDBY_ICON
    detail = UIElement(type="StaticText", label="Off", depth=3,
                       frame={"x": 180, "y": 810, "width": 100, "height": 22})
    screen = [e for e in TREE if e is not SEARCH_FIELD]
    screen.insert(screen.index(STANDBY_ICON) + 1, detail)
    unseen = hit("Badge", 190, 812, 40, 18, "Image")
    ctrl = _controller({STANDBY_POINT: unseen, SIRI_POINT: SIRI_HIT}, current=screen)
    tree = _copy(screen)
    report = await ctrl.mark_occlusion(SIM, tree)
    assert _by_label(tree, "StandBy").occluded is None
    assert report["could_not_check"] == 1


async def test_a_tap_point_outside_the_app_is_off_screen():
    below = UIElement(type="Button", label="Below", depth=2,
                      frame={"x": 16, "y": 900, "width": 370, "height": 52})
    ctrl = _controller({})
    tree = [*_copy(TREE), below]
    await ctrl.mark_occlusion(SIM, tree)
    assert below.occluded is True and below.occluded_by == "off_screen"


async def test_only_where_tap_element_checks_its_landings():
    ctrl = _controller({STANDBY_POINT: FIELD_HIT})
    ctrl._device_type_cache[SIM] = DeviceType.DEVICE
    tree = _copy(TREE)
    report = await ctrl.mark_occlusion(SIM, tree)
    assert report["checked"] == 0 and "note" in report
    assert all(e.occluded is None for e in tree)


def test_the_text_form_says_what_covers_it():
    standby = STANDBY.model_copy(update={
        "occluded": True,
        "occluded_by": {"type": "SearchField", "label": "Search", "identifier": None}})
    off = NEXT_ROW.model_copy(update={"occluded": True, "occluded_by": "off_screen"})
    clear = NEXT_ROW.model_copy(update={"occluded": False})
    text = render_ui_text([standby, off, clear], udid=SIM, backend="sim-bridge",
                          orientation="portrait", orientation_note=None)
    lines = text.splitlines()
    assert any(line.rstrip().endswith('occluded_by=SearchField "Search"') for line in lines)
    assert any(line.rstrip().endswith("occluded_by=off_screen") for line in lines)
    assert sum("occluded_by" in line for line in lines) == 2


def test_an_unchecked_element_serialises_as_before():
    """No new keys on any answer that did not ask, in either dump."""
    for dumped in (STANDBY.model_dump(), json.loads(STANDBY.model_dump_json())):
        assert "occluded" not in dumped and "occluded_by" not in dumped
    clear = json.loads(STANDBY.model_copy(update={"occluded": False}).model_dump_json())
    assert clear["occluded"] is False and "occluded_by" not in clear


# -- the route ---------------------------------------------------------------------


@pytest.fixture
def served():
    app = create_app(config=ServerConfig(api_key="test-key-12345"),
                     enable_oslog=False, enable_crash=False, enable_proxy=False)
    ctrl = _controller({STANDBY_POINT: FIELD_HIT, SIRI_POINT: SIRI_HIT})
    ctrl._active_udid = SIM
    ctrl.interface_orientation = AsyncMock(return_value=("portrait", None))
    app.state.device_controller = ctrl
    return app


async def _get(app, query):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/api/v1/device/ui?udid={SIM}{query}",
                                headers={"Authorization": "Bearer test-key-12345"})


async def test_the_tree_carries_occlusion_when_asked_and_the_read_is_not_marked(served):
    resp = await _get(served, "&occlusion=true")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["occlusion"] == {"checked": 3, "occluded": 1, "could_not_check": 0}
    standby = next(e for e in body["elements"] if e["label"] == "StandBy" and e["type"] == "Button")
    assert standby["occluded"] is True and standby["occluded_by"]["type"] == "SearchField"
    # The read handed to the route -- the cached list, in production -- is unmarked.
    assert all(e.occluded is None for e in TREE)

    plain = await _get(served, "")
    assert "occlusion" not in plain.json()
    assert all("occluded" not in e for e in plain.json()["elements"])


async def test_the_text_header_counts_what_was_checked(served):
    resp = await _get(served, "&occlusion=true&format=text")
    assert resp.status_code == 200, resp.text
    header = resp.text.split("---")[0]
    assert "3 checked, 1 occluded, 0 could not be checked" in header
    assert 'occluded_by=SearchField "Search"' in resp.text

