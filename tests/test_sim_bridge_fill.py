"""sim-bridge fills childless containers by hit test, inside the bridge (#817).

The pass is Swift, in `tools/sim-bridge.swift` between the "Filling childless
containers" and "End of container filling" marks, and takes its hit test as a
closure. So these tests compile that section alone with a small driver and run
it over fake screens: what a point answers is the first element of the screen
whose frame contains it. Every case that checks the sweep compares it with a
plain fixed sweep over the same bar, which is what the server did before
#196, so a geometry the skip gets wrong fails as a missing element.

macOS only: it needs `swiftc`, and so does sim-bridge itself.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SWIFT = ROOT / "tools" / "sim-bridge.swift"
BEGIN = "// MARK: - Filling childless containers (#817)"
END = "// MARK: - End of container filling"

# The Linux runner has a swiftc, but no CoreGraphics; sim-bridge runs on macOS only.
pytestmark = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("swiftc") is None,
                                reason="needs macOS and swiftc, as sim-bridge does")

DRIVER = r'''
import Foundation
import CoreGraphics

let input = try! JSONSerialization.jsonObject(
    with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let screen = input["screen"] as? [[String: Any]] ?? []
var options = FillOptions()
options.enabled = input["enabled"] as? Bool ?? true
if let cap = input["max_probes"] as? Int { options.maxProbes = cap }
let deadline = Date().addingTimeInterval(input["deadline_s"] as? Double ?? 30)
let delay = input["hit_delay_s"] as? Double ?? 0
var asked: [[Double]] = []
let result = fillContainers(input["tree"] as! [String: Any], options: options,
                            deadline: deadline) { x, y in
    asked.append([x, y])
    if delay > 0 { Thread.sleep(forTimeInterval: delay) }
    return screen.first { e in
        guard let f = fillRect(e) else { return false }
        return f.contains(CGPoint(x: x, y: y))
    }
}
let out: [String: Any] = ["tree": result.tree, "stats": result.stats, "asked": asked]
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out))
'''

APP = {"x": 0.0, "y": 0.0, "width": 402.0, "height": 874.0}
BAR = {"x": 0.0, "y": 795.0, "width": 402.0, "height": 54.0}
STEP = 20.0


@pytest.fixture(scope="module")
def fill_binary(tmp_path_factory) -> Path:
    source = SWIFT.read_text()
    start, end = source.index(BEGIN), source.index(END)
    work = tmp_path_factory.mktemp("fill")
    (work / "fill.swift").write_text("import Foundation\nimport CoreGraphics\n\n"
                                     + source[start:end])
    (work / "main.swift").write_text(DRIVER)
    binary = work / "fill"
    subprocess.run(
        ["swiftc", "-o", str(binary), str(work / "fill.swift"), str(work / "main.swift"),
         "-framework", "Foundation", "-framework", "CoreGraphics"],
        check=True, capture_output=True, timeout=300)
    return binary


@pytest.fixture
def fill(fill_binary):
    def run(tree: dict, screen: list[dict], **opts) -> dict:
        done = subprocess.run([str(fill_binary)], input=json.dumps(
            {"tree": tree, "screen": screen, **opts}).encode(),
            capture_output=True, check=True, timeout=60)
        return json.loads(done.stdout)
    return run


def el(kind: str, x: float, y: float, width: float, height: float, ident: str = "",
       label: str = "", **extra) -> dict:
    return {"type": kind, "AXUniqueId": ident or None, "AXLabel": label,
            "role_description": "",
            "frame": {"x": x, "y": y, "width": width, "height": height}, **extra}


def app(*children: dict) -> dict:
    return {**el("Application", **APP, label="App"), "children": list(children)}


def bar(kind: str = "Group", frame: dict = BAR, **extra) -> dict:
    return {**el(kind, frame["x"], frame["y"], frame["width"], frame["height"], **extra),
            "children": []}


def tab(x: float, w: float, ident: str, y: float = 795.0, h: float = 54.0) -> dict:
    return el("Button", x, y, w, h, ident)


def kids(result: dict, index: int = 0) -> list[dict]:
    return result["tree"]["children"][index]["children"]


def ids(elements: list[dict]) -> list:
    return [e["AXUniqueId"] for e in elements]


def fixed_sweep(screen: list[dict], frame: dict = BAR) -> set:
    """What the server's fixed sweep found: every hit along the middle row at
    each 20 pt point, whose centre is inside the bar."""
    found = set()
    y = frame["y"] + frame["height"] / 2
    x = frame["x"] + STEP / 2
    while x < frame["x"] + frame["width"]:
        for e in screen:
            f = e["frame"]
            if f["x"] <= x < f["x"] + f["width"] and f["y"] <= y < f["y"] + f["height"]:
                cx, cy = f["x"] + f["width"] / 2, f["y"] + f["height"] / 2
                if (frame["x"] <= cx < frame["x"] + frame["width"]
                        and frame["y"] <= cy < frame["y"] + frame["height"]):
                    found.add(e["AXUniqueId"])
                break
        x += STEP
    return found


class TestWhatIsFilled:
    def test_safari_start_page_tab_group(self, fill):
        # Measured on iOS 27.2: four 92.5 pt tabs in a childless TabGroup.
        group = {"x": 16.0, "y": 62.0, "width": 370.0, "height": 44.0}
        tabs = [el("RadioButton", 16 + i * 92.5, 62, 92.5, 44, name)
                for i, name in enumerate(("start-page", "bookmarks", "reading-list", "history"))]
        result = fill(app(bar("TabGroup", group)), tabs)
        assert ids(kids(result)) == ["start-page", "bookmarks", "reading-list", "history"]
        assert all(e["probed"] is True for e in kids(result))
        assert result["stats"]["probes"] == 4
        assert result["stats"]["added"] == 4

    def test_a_plain_group_is_filled_whatever_its_label(self, fill):
        # Safari's tab overview: a Group with no id or label around Search.
        top = {"x": 0.0, "y": 62.0, "width": 402.0, "height": 44.0}
        items = [el("Button", 20, 66, 36, 36, "SearchButton"),
                 el("Button", 346, 66, 36, 36, "MoreEditOptionsButton")]
        result = fill(app(bar("Group", top)), items)
        assert ids(kids(result)) == ["SearchButton", "MoreEditOptionsButton"]

    def test_a_title_overhanging_its_bar_is_its_bar_s(self, fill):
        # Photos' "Library, 6 Photos" heading runs from y=45.7 to 122 on a bar
        # from 62 to 116: inside by its centre.
        nav = {"x": 0.0, "y": 62.0, "width": 402.0, "height": 54.0}
        heading = el("Heading", 16, 45.7, 111.7, 76.7, "title")
        result = fill(app(bar("Group", nav, ident="Library")), [heading])
        assert ids(kids(result)) == ["title"]

    def test_a_hit_centred_outside_the_container_is_not_its_child(self, fill):
        nearby = el("Button", 0, 700, 402, 120, "below")  # centre y=760, above the bar
        result = fill(app(bar("Toolbar")), [nearby])
        assert kids(result) == []

    def test_an_element_already_in_the_tree_is_not_added_again(self, fill):
        known = el("Button", 25, 795, 77, 54, "tab_0")
        tree = app(bar("Toolbar"), dict(known, children=[]))
        result = fill(tree, [known])
        assert kids(result) == []
        assert result["stats"]["added"] == 0

    def test_a_button_exactly_filling_its_group_is_found(self, fill):
        # Keyed on type, label and id as well as frame: the frame alone is the
        # group's own.
        result = fill(app(bar("Toolbar")), [el("Button", **BAR, ident="whole")])
        assert ids(kids(result)) == ["whole"]

    def test_tall_containers_get_a_row_every_44_points(self, fill):
        panel = {"x": 0.0, "y": 200.0, "width": 402.0, "height": 176.0}
        items = [el("Button", 10, 200 + r * 44, 40, 44, f"r{r}") for r in range(4)]
        result = fill(app(bar("Toolbar", panel)), items)
        assert ids(kids(result)) == ["r0", "r1", "r2", "r3"]
        assert sorted({y for _, y in result["asked"]}) == [222.0, 266.0, 310.0, 354.0]


class TestWhatIsACandidate:
    @pytest.mark.parametrize("kind", ["Group", "Toolbar", "TabGroup"])
    def test_childless_container_types(self, fill, kind):
        assert fill(app(bar(kind)), [])["stats"]["candidates"] == 1

    def test_a_bar_by_subrole_whatever_its_type(self, fill):
        tree = app(bar("NavigationBar", role_description="Nav bar"))
        assert fill(tree, [])["stats"]["candidates"] == 1

    def test_not_a_button_nor_a_container_with_children(self, fill):
        tree = app(bar("Button"), {**bar("Group"), "children": [tab(0, 40, "x")]})
        assert fill(tree, [])["stats"]["candidates"] == 0

    def test_not_one_whose_centre_is_off_screen(self, fill):
        tree = app(bar("Toolbar", {"x": 0.0, "y": 900.0, "width": 402.0, "height": 54.0}))
        assert fill(tree, [])["stats"]["candidates"] == 0

    def test_counted_but_not_probed_when_not_asked(self, fill):
        tree = app(bar("Toolbar"))
        result = fill(tree, [tab(25, 77, "tab_0")], enabled=False)
        assert result["stats"] == {"candidates": 1}
        assert result["asked"] == []
        assert result["tree"] == tree


class TestPlainGroupsAndKnownBars:
    def test_a_tall_plain_group_with_nothing_at_its_centre_costs_one_probe(self, fill):
        panel = bar("Group", {"x": 0.0, "y": 200.0, "width": 402.0, "height": 300.0})
        result = fill(app(panel), [el("Button", 0, 200, 40, 44, "corner")])
        assert result["stats"]["probes"] == 1
        assert kids(result) == []

    def test_a_plain_group_answering_as_itself_at_its_centre_costs_one_probe(self, fill):
        group = bar("Group")
        result = fill(app(group), [el("Group", **BAR)])
        assert result["stats"]["probes"] == 1
        assert kids(result) == []

    def test_a_known_bar_is_swept_even_when_its_centre_is_empty(self, fill):
        # A nav bar with no title has nothing at its centre.
        items = [tab(10, 40, "back"), tab(350, 40, "more")]
        result = fill(app(bar("Toolbar")), items)
        assert ids(kids(result)) == ["back", "more"]

    @pytest.mark.parametrize("extra", [
        {"AXLabel": "Tab Bar"},
        {"AXUniqueId": "Library", "frame": {"x": 0.0, "y": 62.0, "width": 402.0, "height": 54.0}},
    ], ids=["labelled-tab-bar", "swiftui-nav-bar"])
    def test_groups_the_server_rule_knew_are_known_bars(self, fill, extra):
        group = {**bar("Group"), **extra}
        frame = group["frame"]
        items = [el("Button", frame["x"] + 10, frame["y"], 40, frame["height"], "left"),
                 el("Button", frame["x"] + 350, frame["y"], 40, frame["height"], "right")]
        assert ids(kids(fill(app(group), items))) == ["left", "right"]

    def test_known_bars_go_first_under_the_cap(self, fill):
        plain = bar("Group", {"x": 0.0, "y": 300.0, "width": 402.0, "height": 54.0})
        busy = [el("Button", 0, 300, 10, 54, f"p{i}") for i in range(1)]  # centre answers
        busy.append(el("Button", 180, 300, 40, 54, "plain_mid"))
        result = fill(app(plain, bar("Toolbar")), busy + [tab(25, 77, "tab_0")], max_probes=3)
        assert "tab_0" in ids(kids(result, 1))
        assert result["stats"]["capped"] is True


class TestStoppingEarly:
    def test_the_cap_is_reported(self, fill):
        result = fill(app(bar("Toolbar")), [], max_probes=5)
        stats = result["stats"]
        assert stats["probes"] == 5
        assert stats["capped"] is True and stats["timed_out"] is False

    def test_a_cap_exactly_spent_on_the_last_point_is_not_capped(self, fill):
        result = fill(app(bar("Toolbar")), [], max_probes=20)  # 10, 30 ... 390
        assert result["stats"]["probes"] == 20
        assert result["stats"]["capped"] is False

    def test_a_deadline_already_passed_probes_nothing_and_says_so(self, fill):
        result = fill(app(bar("Toolbar")), [tab(25, 77, "tab_0")], deadline_s=-1)
        stats = result["stats"]
        assert stats["probes"] == 0 and stats["timed_out"] is True
        assert result["asked"] == []

    def test_a_last_hit_test_that_ran_past_the_deadline_is_timed_out(self, fill):
        # Asked in time, answered after: it reads as a miss, and no probe
        # after it is left to notice.
        one_point = bar("Toolbar", {"x": 0.0, "y": 795.0, "width": 20.0, "height": 54.0})
        result = fill(app(one_point), [], deadline_s=0.1, hit_delay_s=0.3)
        assert result["stats"]["probes"] == 1
        assert result["stats"]["timed_out"] is True

    def test_a_finished_pass_is_neither(self, fill):
        stats = fill(app(bar("Toolbar")), [tab(25, 77, "tab_0")])["stats"]
        assert stats["capped"] is False and stats["timed_out"] is False
        assert stats["swept"] == 1


class TestTheSweep:
    """Ported from the server's adaptive sweep (#196), which this replaces."""

    FIVE_TABS = [tab(x, 77, f"tab_{i}") for i, x in enumerate((25, 94, 162, 231, 300))]
    TOOLBAR = [tab(x, 38, f"tool_{i}") for i, x in enumerate(range(12, 402, 60))]
    TOUCHING = [tab(x, 50, f"seg_{i}") for i, x in enumerate(range(1, 352, 50))]

    def test_the_measured_five_tab_bar(self, fill):
        result = fill(app(bar("Toolbar")), self.FIVE_TABS)
        assert set(ids(kids(result))) == fixed_sweep(self.FIVE_TABS)
        assert len(kids(result)) == 5
        assert result["stats"]["probes"] < 10          # the fixed sweep asks 20

    @pytest.mark.parametrize("items", [TOOLBAR, TOUCHING], ids=["toolbar-22pt-gaps", "touching"])
    def test_same_elements_as_the_fixed_sweep(self, fill, items):
        result = fill(app(bar("Toolbar")), items)
        assert set(ids(kids(result))) == fixed_sweep(items)
        assert len(kids(result)) == len(items)

    @pytest.mark.parametrize("items", [FIVE_TABS, TOOLBAR, TOUCHING],
                             ids=["tabs", "toolbar", "touching"])
    def test_every_step_is_the_rule_and_no_further(self, fill, items):
        # After a hit, the first grid point at or past its right edge; after a
        # miss, one step. Further can step over an item.
        xs = [x for x, _ in fill(app(bar("Toolbar")), items)["asked"]]
        first = BAR["x"] + STEP / 2
        for here, there in zip(xs, xs[1:]):
            under = next((i["frame"] for i in items
                          if i["frame"]["x"] <= here < i["frame"]["x"] + i["frame"]["width"]), None)
            expected = here + STEP
            if under is not None:
                right = under["x"] + under["width"]
                expected = max(expected, first + math.ceil((right - first) / STEP) * STEP)
            assert there == pytest.approx(expected), (here, there, under)

    @pytest.mark.parametrize("items", [FIVE_TABS, TOOLBAR, TOUCHING],
                             ids=["tabs", "toolbar", "touching"])
    def test_only_grid_points_and_every_one_outside_a_hit(self, fill, items):
        asked = {round(x, 6) for x, _ in fill(app(bar("Toolbar")), items)["asked"]}
        grid = {round(STEP / 2 + n * STEP, 6) for n in range(20)}
        assert asked <= grid
        for x in grid - asked:
            assert any(i["frame"]["x"] <= x < i["frame"]["x"] + i["frame"]["width"]
                       for i in items), x

    def test_a_background_spanning_the_bar_is_not_skipped_across(self, fill):
        items = [tab(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220, 320))]
        screen = items + [tab(0, 400, "bar_content")]
        result = fill(app(bar("Toolbar")), screen)
        assert set(ids(kids(result))) == fixed_sweep(screen)
        assert len(kids(result)) == 5                  # four tabs and the background

    def test_a_hit_reported_away_from_its_point_skips_nothing(self, fill):
        # The first point answers with an element elsewhere on the bar.
        elsewhere = tab(350, 40, "elsewhere")
        items = [tab(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220))]
        decoy = dict(elsewhere, frame={"x": 0.0, "y": 795.0, "width": 15.0, "height": 54.0})
        result = fill(app(bar("Toolbar")), [decoy, *items, elsewhere])
        assert {"tab_0", "tab_1", "tab_2"} <= set(ids(kids(result)))

    def test_a_hit_on_another_row_skips_nothing(self, fill):
        # A frame covering the x but not the probed row says nothing about it.
        off_row = el("Other", 0, 0, 100, 20, "off_row")
        reported = dict(off_row, frame={"x": 0.0, "y": 795.0, "width": 15.0, "height": 54.0})
        result = fill(app(bar("Toolbar")), [reported, tab(40, 40, "on_row")])
        assert "on_row" in ids(kids(result))

    def test_the_container_answering_for_itself_is_neither_found_nor_skipped(self, fill):
        screen = [tab(200, 60, "tab_mid"), el("Toolbar", **BAR)]
        result = fill(app(bar("Toolbar")), screen)
        assert ids(kids(result)) == ["tab_mid"]
