"""What filling childless containers did reaches the answer (#817).

sim-bridge fills them inside the read and reports the pass; the report must
reach `get_ui_tree` as `probing`, ride with a cached tree to the hit that
serves it, and turn into a warning when the pass stopped early -- a container
it never reached was not found empty, and a lookup's miss there is no answer.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from server.config import ServerConfig
from server.device import probing
from server.device.controller import DeviceController
from server.device.ui_elements import parse_elements
from server.main import create_app
from server.models import DeviceType, UIElement

SIM = "SIM-0817"

TREE = [
    {"type": "Application", "AXLabel": "Safari", "depth": 0,
     "frame": {"x": 0, "y": 0, "width": 402, "height": 874}},
    {"type": "TabGroup", "AXLabel": "", "depth": 1,
     "frame": {"x": 16, "y": 62, "width": 370, "height": 44}},
    {"type": "RadioButton", "AXLabel": "Bookmarks", "AXUniqueId": "bookmarks", "depth": 2,
     "probed": True, "frame": {"x": 108.5, "y": 62, "width": 92.5, "height": 44}},
]
DONE = {"candidates": 1, "swept": 1, "probes": 4, "added": 1,
        "capped": False, "timed_out": False, "ms": 12}
CAPPED = dict(DONE, swept=3, candidates=5, probes=96, capped=True)
#: A backend that never fills, and so never sets the report: idb, WDA.
UNTOUCHED = "untouched"


class _Sim:
    """A simulator backend that reports its fill as sim-bridge does."""

    def __init__(self, reports):
        self.reports = list(reports)

    async def describe_all(self, udid, *, snapshot_depth=None, source_timeout=None,
                           probe=True):
        report = self.reports.pop(0)
        probing.SKIPPED_CONTAINERS.set(0 if probe else 1)
        if report != UNTOUCHED:
            probing.FILL_REPORT.set(report if probe else None)
        return [dict(e) for e in TREE]


def _controller(*reports, ttl: float = 0) -> DeviceController:
    ctrl = DeviceController()
    ctrl._active_udid = SIM
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl.idb.describe_all = _Sim(reports).describe_all  # type: ignore[method-assign]
    ctrl._cache_ttl = ttl
    return ctrl


class TestTheNote:
    def test_a_finished_pass_says_nothing(self):
        assert probing.fill_incomplete_note(DONE) is None
        assert probing.fill_incomplete_note(None) is None

    def test_a_capped_pass_says_what_it_left(self):
        note = probing.fill_incomplete_note(CAPPED)
        assert "cap on hit tests" in note and "96 hit tests" in note
        assert "3 of 5" in note

    def test_a_timed_out_pass_says_so(self):
        note = probing.fill_incomplete_note(dict(DONE, timed_out=True))
        assert "time limit" in note


class TestTheRead:
    async def test_a_read_leaves_its_report(self):
        ctrl = _controller(DONE)
        await ctrl.get_ui_elements(SIM)
        assert ctrl.fill_report() == DONE
        assert ctrl.read_note() is None

    async def test_a_read_that_filled_nothing_carries_no_earlier_report(self):
        ctrl = _controller(UNTOUCHED)
        probing.FILL_REPORT.set(DONE)
        await ctrl.get_ui_elements(SIM)
        assert ctrl.fill_report() is None

    async def test_a_capped_read_warns(self):
        ctrl = _controller(CAPPED)
        await ctrl.get_ui_elements(SIM)
        assert "cap on hit tests" in ctrl.read_note()

    async def test_a_cache_hit_carries_the_report_of_the_read_that_made_it(self):
        ctrl = _controller(CAPPED, ttl=3600)
        await ctrl.get_ui_elements(SIM)
        probing.FILL_REPORT.set(None)
        await ctrl.get_ui_elements(SIM)
        assert ctrl.fill_report() == CAPPED

    async def test_a_cache_hit_warns_too(self):
        # In a context of its own, as a second request has: the first read's
        # warning is not left lying in it.
        ctrl = _controller(CAPPED, ttl=3600)
        await ctrl.get_ui_elements(SIM)

        async def second_request():
            await ctrl.get_ui_elements(SIM)
            return ctrl.read_note()

        note = await asyncio.create_task(second_request(), context=contextvars.Context())
        assert "cap on hit tests" in (note or "")

    async def test_a_tree_cached_without_a_report_forgets_the_earlier_one(self):
        ctrl = _controller(DONE, None, ttl=3600)
        await ctrl.get_ui_elements(SIM)
        await ctrl.get_ui_elements(SIM, use_cache=False)  # read and cached, no report
        probing.FILL_REPORT.set(DONE)
        await ctrl.get_ui_elements(SIM)                   # the hit
        assert ctrl.fill_report() is None


class TestTheElements:
    def test_a_probed_element_says_so(self):
        found = parse_elements([dict(TREE[2])])[0]
        assert found.probed is True
        assert json.loads(found.model_dump_json())["probed"] is True

    def test_any_other_serialises_as_before(self):
        listed = parse_elements([dict(TREE[1])])[0]
        assert listed.probed is None
        for dumped in (listed.model_dump(), json.loads(listed.model_dump_json())):
            assert "probed" not in dumped

    def test_only_a_literal_true_marks_it(self):
        assert parse_elements([dict(TREE[1], probed="yes")])[0].probed is None

    def test_the_model_field_is_optional(self):
        assert UIElement(type="Button").probed is None


# -- the route ---------------------------------------------------------------------


@pytest.fixture
def served():
    def make(*reports):
        app = create_app(config=ServerConfig(api_key="test-key-12345"),
                         enable_oslog=False, enable_crash=False, enable_proxy=False)
        ctrl = _controller(*reports)
        ctrl.interface_orientation = AsyncMock(return_value=("portrait", None))
        app.state.device_controller = ctrl
        return app
    return make


async def _get(app, query=""):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/api/v1/device/ui?udid={SIM}{query}",
                                headers={"Authorization": "Bearer test-key-12345"})


async def test_the_tree_carries_the_report_and_marks_what_it_found(served):
    resp = await _get(served(DONE))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["probing"] == DONE
    assert "warning" not in body
    bookmarks = next(e for e in body["elements"] if e["label"] == "Bookmarks")
    assert bookmarks["probed"] is True
    assert all("probed" not in e for e in body["elements"] if e["label"] != "Bookmarks")


async def test_no_report_no_key(served):
    body = (await _get(served(None))).json()
    assert "probing" not in body


async def test_a_capped_fill_is_a_warning_in_both_forms(served):
    body = (await _get(served(CAPPED))).json()
    assert body["probing"]["capped"] is True
    assert "cap on hit tests" in body["warning"]
    text = (await _get(served(CAPPED), "&format=text")).text
    assert "cap on hit tests" in text.split("---")[0]


async def test_the_occlusion_check_does_not_replace_the_reads_report(served):
    # occlusion=true re-reads the screen to hit-test against; that read's
    # report and note are not the returned tree's.
    from server.device.ui import lookup as ui_lookup

    app = served(CAPPED)
    ctrl = app.state.device_controller

    async def mark_occlusion(udid, elements, **_):
        probing.FILL_REPORT.set(DONE)
        ui_lookup._READ_NOTE.set(None)
        return {"checked": 0, "occluded": 0, "could_not_check": 0}

    ctrl.mark_occlusion = mark_occlusion  # type: ignore[method-assign]
    body = (await _get(app, "&occlusion=true")).json()
    assert body["probing"] == CAPPED
    assert "cap on hit tests" in body["warning"]
