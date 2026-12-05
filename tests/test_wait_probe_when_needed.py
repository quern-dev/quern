"""`wait_for_element` probes containers only when a miss needs it (#196).

On a simulator the container probe -- hit-tests across childless tab bars,
nav bars and toolbars -- was most of every poll. A match in the static tree is
the first match of the probed tree too, since probed elements are appended
after the static ones, so a poll reads the static tree first and reads again
with probing only when it missed *and* the read left containers unprobed.

The ways this goes wrong are a miss answered from half a tree -- a tab only
probing finds reported absent, or a `not_exists` wait passing while the tab is
on screen -- and a shallow tree cached as if it were whole. Each is pinned
below, as are the backends' reports of what they skipped.
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from server.device import probing
from server.device.controller import DeviceController
from server.device.ios.idb import IdbBackend
from server.device.ios.sim_bridge import SimBridgeBackend, SimBridgeManager
from server.models import DeviceType, UIElement, WaitCondition

SIM = "SIM-0196"


def _row(label: str, y: float, ident: str | None = None) -> dict:
    return {
        "type": "Button", "AXLabel": label, "AXUniqueId": ident or label,
        "frame": {"x": 20.0, "y": y, "width": 80.0, "height": 40.0},
        "enabled": True, "role": "AXButton", "role_description": "button",
    }


STATIC = [_row("Refresh", 100)]
#: Found only by probing the tab bar.
PROBED = [_row("Search", 800, "tab_search")]


class _Sim:
    """A simulator backend: the static tree unprobed, plus the tab bar's items
    when probed, reporting what it skipped as the real backends do."""

    def __init__(self, static=STATIC, probed=PROBED, containers=1):
        self.static, self.probed, self.containers = static, probed, containers
        self.calls: list[bool] = []

    async def describe_all(self, udid, *, snapshot_depth=None, source_timeout=None,
                           probe=True):
        self.calls.append(probe)
        probing.SKIPPED_CONTAINERS.set(0 if probe else self.containers)
        return [dict(e) for e in self.static + (self.probed if probe else [])]


def _controller(backend: _Sim, ttl: float = 0) -> DeviceController:
    """`ttl` 0 by default, so every read is a read: a wait test counts them."""
    ctrl = DeviceController()
    ctrl._active_udid = SIM
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl.idb.describe_all = backend.describe_all  # type: ignore[method-assign]
    ctrl._identify_for_miss = AsyncMock(return_value={})
    ctrl.web_page_urls = AsyncMock(return_value=None)
    ctrl._cache_ttl = ttl
    return ctrl


@pytest.fixture(autouse=True)
def _no_screenshot():
    """A timed-out wait attaches a screenshot; not this suite's concern."""
    with patch("server.device.controller_ui._capture_screenshot",
               AsyncMock(return_value=None)):
        yield


def _polls(sim: _Sim) -> list[bool]:
    """The polls' reads: a timed-out wait ends with one probed read of its
    own, for the screen context the miss reports, which is not a poll."""
    assert sim.calls[-1] is True, "the timed-out answer's context read is probed"
    return sim.calls[:-1]


async def _wait(ctrl, condition=WaitCondition.EXISTS, timeout=0.3, **kw):
    result, _ = await ctrl.wait_for_element(
        condition=condition, timeout=timeout, interval=0.05, udid=SIM, **kw)
    return result


class TestAStaticMatch:
    async def test_is_found_without_probing(self):
        sim = _Sim()
        result = await _wait(_controller(sim), label="Refresh")
        assert result["matched"] is True
        assert sim.calls == [False], (
            f"reads were {sim.calls}; a match in the static tree needs no probe")


class TestAProbeOnlyElement:
    async def test_is_found_by_reading_again_with_probing(self):
        sim = _Sim()
        result = await _wait(_controller(sim), identifier="tab_search")
        assert result["matched"] is True
        assert result["element"]["identifier"] == "tab_search"
        assert sim.calls == [False, True]

    async def test_not_exists_does_not_pass_while_it_is_on_screen(self):
        """The dangerous direction: the shallow read misses the tab, and a
        not_exists wait answered from it would report the tab gone."""
        sim = _Sim()
        result = await _wait(_controller(sim), condition=WaitCondition.NOT_EXISTS,
                             identifier="tab_search")
        assert result["matched"] is False
        assert True in _polls(sim), "no poll read the tab bar"


class TestAWebOverlayMatch:
    async def test_is_not_final_while_containers_were_skipped(self):
        """Overlay rows come after native ones, so a shallow read whose only
        match is the overlay's can name a different element than the probed
        read, where the native tab comes first (CodeRabbit on #802)."""
        sim = _Sim()
        ctrl = _controller(sim)
        web = UIElement(type="Link", label="Search", identifier="web_search",
                        frame={"x": 20, "y": 300, "width": 80, "height": 40})
        ctrl._web_overlay[SIM] = ([web], time.time())
        result = await _wait(ctrl, label="Search")
        assert result["matched"] is True
        assert result["element"]["identifier"] == "tab_search"
        assert sim.calls == [False, True]


