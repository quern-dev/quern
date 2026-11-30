"""The compact text form of the UI tree (#636)."""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from server.config import ServerConfig
from server.device.android.u2_client import _flatten_tree
from server.device.controller import DeviceController
from server.device.ios.wda_client import flatten_wda_tree
from server.device.probing import flatten_nested
from server.device.ui_elements import find_children_of, generate_screen_summary, parse_elements
from server.device.ui_text import UNPLACED_HEADING, is_structural, render_ui_text
from server.main import create_app
from server.models import DeviceError, DeviceType, UIElement

UDID = "AAAA-1111"


def _el(type_: str, depth: int | None, *, x=0, y=0, w=100, h=40, **kw) -> UIElement:
    return UIElement(type=type_, depth=depth,
                     frame={"x": x, "y": y, "width": w, "height": h}, **kw)


def _lines(text: str) -> list[str]:
    """The element lines, after the header."""
    return text.split("---\n", 1)[1].splitlines()


def _render(elements, **kw) -> str:
    kw.setdefault("udid", UDID)
    kw.setdefault("backend", "sim-bridge")
    kw.setdefault("orientation", "portrait")
    return render_ui_text(elements, **kw)


NESTED = [{
    "type": "Application", "AXLabel": "Settings",
    "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
    "children": [{
        "type": "Other", "AXLabel": "",
        "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
        "children": [
            {"type": "Button", "AXLabel": "Wi-Fi", "AXUniqueId": "wifi",
             "AXValue": "Home", "frame": {"x": 16, "y": 104, "width": 370, "height": 44}},
            {"type": "Other", "AXLabel": "",
             "frame": {"x": 0, "y": 200, "width": 402, "height": 100},
             "children": [
                 {"type": "StaticText", "AXLabel": "Footer",
                  "frame": {"x": 16, "y": 210, "width": 200, "height": 20.25}},
             ]},
        ],
    }],
}]


class TestFlattenersStampDepth:
    """The depth is the only nesting a flat list keeps; every flattener the
    tree reads go through must stamp it, or text is indented wrongly."""

    def test_flatten_nested(self):
        flat = flatten_nested(copy.deepcopy(NESTED))
        assert [(i["type"], i["depth"]) for i in flat] == [
            ("Application", 0), ("Other", 1), ("Button", 2), ("Other", 2), ("StaticText", 3)]

    def test_parse_elements_carries_depth(self):
        elements = parse_elements(flatten_nested(copy.deepcopy(NESTED)))
        assert [e.depth for e in elements] == [0, 1, 2, 2, 3]

    def test_parse_elements_ignores_a_depth_that_is_not_one(self):
        raw = [{"type": "Button", "depth": True}, {"type": "Button", "depth": -1},
               {"type": "Button", "depth": "2"}, {"type": "Button"}]
        assert [e.depth for e in parse_elements(raw)] == [None, None, None, None]

    def test_wda(self):
        tree = {"type": "XCUIElementTypeApplication", "label": "App",
                "children": [{"type": "XCUIElementTypeOther",
                              "children": [{"type": "XCUIElementTypeButton", "label": "Go"}]}]}
        assert [i["depth"] for i in flatten_wda_tree(tree)] == [0, 1, 2]

    def test_android_counts_only_kept_ancestors(self):
        # The zero-size node is dropped; its child sits under the kept root.
        xml = ("<node class='android.widget.FrameLayout' bounds='[0,0][100,100]'>"
               "<node class='android.view.View' bounds='[0,0][0,0]'>"
               "<node class='android.widget.Button' text='Go' bounds='[0,0][50,50]'/>"
               "</node></node>")
        flat = _flatten_tree(ET.fromstring(xml))
        assert [i["depth"] for i in flat] == [0, 1]

    def test_children_of_is_relative_to_the_parent(self):
        children = find_children_of(NESTED, parent_label="Settings")
        assert [c["depth"] for c in children] == [0, 1, 1, 2]
        assert "depth" not in NESTED[0]  # the input is not touched

    def test_depth_is_never_serialised(self):
        el = _el("Button", 3, label="Go")
        assert "depth" not in el.model_dump()
        assert "depth" not in el.model_dump_json()


