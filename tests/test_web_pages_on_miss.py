"""A lookup that misses on a simulator looks in the web pages on screen (#817).

The tree walk never reaches a web view's page, and nothing in the tree says a
screen has one -- a WKWebView is missing from it, identifier and all. So
sim-bridge adds pages on its own only in Safari and in an app where it last
found one, and a lookup that missed reads once more with the pass forced.

What goes wrong here is a lookup answered without that look -- a page element
reported absent, a `not_exists` wait passing while the element is on screen --
or a second read that could add nothing: a backend that is not sim-bridge, or
a read whose pass already ran.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.device import probing
from server.device.controller import DeviceController
from server.device.controller_ui import _web_content_hint
from server.device.ios.sim_bridge import SimBridgeBackend, SimBridgeManager
from server.device.ui_elements import parse_elements
from server.models import DeviceError, DeviceType, UIElement, WaitCondition

SIM = "SIM-0817"


def _node(kind: str, label: str, y: float, **extra) -> dict:
    return {"type": kind, "AXLabel": label, "AXUniqueId": None, "role": f"AX{kind}",
            "role_description": "",
            "frame": {"x": 20.0, "y": y, "width": 120.0, "height": 40.0},
            "enabled": True, **extra}


APP = {**_node("Application", "Probe", 0), "frame": {"x": 0, "y": 0, "width": 400, "height": 800}}
NATIVE = [APP, _node("Button", "Back", 60)]
#: Found only by the web pass.
PAGE = [_node("Group", "", 100, web_page=True),
        _node("Button", "Web Button", 236, web_page=True),
        _node("TextField", "Search", 300, web_page=True)]


class _Bridge:
    """sim-bridge on a screen with a page it adds only when asked: an app
    that is not Safari, with no page remembered. Records each read's
    (probe, web_pages)."""

    def __init__(self, page: list[dict] | None = None, auto_ran: bool = False,
                 auto_timed_out: bool = False, cut_short: int = 0):
        self.page = PAGE if page is None else page
        self.auto_ran = auto_ran
        #: The read's own pass ran out of time before reaching the page.
        self.auto_timed_out = auto_timed_out
        #: How many forced reads run out of time before reaching the page.
        self.cut_short = cut_short
        self.calls: list[tuple[bool, bool]] = []

    async def describe_all(self, udid, *, snapshot_depth=None, source_timeout=None,
                           probe=True, web_pages=False):
        self.calls.append((probe, web_pages))
        probing.SKIPPED_CONTAINERS.set(0)
        probing.FILL_REPORT.set({"candidates": 0} if probe else None)
        if web_pages and self.cut_short > 0:
            self.cut_short -= 1
            probing.WEB_REPORT.set({"ran": True, "reason": "asked", "pages": 0,
                                    "added": 0, "probes": 3, "timed_out": True,
                                    "ms": 2000})
            return [dict(e) for e in NATIVE]
        if web_pages:
            probing.WEB_REPORT.set({"ran": True, "reason": "asked", "pages": 1,
                                    "added": len(self.page), "probes": 5,
                                    "timed_out": False, "ms": 30})
            return [dict(e) for e in NATIVE + self.page]
        if not probe:
            probing.WEB_REPORT.set(None)
        elif self.auto_ran:
            probing.WEB_REPORT.set({"ran": True, "reason": "safari", "pages": 0,
                                    "added": 0, "probes": 21,
                                    "timed_out": self.auto_timed_out, "ms": 80})
        else:
            probing.WEB_REPORT.set({"ran": False})
        return [dict(e) for e in NATIVE]

    def forced(self) -> int:
        return sum(1 for _, web in self.calls if web)


def _controller(bridge: _Bridge, *, via_bridge: bool = True) -> DeviceController:
    ctrl = DeviceController()
    ctrl._active_udid = SIM
    ctrl._device_type_cache[SIM] = DeviceType.SIMULATOR
    ctrl._cache_ttl = 0
    ctrl._identify_for_miss = AsyncMock(return_value={})
    ctrl.web_page_urls = AsyncMock(return_value=None)
    ctrl._warn_if_input_is_suppressed = AsyncMock()
    ctrl.wait_for_settle = AsyncMock(return_value={"settled": True})
    if via_bridge:
        ctrl._sim_bridge_ok = True
        ctrl.sim_bridge.describe_all = bridge.describe_all  # type: ignore[method-assign]
    else:
        ctrl._sim_bridge_ok = False
        ctrl.idb.describe_all = bridge.describe_all  # type: ignore[method-assign]
    return ctrl


@pytest.fixture(autouse=True)
def _no_screenshot():
    with patch("server.device.controller_ui._capture_screenshot",
               AsyncMock(return_value=None)):
        yield


class TestTapElement:
    async def test_a_page_element_is_found_and_tapped_on_the_first_call(self):
        bridge = _Bridge()
        ctrl = _controller(bridge)
        input_backend = MagicMock()
        input_backend.tap = AsyncMock()
        # Where the tap is checked, the button is there.
        input_backend.describe_point = AsyncMock(return_value={
            "type": "Button", "AXLabel": "Web Button",
            "frame": {"x": 20.0, "y": 236.0, "width": 120.0, "height": 40.0}})
        ctrl._input_backend = MagicMock(return_value=input_backend)
        ctrl.sim_bridge.describe_point = input_backend.describe_point  # type: ignore[method-assign]
        result = await ctrl.tap_element(label="Web Button", udid=SIM,
                                        skip_stability_check=True)
        assert result["status"] == "ok", result
        input_backend.tap.assert_awaited_once()
        assert input_backend.tap.await_args.args[1:3] == (80.0, 256.0)
        assert bridge.calls[:2] == [(True, False), (True, True)]

    async def test_a_native_match_reads_once(self):
        bridge = _Bridge()
        ctrl = _controller(bridge)
        elements, _ = await ctrl.get_ui_elements(SIM, filter_label="Back", lookup=True)
        assert [e.label for e in elements] == ["Back"]
        assert bridge.forced() == 0


class TestGetElementState:
    async def test_a_page_element_is_found(self):
        bridge = _Bridge()
        element, _ = await _controller(bridge).get_element(label="Search", udid=SIM)
        assert element["label"] == "Search"
        assert element["web_page"] is True
        assert bridge.forced() == 1

    async def test_a_miss_where_the_pass_already_ran_is_final(self):
        """Safari: the read's own pass looked, and found no page."""
        bridge = _Bridge(auto_ran=True)
        with pytest.raises(DeviceError):
            await _controller(bridge).get_element(label="Nowhere", udid=SIM)
        assert bridge.forced() == 0

    async def test_a_miss_where_the_pass_ran_out_of_time_looks_again(self):
        """A pass cut short did not read every page it covers: its miss is
        no answer (CodeRabbit on #854)."""
        bridge = _Bridge(auto_ran=True, auto_timed_out=True)
        element, _ = await _controller(bridge).get_element(label="Search", udid=SIM)
        assert element["label"] == "Search"
        assert bridge.forced() == 1

    async def test_a_cut_short_look_stays_cut_short_when_the_backend_changes(self):
        """sim-bridge drops out between the read and its retry: idb has no
        page search and sets no report, and the retry must not erase that
        the first look was cut short."""
        bridge = _Bridge(auto_ran=True, auto_timed_out=True)
        ctrl = _controller(bridge)
        original = bridge.describe_all

        async def then_gone(*args, **kw):
            out = await original(*args, **kw)
            ctrl._sim_bridge_ok = False
            return out
        ctrl.sim_bridge.describe_all = then_gone  # type: ignore[method-assign]
        ctrl.idb.describe_all = AsyncMock(return_value=[dict(e) for e in NATIVE])
        await ctrl.get_ui_elements(SIM, filter_label="Web Button", lookup=True)
        await ctrl._web_pages_on_miss(SIM, filter_label="Web Button")
        ctrl.idb.describe_all.assert_awaited()
        assert ctrl._web_search_incomplete() is True

    async def test_a_backend_that_is_not_sim_bridge_is_not_asked(self):
        """idb has no web pass, and sets no report: a second read would be
        the same read."""
        reads: list[dict] = []

        async def idb(udid, **kw):
            reads.append(kw)
            return [dict(e) for e in NATIVE]
        ctrl = _controller(_Bridge(), via_bridge=False)
        ctrl.idb.describe_all = idb  # type: ignore[method-assign]
        with pytest.raises(DeviceError):
            await ctrl.get_element(label="Search", udid=SIM)
        assert len(reads) == 1, f"read {len(reads)} times"


