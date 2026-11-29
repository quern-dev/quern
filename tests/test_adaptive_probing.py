"""Adaptive container probing (#196): fewer hit-tests, never fewer elements.

Every case runs the fixed 20-point sweep and the adaptive one over the same
fake bar and requires the same elements, so a geometry the skip would get
wrong fails here as a missing element rather than as a slower probe.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from server.device import probing
from server.device.probing import probe_container

BAR = {"x": 0.0, "y": 795.0, "width": 402.0, "height": 54.0}


def _item(x: float, width: float, ident: str) -> dict:
    return {"type": "Button", "AXUniqueId": ident,
            "frame": {"x": x, "y": 795.0, "width": width, "height": 54.0}}


def _bar(items: list[dict], background: dict | None = None):
    """A describe_point answering by geometry: the item under x, else the
    background (if any), else None. Counts its calls."""
    calls: list[float] = []

    async def describe_point(udid: str, x: float, y: float) -> dict | None:
        calls.append(x)
        for item in items:
            f = item["frame"]
            if f["x"] <= x < f["x"] + f["width"]:
                return item
        return background

    return describe_point, calls


async def _both(items: list[dict], background: dict | None = None, bar: dict = BAR):
    container = {"frame": bar}
    fixed_dp, fixed_calls = _bar(items, background)
    adaptive_dp, adaptive_calls = _bar(items, background)
    fixed = await probe_container("U", container, fixed_dp)
    adaptive = await probe_container("U", container, adaptive_dp, adaptive=True)
    key = lambda els: {probing.frame_key(e["frame"]) for e in els}  # noqa: E731
    return key(fixed), key(adaptive), fixed_calls, adaptive_calls


class TestSameElementsFewerHits:
    async def test_the_measured_five_tab_bar(self):
        # #196: tab items 77 pt wide across a 402 pt bar.
        items = [_item(x, 77, f"tab_{i}") for i, x in enumerate((25, 94, 162, 231, 300))]
        fixed, adaptive, fc, ac = await _both(items)
        assert adaptive == fixed and len(adaptive) == 5
        assert len(fc) == 20 and len(ac) < 10

    async def test_a_dense_toolbar_with_22pt_gaps_is_not_skipped_across(self):
        # #196's measured UIToolbar: 38 pt icon buttons on a 60 pt pitch.
        # A gap must be crossed in PROBE_STEP strides, never jumped.
        items = [_item(x, 38, f"tool_{i}") for i, x in enumerate(range(12, 402, 60))]
        fixed, adaptive, _, _ = await _both(items)
        assert adaptive == fixed and len(adaptive) == len(items)

    @pytest.mark.parametrize("items", [
        [_item(x, 77, f"tab_{i}") for i, x in enumerate((25, 94, 162, 231, 300))],
        [_item(x, 38, f"tool_{i}") for i, x in enumerate(range(12, 402, 60))],
    ], ids=["tabs", "toolbar"])
    async def test_every_step_is_the_rule_and_no_further(self, items):
        # The rule itself, step by step: after a hit, the first point of the
        # fixed grid at or past the hit's right edge; after a miss, one
        # PROBE_STEP. Landing further on can step over an item in a layout the
        # fixtures above happen not to have (#196's "never across a gap").
        import math

        dp, calls = _bar(items)
        await probe_container("U", {"frame": BAR}, dp, adaptive=True)
        first = BAR["x"] + probing.PROBE_STEP / 2
        for here, there in zip(calls, calls[1:]):
            under = next((i["frame"] for i in items
                          if i["frame"]["x"] <= here < i["frame"]["x"] + i["frame"]["width"]), None)
            expected = here + probing.PROBE_STEP
            if under is not None:
                right = under["x"] + under["width"]
                grid = first + math.ceil((right - first) / probing.PROBE_STEP) * probing.PROBE_STEP
                expected = max(expected, grid)
            assert there == pytest.approx(expected), (here, there, under)

    @pytest.mark.parametrize("items", [
        [_item(x, 77, f"tab_{i}") for i, x in enumerate((25, 94, 162, 231, 300))],
        [_item(x, 38, f"tool_{i}") for i, x in enumerate(range(12, 402, 60))],
        [_item(x, 50, f"seg_{i}") for i, x in enumerate(range(1, 352, 50))],
    ], ids=["tabs", "toolbar", "touching"])
    async def test_it_probes_only_fixed_points_and_every_one_outside_a_hit(self, items):
        # The guarantee the grid gives (CodeRabbit on #801): a subset of the
        # fixed sweep's points, missing only those inside an element already
        # hit -- so it finds whatever the fixed sweep finds in any gap.
        fixed_dp, fixed_calls = _bar(items)
        await probe_container("U", {"frame": BAR}, fixed_dp)
        adaptive_dp, adaptive_calls = _bar(items)
        await probe_container("U", {"frame": BAR}, adaptive_dp, adaptive=True)
        fixed_points = {round(x, 6) for x in fixed_calls}
        assert {round(x, 6) for x in adaptive_calls} <= fixed_points
        for x in fixed_points - {round(x, 6) for x in adaptive_calls}:
            inside = (i["frame"]["x"] <= x < i["frame"]["x"] + i["frame"]["width"] for i in items)
            assert any(inside), x

    async def test_items_that_touch_are_each_hit(self):
        items = [_item(x, 50, f"seg_{i}") for i, x in enumerate(range(1, 400, 50)) if x + 50 <= 402]
        fixed, adaptive, _, _ = await _both(items)
        assert adaptive == fixed and len(adaptive) == len(items)

    async def test_a_background_spanning_the_bar_is_not_skipped_across(self):
        # The bar's content view answers in every gap. Its right edge is the
        # bar's: skipping to it would step over every item after the first.
        background = _item(0, 400, "bar_content")
        items = [_item(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220, 320))]
        fixed, adaptive, _, _ = await _both(items, background=background)
        assert adaptive == fixed
        assert len(adaptive) == 5                 # four tabs and the background

    async def test_a_hit_reported_away_from_the_probe_point_skips_nothing(self):
        # An element whose frame does not contain the point it answered for
        # says nothing about what is under the next one.
        elsewhere = _item(350, 40, "elsewhere")
        items = [_item(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220))]
        calls: list[float] = []

        async def describe_point(udid, x, y):
            calls.append(x)
            if x < 15:
                return elsewhere
            for item in items:
                f = item["frame"]
                if f["x"] <= x < f["x"] + f["width"]:
                    return item
            return None

        found = await probe_container("U", {"frame": BAR}, describe_point, adaptive=True)
        assert {e["AXUniqueId"] for e in found} >= {"tab_0", "tab_1", "tab_2"}
        assert calls[1] == pytest.approx(calls[0] + probing.PROBE_STEP)

    async def test_a_hit_on_another_row_skips_nothing(self):
        # CodeRabbit on #801: at (10, 822) a frame at y=0..20 covers the x but
        # not the row being probed. Skipping to its right edge would miss a
        # button on the probe row at x=40..80 that the fixed sweep finds.
        off_row = {"type": "Other", "frame": {"x": 0.0, "y": 0.0, "width": 100.0, "height": 20.0}}
        button = _item(40, 40, "on_row")

        async def describe_point(udid, x, y):
            if 40 <= x < 80:
                return button
            return off_row if x < 15 else None

        found = await probe_container("U", {"frame": BAR}, describe_point, adaptive=True)
        assert "on_row" in {e.get("AXUniqueId") for e in found}

    async def test_the_container_answering_for_itself_is_neither_found_nor_skipped(self):
        container_hit = {"type": "TabBar", "frame": dict(BAR)}
        items = [_item(200, 60, "tab_mid")]
        fixed, adaptive, _, _ = await _both(items, background=container_hit)
        assert adaptive == fixed == {probing.frame_key(items[0]["frame"])}

    async def test_a_container_with_no_frame_probes_nothing(self):
        dp, calls = _bar([])
        assert await probe_container("U", {}, dp, adaptive=True) == []
        assert calls == []


class TestWhichBackendSweepsHow:
    async def test_sim_bridge_probes_adaptively(self):
        from server.device.ios.sim_bridge import SimBridgeBackend

        backend = SimBridgeBackend.__new__(SimBridgeBackend)
        backend._mgr = AsyncMock()

        class _Admit:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        backend._mgr.admit = lambda: _Admit()
        tab_bar = {"type": "Group", "role_description": "Tab bar", "frame": BAR, "children": []}
        seen: list[dict] = []

        async def fake_probe(udid, container, describe_point, **kwargs):
            seen.append(kwargs)
            return []

        with patch.object(SimBridgeBackend, "_fetch_nested", AsyncMock(return_value=[tab_bar])), \
                patch("server.device.probing.probe_container", fake_probe):
            await backend.describe_all("U")
        assert seen == [{"adaptive": True}]

    async def test_idb_keeps_the_fixed_fan_out(self):
        # idb's describe_point is a subprocess each, and they overlap: a
        # sequential sweep would cost it time rather than save it.
        import inspect

        from server.device.ios import idb

        source = inspect.getsource(idb)
        assert "probe_container(udid, c, self.describe_point)" in source
        assert "adaptive=True" not in source