class TestLines:
    def test_only_the_fields_present(self):
        assert _lines(_render([_el("Other", 0)])) == ["Other [0,0 100x40] tap=50,20"]

    def test_all_fields_and_markers(self):
        el = _el("Button", 0, x=16, y=104.25, w=370, h=44, identifier="wifi",
                 label="Wi-Fi", value="On", enabled=False, on_screen=False)
        assert _lines(_render([el])) == [
            'Button [16,104.2 370x44] id="wifi" label="Wi-Fi" value="On" '
            "tap=201,126.2 disabled offscreen"]

    def test_tap_is_the_point_tap_element_taps(self):
        # A switch is tapped at 85% of its width, where the knob is -- not
        # the frame centre, which is what a "hit point" would suggest.
        el = _el("Switch", 0, x=0, y=0, w=400, h=40, label="Airplane")
        assert "tap=340,20" in _lines(_render([el]))[0]

    def test_no_frame_no_tap(self):
        el = UIElement(type="Button", label="Ghost", depth=0)
        assert _lines(_render([el])) == ['Button [no frame] label="Ghost"']

    def test_a_label_stays_on_its_line(self):
        el = _el("StaticText", 0, label='two\nlines "quoted"')
        lines = _lines(_render([el]))
        assert lines == ['StaticText [0,0 100x40] label="two\\nlines \\"quoted\\"" tap=50,20']

    def test_indentation_is_nesting(self):
        elements = parse_elements(flatten_nested(copy.deepcopy(NESTED)))
        lines = _lines(_render(elements))
        assert [len(line) - len(line.lstrip(" ")) for line in lines] == [0, 1, 2, 2, 3]


class TestHeader:
    def test_header_fields(self):
        text = _render([_el("Application", 0, label="App")], backend="idb")
        header = text.split("---\n", 1)[0].splitlines()
        assert header == [f"udid: {UDID}", "backend: idb",
                          "interface orientation: portrait", "elements: 1"]

    def test_unknown_orientation_says_so_and_why(self):
        text = _render([], orientation=None, orientation_note="read only on an iOS simulator")
        assert "interface orientation: unknown (read only on an iOS simulator)\n" in text
        assert "portrait" not in text

    def test_notes_are_delivered_on_one_line_each(self):
        text = _render([], notes=[("warning", "two\nlines"), ("degraded", "partial")])
        assert "warning: two lines\n" in text
        assert "degraded: partial\n" in text

    def test_a_flat_read_says_it_has_no_nesting(self):
        elements = [_el("Button", None, label="A"), _el("Button", None, label="B")]
        text = _render(elements, backend="coredevice")
        assert "nesting: not reported by this read (coredevice)" in text
        assert _lines(text) == ['Button [0,0 100x40] label="A" tap=50,20',
                                'Button [0,0 100x40] label="B" tap=50,20']

    def test_a_tree_read_does_not_claim_to_be_flat(self):
        assert "nesting" not in _render([_el("Application", 0)])


class TestUnplaced:
    def test_probed_elements_are_listed_after_the_tree_not_nested_in_it(self):
        elements = [_el("Application", 0, label="App"), _el("TabBar", 1),
                    _el("Button", None, label="Probed")]
        lines = _lines(_render(elements))
        assert lines[-2] == UNPLACED_HEADING
        assert lines[-1] == 'Button [0,0 100x40] label="Probed" tap=50,20'

    def test_no_heading_when_everything_is_placed(self):
        assert UNPLACED_HEADING not in _render([_el("Application", 0)])