class TestWaitForElement:
    async def _wait(self, ctrl, condition=WaitCondition.EXISTS, timeout=0.3, **kw):
        result, _ = await ctrl.wait_for_element(
            condition=condition, timeout=timeout, interval=0.05, udid=SIM, **kw)
        return result

    async def test_a_page_element_is_found(self):
        bridge = _Bridge()
        result = await self._wait(_controller(bridge), label="Web Button")
        assert result["matched"] is True
        assert result["element"]["label"] == "Web Button"

    async def test_not_exists_does_not_pass_while_it_is_on_the_page(self):
        """The dangerous direction: the read without the pass misses the
        button, and a not_exists wait answered from it reports it gone."""
        bridge = _Bridge()
        result = await self._wait(_controller(bridge), condition=WaitCondition.NOT_EXISTS,
                                  label="Web Button")
        assert result["matched"] is False
        assert bridge.forced() >= 1

    async def test_not_exists_does_not_pass_on_a_search_cut_short(self):
        """Every look runs out of time, retry included, on a screen with no
        such element: the wait times out and says why, rather than passing
        on a page it never finished reading (CodeRabbit on #854)."""
        bridge = _Bridge(page=[], cut_short=1000)
        result = await self._wait(_controller(bridge), condition=WaitCondition.NOT_EXISTS,
                                  label="Web Button")
        assert result["matched"] is False
        assert "ran out of time" in result["web_pages_note"]
        assert bridge.forced() >= 2

    async def test_not_exists_passes_once_a_search_finishes(self):
        bridge = _Bridge(page=[], cut_short=1)
        result = await self._wait(_controller(bridge), condition=WaitCondition.NOT_EXISTS,
                                  label="Web Button", timeout=2.0)
        assert result["matched"] is True
        assert result["polls"] == 2
        assert "web_pages_note" not in result

    async def test_a_slow_look_does_not_buy_a_poll_past_the_timeout(self):
        """The page search can take its full 2 s: a wait whose timeout ran
        out during it answers then, not after another poll."""
        bridge = _Bridge(page=[], cut_short=1000)
        ctrl = _controller(bridge)
        original = bridge.describe_all

        async def slow(*args, **kw):
            if kw.get("web_pages"):
                await asyncio.sleep(0.3)
            return await original(*args, **kw)
        ctrl.sim_bridge.describe_all = slow  # type: ignore[method-assign]
        result = await self._wait(ctrl, condition=WaitCondition.NOT_EXISTS,
                                  label="Web Button", timeout=0.1)
        assert result["matched"] is False
        assert result["polls"] == 1, result["polls"]

    async def test_a_flat_wait_still_looks_in_the_page(self):
        """sim-bridge's flat read is its nested one, without the forced look:
        a forced look must not go through it."""
        bridge = _Bridge()
        ctrl = _controller(bridge)

        async def flat(udid, *, snapshot_depth=None, source_timeout=None):
            return await bridge.describe_all(udid, snapshot_depth=snapshot_depth,
                                             source_timeout=source_timeout)
        ctrl.sim_bridge.describe_all_flat = flat  # type: ignore[method-assign]
        result = await self._wait(ctrl, condition=WaitCondition.NOT_EXISTS,
                                  label="Web Button", mode="flat")
        assert result["matched"] is False
        assert bridge.forced() >= 1

    async def test_a_retry_that_finishes_finds_the_element(self):
        """The auto pass ran out of time; the retry reads the page."""
        bridge = _Bridge(auto_ran=True, auto_timed_out=True)
        result = await self._wait(_controller(bridge), label="Web Button")
        assert result["matched"] is True
        assert bridge.forced() == 1

    async def test_a_page_that_appears_later_is_still_looked_in(self):
        """Every poll that misses looks, not only the first: a page loading
        when the wait began has nothing to find on the first poll."""
        bridge = _Bridge(page=[])
        ctrl = _controller(bridge)
        original = bridge.describe_all

        async def loads(*args, **kw):
            if bridge.forced() >= 2:
                bridge.page = PAGE
            return await original(*args, **kw)
        ctrl.sim_bridge.describe_all = loads  # type: ignore[method-assign]
        result = await self._wait(ctrl, label="Web Button", timeout=2.0)
        assert result["matched"] is True