class TestAnEquivalentTypeMatch:
    async def test_is_not_final_while_containers_were_skipped(self):
        """`find_by_type` prefers an exact type wherever it sits, so a static
        Button standing in for a RadioButton loses to a probe-only RadioButton
        (CodeRabbit on #802)."""
        radio = dict(_row("Search", 800, "tab_search"), type="RadioButton")
        sim = _Sim(static=[_row("Search", 100, "static_search")], probed=[radio])
        result = await _wait(_controller(sim), label="Search",
                             element_type="RadioButton")
        assert result["matched"] is True
        assert result["element"]["identifier"] == "tab_search"
        assert sim.calls == [False, True]

    async def test_an_exact_type_match_is_final(self):
        sim = _Sim()
        result = await _wait(_controller(sim), label="Refresh", element_type="Button")
        assert result["matched"] is True
        assert sim.calls == [False]


class TestAMissOnAWholeTree:
    async def test_is_not_read_twice(self):
        """Nothing was skipped, so the shallow tree is the probed one."""
        sim = _Sim(containers=0)
        result = await _wait(_controller(sim), label="Nowhere", timeout=0.15)
        assert result["matched"] is False
        assert True not in _polls(sim), f"reads were {sim.calls}"

    async def test_not_exists_passes_at_once(self):
        sim = _Sim(containers=0)
        result = await _wait(_controller(sim), condition=WaitCondition.NOT_EXISTS,
                             label="Nowhere")
        assert result["matched"] is True
        assert sim.calls == [False]


class TestABackendThatCannotSay:
    async def test_is_not_read_again(self):
        """WDA, the tree push: they ignore the probe flag, so a second read
        would be the same read. None means nothing to add."""
        sim = _Sim()

        async def silent(udid, **kw):
            sim.calls.append(kw.get("probe", True))
            return [dict(e) for e in STATIC]
        ctrl = _controller(sim)
        ctrl.idb.describe_all = silent  # type: ignore[method-assign]
        result = await _wait(ctrl, label="Nowhere", timeout=0.15)
        assert result["matched"] is False
        assert True not in _polls(sim)


class TestTheCache:
    async def test_a_shallow_read_that_skipped_nothing_is_cached(self):
        ctrl = _controller(_Sim(containers=0), ttl=3600)
        await ctrl.get_ui_elements(SIM, probe_containers=False)
        assert SIM in ctrl._ui_cache

    async def test_a_shallow_read_that_skipped_containers_is_not(self):
        ctrl = _controller(_Sim(containers=2), ttl=3600)
        await ctrl.get_ui_elements(SIM, probe_containers=False)
        assert SIM not in ctrl._ui_cache, (
            "a tree missing its tab bar's items was cached for probed readers")

    async def test_a_cache_hit_does_not_report_an_earlier_reads_skip(self):
        """A hit made no read, so it must not carry the count of the read
        before it -- that would send a wait to read again for nothing, or,
        worse, a stale 0 would stop one that should."""
        ctrl = _controller(_Sim(), ttl=3600)
        await ctrl.get_ui_elements(SIM)                       # probed, cached
        probing.SKIPPED_CONTAINERS.set(5)
        await ctrl.get_ui_elements(SIM, probe_containers=False)
        assert probing.SKIPPED_CONTAINERS.get() is None


TAB_BAR = {
    "type": "Group", "AXLabel": "Tab Bar", "children": [],
    "frame": {"x": 0, "y": 800, "width": 400, "height": 80},
}


class TestSimBridgeReportsWhatItSkipped:
    def _backend(self):
        backend = SimBridgeBackend(SimBridgeManager())
        # As the bridge reports (#817): its candidates always, and having
        # filled them when asked to.
        async def fetch(_udid, *, fill=False, web="off"):
            report = {"candidates": 1}
            if fill:
                report.update(swept=1, probes=4, added=0, capped=False, timed_out=False)
            return [dict(TAB_BAR)], report, None

        backend._fetch_nested = fetch  # type: ignore[method-assign]
        return backend

    @pytest.mark.parametrize("probe,expected", [(False, 1), (True, 0)])
    async def test_the_count(self, probe, expected):
        probing.SKIPPED_CONTAINERS.set(None)
        await self._backend().describe_all("udid", probe=probe)
        assert probing.SKIPPED_CONTAINERS.get() == expected


class TestIdbReportsWhatItSkipped:
    @pytest.mark.parametrize("probe,expected", [(False, 1), (True, 0)])
    async def test_the_count(self, probe, expected):
        backend = IdbBackend()
        backend._binary = "/usr/local/bin/idb"
        backend._run = AsyncMock(  # type: ignore[method-assign]
            return_value=(json.dumps([dict(TAB_BAR)]).encode(), b""))
        probing.SKIPPED_CONTAINERS.set(None)
        with patch.object(backend, "describe_point", AsyncMock(return_value=None)):
            await backend.describe_all("udid", probe=probe)
        assert probing.SKIPPED_CONTAINERS.get() == expected