class TestDropStructural:
    def test_rule(self):
        assert is_structural(_el("Other", 1))
        assert is_structural(_el("Group", 1, label="  "))
        assert not is_structural(_el("Application", 0))
        assert not is_structural(_el("Other", 1, label="Card"))
        assert not is_structural(_el("Other", 1, identifier="card"))
        assert not is_structural(_el("Other", 1, value="3"))
        assert not is_structural(_el("Button", 1))      # interactive, unlabelled
        assert not is_structural(_el("TabBar", 1))      # navigation chrome

    def test_agrees_with_the_summary_about_what_matters(self):
        # Everything the summary lists as interactive is kept.
        elements = [_el("Button", 1), _el("Switch", 1), _el("TabBar", 1),
                    _el("TextField", 1), _el("Other", 1)]
        summary = generate_screen_summary(elements, max_elements=0)
        kept = [e for e in elements if not is_structural(e)]
        assert len(kept) == len(summary["interactive_elements"])

    def test_children_move_up_and_counts_are_reported(self):
        elements = parse_elements(flatten_nested(copy.deepcopy(NESTED)))
        text = _render(elements, drop_structural=True)
        assert _lines(text) == [
            'Application [0,0 402x874] label="Settings" tap=201,437',
            ' Button [16,104 370x44] id="wifi" label="Wi-Fi" value="Home" tap=201,126',
            ' StaticText [16,210 200x20.2] label="Footer" tap=116,220.1',
        ]
        assert "elements: 5, 3 shown, 2 structural dropped\n" in text

    def test_off_by_default(self):
        elements = parse_elements(flatten_nested(copy.deepcopy(NESTED)))
        assert len(_lines(_render(elements))) == 5


# ---------------------------------------------------------------------------
# The orientation the header reports
# ---------------------------------------------------------------------------


def _sim_controller(*, kind=DeviceType.SIMULATOR, bridge_ok=True) -> DeviceController:
    ctrl = DeviceController()
    ctrl._device_type_cache[UDID] = kind
    ctrl._sim_bridge_ok = bridge_ok
    ctrl.sim_bridge.orientation = AsyncMock(return_value=(1, 1))
    ctrl.sim_bridge.panels = AsyncMock(return_value=(None, 1))
    return ctrl


class TestInterfaceOrientation:
    async def test_simulator_reads_sim_bridge(self):
        ctrl = _sim_controller()
        ctrl.sim_bridge.orientation = AsyncMock(return_value=(4, 1))
        assert await ctrl.interface_orientation(UDID) == ("landscape-left", None)

    async def test_foldable_reads_the_lit_panel(self):
        ctrl = _sim_controller()
        ctrl.sim_bridge.orientation = AsyncMock(return_value=(1, 2))
        ctrl.sim_bridge.panels = AsyncMock(return_value=({"orientation": 3}, 2))
        assert await ctrl.interface_orientation(UDID) == ("landscape-right", None)

    @pytest.mark.parametrize("exc", [DeviceError("gone", tool="sim-bridge"),
                                     TimeoutError(), ConnectionResetError()])
    async def test_a_failed_read_is_unknown_not_portrait(self, exc):
        ctrl = _sim_controller()
        ctrl.sim_bridge.orientation = AsyncMock(side_effect=exc)
        assert await ctrl.interface_orientation(UDID) == (None, "could not be read")

    @pytest.mark.parametrize("read", [None, 0, 5, 9])
    async def test_an_unreadable_value_is_unknown(self, read):
        ctrl = _sim_controller()
        ctrl.sim_bridge.orientation = AsyncMock(return_value=(read, 1))
        assert await ctrl.interface_orientation(UDID) == (None, "could not be read")

    @pytest.mark.parametrize("kind", [DeviceType.DEVICE, DeviceType.ANDROID_EMULATOR,
                                      DeviceType.ANDROID_DEVICE])
    async def test_only_a_simulator_is_read(self, kind):
        ctrl = _sim_controller(kind=kind)
        name, why = await ctrl.interface_orientation(UDID)
        assert name is None and why
        ctrl.sim_bridge.orientation.assert_not_called()

    async def test_no_sim_bridge(self):
        ctrl = _sim_controller(bridge_ok=False)
        name, why = await ctrl.interface_orientation(UDID)
        assert name is None and "sim-bridge" in why
        ctrl.sim_bridge.orientation.assert_not_called()

    async def test_unknown_device_type(self):
        ctrl = _sim_controller()
        del ctrl._device_type_cache[UDID]
        ctrl.list_devices = AsyncMock(side_effect=DeviceError("no xcrun", tool="simctl"))
        assert await ctrl.interface_orientation(UDID) == (None, "the device type is not known")


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


@pytest.fixture
def app():
    config = ServerConfig(api_key="test-key-12345")
    return create_app(config=config, enable_oslog=False, enable_crash=False, enable_proxy=False)