class TestTypingIntoAPageField:
    async def test_the_field_is_found(self):
        bridge = _Bridge()
        field = await _controller(bridge)._find_text_field(SIM, label="Search",
                                                           identifier=None)
        assert field.label == "Search" and field.web_page is True
        assert bridge.forced() == 1


class TestAMissAfterACutShortSearch:
    """A lookup whose page search ran out of time, retry included, did not
    find the element -- which is not finding it absent. tap_element,
    get_element_state and typing say so, as wait_for_element's timeout does;
    a search that finished says nothing."""

    async def test_tap_element_says_so(self):
        bridge = _Bridge(page=[], cut_short=1)
        result = await _controller(bridge).tap_element(
            label="Web Button", udid=SIM, skip_stability_check=True)
        assert result["status"] == "not_found", result
        assert "ran out of time" in result["web_pages_note"]
        assert "ran out of time" in result["detail"]
        assert bridge.forced() == 1

    async def test_tap_element_still_says_so_after_a_sweep(self):
        """scroll_to_find sweeps and reads again, without the page search,
        which clears the report: the note is about the search the lookup
        made, and must outlive the sweep."""
        bridge = _Bridge(page=[], cut_short=1)
        ctrl = _controller(bridge)
        ctrl.sim_bridge.swipe = AsyncMock()  # type: ignore[method-assign]
        result = await ctrl.tap_element(
            label="Web Button", udid=SIM, skip_stability_check=True,
            scroll_to_find=True)
        assert result["status"] == "not_found", result
        assert result["scroll"]["swipes"] > 0, result["scroll"]
        assert bridge.calls[-1] == (True, False), "the sweep read again last"
        assert "ran out of time" in result["web_pages_note"]

    async def test_tap_element_says_so_when_the_sweep_finds_it_unreachable(self):
        """A sweep match WDA calls unreachable replaces the detail with why;
        the cut-short sentence must survive that, not only web_pages_note."""
        bridge = _Bridge(page=[], cut_short=1)
        ctrl = _controller(bridge)
        found = UIElement(**parse_elements([_node("Button", "Web Button", 236)])[0].model_dump())
        sweep = AsyncMock(return_value=found)
        ctrl._ios_scroll_to_element = sweep  # type: ignore[method-assign]
        # WDA registered while the sweep ran (start_driver): only the check
        # after the sweep sees it, so every read before it is sim-bridge's.
        ctrl._served_by_wda = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda *_a, **_k: sweep.await_count > 0)
        ctrl._wda_reachable_only = AsyncMock(  # type: ignore[method-assign]
            return_value=([], [{"why": "under the keyboard"}]))
        result = await ctrl.tap_element(
            label="Web Button", udid=SIM, skip_stability_check=True,
            scroll_to_find=True)
        assert result["status"] == "not_found", result
        assert result["detail"].startswith("Found "), result["detail"]
        assert "under the keyboard" in result["detail"]
        assert "ran out of time" in result["detail"]
        assert "ran out of time" in result["web_pages_note"]

    async def test_tap_element_after_a_finished_search_does_not(self):
        bridge = _Bridge(page=[])
        result = await _controller(bridge).tap_element(
            label="Web Button", udid=SIM, skip_stability_check=True)
        assert result["status"] == "not_found", result
        assert "web_pages_note" not in result
        assert "ran out of time" not in result["detail"]

    async def test_get_element_state_says_so(self):
        bridge = _Bridge(page=[], cut_short=1)
        with pytest.raises(DeviceError, match="No element found.*ran out of time"):
            await _controller(bridge).get_element(label="Web Button", udid=SIM)

    async def test_get_element_state_after_a_finished_search_does_not(self):
        bridge = _Bridge(page=[])
        with pytest.raises(DeviceError) as err:
            await _controller(bridge).get_element(label="Web Button", udid=SIM)
        assert "ran out of time" not in str(err.value)

    async def test_typing_says_so(self):
        bridge = _Bridge(page=[], cut_short=1)
        with pytest.raises(DeviceError, match="No element found.*ran out of time"):
            await _controller(bridge)._find_text_field(SIM, label="Search",
                                                       identifier=None)

    async def test_typing_after_a_finished_search_does_not(self):
        bridge = _Bridge(page=[])
        with pytest.raises(DeviceError) as err:
            await _controller(bridge)._find_text_field(SIM, label="Search",
                                                       identifier=None)
        assert "ran out of time" not in str(err.value)


class TestTheReport:
    async def test_a_cache_hit_restores_the_reads_report(self):
        bridge = _Bridge(auto_ran=True)
        ctrl = _controller(bridge)
        ctrl._cache_ttl = 3600
        await ctrl.get_ui_elements(SIM, whole_screen=True)
        probing.WEB_REPORT.set({"ran": False})
        await ctrl.get_ui_elements(SIM, whole_screen=True)
        assert len(bridge.calls) == 1, "the second read was the cache's"
        assert ctrl.web_report()["reason"] == "safari"

    async def test_a_forced_read_does_not_use_the_cache(self):
        bridge = _Bridge()
        ctrl = _controller(bridge)
        ctrl._cache_ttl = 3600
        await ctrl.get_ui_elements(SIM, whole_screen=True)
        elements, _ = await ctrl.get_ui_elements(SIM, lookup=True, web_pages=True)
        assert "Web Button" in [e.label for e in elements]

    async def test_the_bridge_is_asked_for_the_mode_the_read_wants(self):
        backend = SimBridgeBackend(SimBridgeManager())
        sent: list[str] = []

        async def fetch(_udid, *, fill=False, web="off"):
            sent.append(web)
            return [dict(APP)], {"candidates": 0}, {"ran": web != "off"}
        backend._fetch_nested = fetch  # type: ignore[method-assign]
        await backend.describe_all(SIM)
        await backend.describe_all(SIM, probe=False)
        await backend.describe_all(SIM, web_pages=True)
        assert sent == ["auto", "off", "force"]
        assert probing.WEB_REPORT.get() == {"ran": True}