@pytest.fixture
def ctrl(app):
    ctrl = _sim_controller()
    ctrl._active_udid = UDID
    elements = parse_elements(flatten_nested(copy.deepcopy(NESTED)))
    ctrl.get_ui_elements = AsyncMock(return_value=(elements, UDID))
    ctrl.get_ui_elements_children_of = AsyncMock(return_value=(elements[2:], UDID))
    ctrl.backend_that_served = lambda udid: "sim-bridge"
    app.state.device_controller = ctrl
    return ctrl


async def _get(app, query: str):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(f"/api/v1/device/ui{query}",
                                headers={"Authorization": "Bearer test-key-12345"})


class TestRoute:
    async def test_text(self, app, ctrl):
        resp = await _get(app, "?format=text")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")
        assert resp.text.startswith(
            f"udid: {UDID}\nbackend: sim-bridge\ninterface orientation: portrait\n"
            "elements: 5\n---\nApplication")
        ctrl.get_ui_elements.assert_called_once_with(
            udid=None, snapshot_depth=None, source_timeout=None, mode=None, whole_screen=True)

    async def test_text_with_drop_structural(self, app, ctrl):
        resp = await _get(app, "?format=text&drop_structural=true")
        assert resp.status_code == 200
        assert "2 structural dropped" in resp.text

    async def test_text_with_children_of(self, app, ctrl):
        resp = await _get(app, "?format=text&children_of=Settings")
        assert resp.status_code == 200
        ctrl.get_ui_elements_children_of.assert_called_once()
        assert "elements: 3\n" in resp.text

    async def test_json_is_the_default_and_unchanged(self, app, ctrl):
        for query in ("", "?format=json"):
            resp = await _get(app, query)
            assert resp.status_code == 200
            body = resp.json()
            assert body["element_count"] == 5
            assert all("depth" not in e for e in body["elements"])

    async def test_warnings_reach_the_text(self, app, ctrl):
        ctrl.read_note = lambda: "Device Hub has the input"
        resp = await _get(app, "?format=text")
        assert "warning: Device Hub has the input\n" in resp.text

    async def test_orientation_failure_does_not_fail_the_read(self, app, ctrl):
        ctrl.sim_bridge.orientation = AsyncMock(side_effect=DeviceError("x", tool="sim-bridge"))
        resp = await _get(app, "?format=text")
        assert resp.status_code == 200
        assert "interface orientation: unknown (could not be read)\n" in resp.text

    async def test_invalid_format_is_400_naming_the_valid_ones(self, app, ctrl):
        resp = await _get(app, "?format=yaml")
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "json" in detail and "text" in detail and "yaml" in detail
        ctrl.get_ui_elements.assert_not_called()

    async def test_drop_structural_without_text_is_400(self, app, ctrl):
        for query in ("?drop_structural=true", "?format=json&drop_structural=true"):
            resp = await _get(app, query)
            assert resp.status_code == 400
            assert "format=text" in resp.json()["detail"]
        ctrl.get_ui_elements.assert_not_called()

    async def test_include_raw_with_text_is_400(self, app, ctrl):
        resp = await _get(app, "?format=text&include_raw=true")
        assert resp.status_code == 400
        ctrl.get_ui_elements.assert_not_called()


class TestTextInputsAreKept:
    """An empty text input is somewhere to type, so drop_structural keeps it
    (CodeRabbit on #810): UITextView is not one of the summary's interactive
    types, and an unlabelled one was dropped."""

    @pytest.mark.parametrize("kind", ["TextView", "TextField", "SecureTextField",
                                      "TextArea", "SearchField"])
    def test_an_unlabelled_text_input_is_not_structural(self, kind):
        from server.device.ui_text import is_structural
        from server.models import UIElement

        el = UIElement(type=kind, label="", frame={"x": 0, "y": 0, "width": 100, "height": 40})
        assert is_structural(el) is False

    def test_the_list_is_the_one_quern_types_into(self):
        from server.device.controller_ui import DeviceControllerUI
        from server.device.ui_text import TEXT_INPUT_TYPES

        assert TEXT_INPUT_TYPES == DeviceControllerUI._TEXT_FIELD_TYPES