class TestTheElement:
    def test_web_page_is_carried_and_omitted_when_unset(self):
        parsed = parse_elements([dict(NATIVE[1]), dict(PAGE[1])])
        assert parsed[0].web_page is None and parsed[1].web_page is True
        assert "web_page" not in parsed[0].model_dump()
        assert parsed[1].model_dump()["web_page"] is True

    def test_no_get_web_content_hint_once_the_page_is_in_the_tree(self):
        safari = UIElement(type="Application", label="Safari",
                           frame={"x": 0, "y": 0, "width": 400, "height": 800})
        page = UIElement(type="Button", label="Go", web_page=True)
        assert _web_content_hint([safari]) is not None
        ctrl = _controller(_Bridge())
        ctrl._sim_bridge_ok = True
        assert ctrl._web_hint_for(SIM, [safari, page]) is None
        assert ctrl._web_hint_for(SIM, [safari]) is not None


class TestGetUiTree:
    """The route says whether the read looked for pages and what it found."""

    @staticmethod
    def _app(bridge: _Bridge):
        from server.config import ServerConfig
        from server.main import create_app

        app = create_app(config=ServerConfig(api_key="test-key-12345"),
                         enable_oslog=False, enable_crash=False, enable_proxy=False)
        ctrl = _controller(bridge)
        ctrl.interface_orientation = AsyncMock(return_value=("portrait", None))
        app.state.device_controller = ctrl
        return app

    @staticmethod
    async def _get(app) -> dict:
        from httpx import ASGITransport, AsyncClient

        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://test") as client:
            resp = await client.get(f"/api/v1/device/ui?udid={SIM}",
                                    headers={"Authorization": "Bearer test-key-12345"})
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def test_a_read_that_looked_reports_it(self):
        body = await self._get(self._app(_Bridge(auto_ran=True)))
        assert body["web_pages"]["ran"] is True
        assert body["web_pages"]["reason"] == "safari"

    async def test_the_text_answer_carries_the_report(self):
        from httpx import ASGITransport, AsyncClient

        async with AsyncClient(transport=ASGITransport(app=self._app(_Bridge(auto_ran=True))),
                               base_url="http://test") as client:
            resp = await client.get(f"/api/v1/device/ui?udid={SIM}&format=text",
                                    headers={"Authorization": "Bearer test-key-12345"})
        assert resp.status_code == 200, resp.text
        line = next(ln for ln in resp.text.splitlines() if "web_pages" in ln)
        assert "ran true, reason safari" in line
        assert "timed_out false" in line

    async def test_a_read_that_did_not_look_says_so(self):
        body = await self._get(self._app(_Bridge()))
        assert body["web_pages"] == {"ran": False}

    async def test_a_backend_with_no_pass_has_no_key(self):
        bridge = _Bridge()
        app = self._app(bridge)
        app.state.device_controller._sim_bridge_ok = False
        app.state.device_controller.idb.describe_all = AsyncMock(
            return_value=[dict(e) for e in NATIVE])
        body = await self._get(app)
        assert "web_pages" not in body
