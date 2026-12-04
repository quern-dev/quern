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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SWIFT = ROOT / "tools" / "sim-bridge.swift"
BEGIN = "// MARK: - Filling childless containers (#817)"
END = "// MARK: - End of container filling"

# The Linux runner has a swiftc, but no CoreGraphics; sim-bridge runs on macOS only.
pytestmark = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("swiftc") is None,
                                reason="needs macOS and swiftc, as sim-bridge does")

#: The `fill` fixture: a tree, a screen and the driver's options in; the
#: driver's `tree`, `stats` and `asked` out.
Fill = Callable[..., dict[str, Any]]

DRIVER = r'''
import Foundation
import CoreGraphics

let input = try! JSONSerialization.jsonObject(
    with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let screen = input["screen"] as? [[String: Any]] ?? []
var options = FillOptions()
options.enabled = input["enabled"] as? Bool ?? true
if let cap = input["max_probes"] as? Int { options.maxProbes = cap }
// A fake clock that only a hit test moves, by hit_delay_s: no race with the
// machine's load.
var clock = Date(timeIntervalSince1970: 0)
let deadline = clock.addingTimeInterval(input["deadline_s"] as? Double ?? 30)
let delay = input["hit_delay_s"] as? Double ?? 0
var asked: [[Double]] = []
let result = fillContainers(input["tree"] as! [String: Any], options: options,
                            deadline: deadline, now: { clock }) { x, y in
    asked.append([x, y])
    clock = clock.addingTimeInterval(delay)
    // An element answers where its `at` says, else where its frame is, so a
    // test can make a hit report a frame away from the point asked.
    guard var e = screen.first(where: { e in
        guard let f = fillRect((e["at"] as? [String: Any]).map { ["frame": $0] } ?? e)
        else { return false }
        return f.contains(CGPoint(x: x, y: y))
    }) else { return nil }
    e.removeValue(forKey: "at")
    return e
}
// Pairs of pids, -1 for one that could not be read, through the
// same-process rule the bridge applies to every hit.
let pidPairs = (input["same_process"] as? [[Int]] ?? []).map { pair in
    fillSameProcess(pair[0] < 0 ? nil : Int32(pair[0]), pair[1] < 0 ? nil : Int32(pair[1]))
}
let out: [String: Any] = ["tree": result.tree, "stats": result.stats, "asked": asked,
                          "same_process": pidPairs]
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out))
'''

APP = {"x": 0.0, "y": 0.0, "width": 402.0, "height": 874.0}
BAR = {"x": 0.0, "y": 795.0, "width": 402.0, "height": 54.0}
STEP = 20.0


@pytest.fixture(scope="module")
def fill_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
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
def fill(fill_binary: Path) -> Fill:
    def run(tree: dict, screen: list[dict], **opts: Any) -> dict[str, Any]:
        done = subprocess.run([str(fill_binary)], input=json.dumps(
            {"tree": tree, "screen": screen, **opts}).encode(),
            capture_output=True, check=True, timeout=60)
        return json.loads(done.stdout)
    return run


def el(kind: str, x: float, y: float, width: float, height: float, ident: str = "",
       label: str = "", **extra: Any) -> dict:
    return {"type": kind, "AXUniqueId": ident or None, "AXLabel": label,
            "role_description": "",
            "frame": {"x": x, "y": y, "width": width, "height": height}, **extra}


def app(*children: dict) -> dict:
    return {**el("Application", **APP, label="App"), "children": list(children)}


def bar(kind: str = "Group", frame: dict = BAR, **extra: Any) -> dict:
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
    def test_safari_start_page_tab_group(self, fill: Fill):
        # Measured on iOS 27.2: four 92.5 pt tabs in a childless TabGroup.
        group = {"x": 16.0, "y": 62.0, "width": 370.0, "height": 44.0}
        tabs = [el("RadioButton", 16 + i * 92.5, 62, 92.5, 44, name)
                for i, name in enumerate(("start-page", "bookmarks", "reading-list", "history"))]
        result = fill(app(bar("TabGroup", group)), tabs)
        assert ids(kids(result)) == ["start-page", "bookmarks", "reading-list", "history"]
        assert all(e["probed"] is True for e in kids(result))
        assert result["stats"]["probes"] == 4
        assert result["stats"]["added"] == 4

    def test_a_plain_group_is_filled_whatever_its_label(self, fill: Fill):
        # Safari's tab overview: a Group with no id or label around Search.
        top = {"x": 0.0, "y": 62.0, "width": 402.0, "height": 44.0}
        items = [el("Button", 20, 66, 36, 36, "SearchButton"),
                 el("Button", 346, 66, 36, 36, "MoreEditOptionsButton")]
        result = fill(app(bar("Group", top)), items)
        assert ids(kids(result)) == ["SearchButton", "MoreEditOptionsButton"]

    def test_a_title_overhanging_its_bar_is_its_bar_s(self, fill: Fill):
        # Photos' "Library, 6 Photos" heading runs from y=45.7 to 122 on a bar
        # from 62 to 116: inside by its centre.
        nav = {"x": 0.0, "y": 62.0, "width": 402.0, "height": 54.0}
        heading = el("Heading", 16, 45.7, 111.7, 76.7, "title")
        result = fill(app(bar("Group", nav, ident="Library")), [heading])
        assert ids(kids(result)) == ["title"]

    def test_a_hit_centred_outside_the_container_is_not_its_child(self, fill: Fill):
        nearby = el("Button", 0, 700, 402, 120, "below")  # centre y=760, above the bar
        result = fill(app(bar("Toolbar")), [nearby])
        assert kids(result) == []

    def test_an_element_already_in_the_tree_is_not_added_again(self, fill: Fill):
        known = el("Button", 25, 795, 77, 54, "tab_0")
        tree = app(bar("Toolbar"), dict(known, children=[]))
        result = fill(tree, [known])
        assert kids(result) == []
        assert result["stats"]["added"] == 0

    def test_a_button_exactly_filling_its_group_is_found(self, fill: Fill):
        # Keyed on type, label and id as well as frame: the frame alone is the
        # group's own.
        result = fill(app(bar("Toolbar")), [el("Button", **BAR, ident="whole")])
        assert ids(kids(result)) == ["whole"]

    def test_tall_containers_get_a_row_every_44_points(self, fill: Fill):
        panel = {"x": 0.0, "y": 200.0, "width": 402.0, "height": 176.0}
        items = [el("Button", 10, 200 + r * 44, 40, 44, f"r{r}") for r in range(4)]
        result = fill(app(bar("Toolbar", panel)), items)
        assert ids(kids(result)) == ["r0", "r1", "r2", "r3"]
        assert sorted({y for _, y in result["asked"]}) == [222.0, 266.0, 310.0, 354.0]


class TestWhatIsACandidate:
    @pytest.mark.parametrize("kind", ["Group", "Toolbar", "TabGroup"])
    def test_childless_container_types(self, fill: Fill, kind: str):
        assert fill(app(bar(kind)), [])["stats"]["candidates"] == 1

    def test_a_bar_by_subrole_whatever_its_type(self, fill: Fill):
        tree = app(bar("NavigationBar", role_description="Nav bar"))
        assert fill(tree, [])["stats"]["candidates"] == 1

    def test_not_a_button_nor_a_container_with_children(self, fill: Fill):
        tree = app(bar("Button"), {**bar("Group"), "children": [tab(0, 40, "x")]})
        assert fill(tree, [])["stats"]["candidates"] == 0

    def test_not_one_whose_centre_is_off_screen(self, fill: Fill):
        tree = app(bar("Toolbar", {"x": 0.0, "y": 900.0, "width": 402.0, "height": 54.0}))
        assert fill(tree, [])["stats"]["candidates"] == 0

    def test_counted_but_not_probed_when_not_asked(self, fill: Fill):
        tree = app(bar("Toolbar"))
        result = fill(tree, [tab(25, 77, "tab_0")], enabled=False)
        assert result["stats"] == {"candidates": 1}
        assert result["asked"] == []
        assert result["tree"] == tree


class TestPlainGroupsAndKnownBars:
    def test_a_tall_plain_group_with_nothing_at_its_centre_costs_one_probe(self, fill: Fill):
        panel = bar("Group", {"x": 0.0, "y": 200.0, "width": 402.0, "height": 300.0})
        result = fill(app(panel), [el("Button", 0, 200, 40, 44, "corner")])
        assert result["stats"]["probes"] == 1
        assert kids(result) == []

    def test_a_plain_group_answering_as_itself_at_its_centre_costs_one_probe(self, fill: Fill):
        group = bar("Group")
        result = fill(app(group), [el("Group", **BAR)])
        assert result["stats"]["probes"] == 1
        assert kids(result) == []

    def test_a_known_bar_is_swept_even_when_its_centre_is_empty(self, fill: Fill):
        # A nav bar with no title has nothing at its centre.
        items = [tab(10, 40, "back"), tab(350, 40, "more")]
        result = fill(app(bar("Toolbar")), items)
        assert ids(kids(result)) == ["back", "more"]

    @pytest.mark.parametrize("extra", [
        {"AXLabel": "Tab Bar"},
        {"AXUniqueId": "Library", "frame": {"x": 0.0, "y": 62.0, "width": 402.0, "height": 54.0}},
    ], ids=["labelled-tab-bar", "swiftui-nav-bar"])
    def test_groups_the_server_rule_knew_are_known_bars(self, fill: Fill, extra: dict):
        group = {**bar("Group"), **extra}
        frame = group["frame"]
        items = [el("Button", frame["x"] + 10, frame["y"], 40, frame["height"], "left"),
                 el("Button", frame["x"] + 350, frame["y"], 40, frame["height"], "right")]
        assert ids(kids(fill(app(group), items))) == ["left", "right"]

    def test_known_bars_go_first_under_the_cap(self, fill: Fill):
        plain = bar("Group", {"x": 0.0, "y": 300.0, "width": 402.0, "height": 54.0})
        busy = [el("Button", 0, 300, 10, 54, f"p{i}") for i in range(1)]  # centre answers
        busy.append(el("Button", 180, 300, 40, 54, "plain_mid"))
        result = fill(app(plain, bar("Toolbar")), busy + [tab(25, 77, "tab_0")], max_probes=3)
        assert "tab_0" in ids(kids(result, 1))
        assert result["stats"]["capped"] is True


class TestStoppingEarly:
    def test_the_cap_is_reported(self, fill: Fill):
        result = fill(app(bar("Toolbar")), [], max_probes=5)
        stats = result["stats"]
        assert stats["probes"] == 5
        assert stats["capped"] is True and stats["timed_out"] is False

    def test_a_cap_exactly_spent_on_the_last_point_is_not_capped(self, fill: Fill):
        result = fill(app(bar("Toolbar")), [], max_probes=20)  # 10, 30 ... 390
        assert result["stats"]["probes"] == 20
        assert result["stats"]["capped"] is False

    def test_a_deadline_already_passed_probes_nothing_and_says_so(self, fill: Fill):
        result = fill(app(bar("Toolbar")), [tab(25, 77, "tab_0")], deadline_s=-1)
        stats = result["stats"]
        assert stats["probes"] == 0 and stats["timed_out"] is True
        assert stats["swept"] == 0
        assert result["asked"] == []

    def test_a_bar_the_cap_left_unprobed_is_not_counted_swept(self, fill: Fill):
        stats = fill(app(bar("Toolbar")), [], max_probes=0)["stats"]
        assert stats["probes"] == 0 and stats["swept"] == 0
        assert stats["capped"] is True

    def test_a_last_hit_test_that_ran_past_the_deadline_is_timed_out(self, fill: Fill):
        # Asked in time, answered after: it reads as a miss, and no probe
        # after it is left to notice.
        one_point = bar("Toolbar", {"x": 0.0, "y": 795.0, "width": 20.0, "height": 54.0})
        result = fill(app(one_point), [], deadline_s=0.1, hit_delay_s=0.3)
        assert result["asked"] == [[10.0, 822.0]]
        assert result["stats"]["probes"] == 1
        assert result["stats"]["timed_out"] is True

    def test_a_last_hit_test_answered_past_the_deadline_is_not_timed_out(self, fill: Fill):
        # It came back late with an answer: nothing was cut short.
        one_point = bar("Toolbar", {"x": 0.0, "y": 795.0, "width": 20.0, "height": 54.0})
        result = fill(app(one_point), [el("Button", 2, 800, 16, 40, "late")],
                      deadline_s=0.1, hit_delay_s=0.3)
        assert ids(kids(result)) == ["late"]
        assert result["stats"]["timed_out"] is False

    def test_a_finished_pass_is_neither(self, fill: Fill):
        stats = fill(app(bar("Toolbar")), [tab(25, 77, "tab_0")])["stats"]
        assert stats["capped"] is False and stats["timed_out"] is False
        assert stats["swept"] == 1


class TestTheReport:
    def test_a_fill_with_nothing_to_do_reports_in_full(self, fill: Fill):
        stats = fill(app(el("Button", 0, 0, 10, 10, "b")), [])["stats"]
        assert stats == {"candidates": 0, "swept": 0, "probes": 0, "added": 0,
                         "capped": False, "timed_out": False, "ms": 0}

    def test_a_read_that_does_not_fill_reports_its_candidates_only(self, fill: Fill):
        stats = fill(app(bar("Toolbar")), [], enabled=False)["stats"]
        assert stats == {"candidates": 1}


class TestWhatAHitMayAdd:
    def test_a_hit_whose_fields_join_to_a_listed_ones_is_still_new(self, fill: Fill):
        # "A|B" + "C" and "A" + "B|C" read alike once joined with "|".
        frame = (100.0, 800.0, 40.0, 40.0)
        listed = {**el("Button", *frame, ident="C", label="A|B"), "children": []}
        hit = el("Button", *frame, ident="B|C", label="A")
        result = fill(app(listed, bar("Toolbar")), [hit])
        assert [(e["AXLabel"], e["AXUniqueId"]) for e in kids(result, 1)] == [("A", "B|C")]

    def test_a_hit_already_listed_is_not_added_again(self, fill: Fill):
        frame = (100.0, 800.0, 40.0, 40.0)
        listed = {**el("Button", *frame, ident="C", label="A"), "children": []}
        result = fill(app(listed, bar("Toolbar")), [el("Button", *frame, ident="C", label="A")])
        assert kids(result, 1) == []

    def test_only_two_pids_that_differ_reject_a_hit(self, fill: Fill):
        pairs = [[100, 100], [100, 200], [-1, 200], [100, -1], [-1, -1]]
        result = fill(app(), [], same_process=pairs)
        assert result["same_process"] == [True, False, True, True, True]


class TestTheGeometry:
    def test_a_container_the_walk_never_listed_is_left_alone(self, fill: Fill):
        unlisted = el("Toolbar", **BAR)                  # no children key at all
        result = fill(app(unlisted), [tab(25, 77, "tab_0")])
        assert result["stats"]["candidates"] == 0
        assert result["asked"] == []
        assert "children" not in result["tree"]["children"][0]

    def test_points_off_the_screen_are_not_asked(self, fill: Fill):
        # Its centre is on screen, so it is a candidate; its left half is not.
        overhanging = {"x": -200.0, "y": 795.0, "width": 500.0, "height": 54.0}
        result = fill(app(bar("Toolbar", overhanging)), [tab(100, 40, "on_screen")],
                      max_probes=15)
        assert all(x >= 0 for x, _ in result["asked"])
        assert "on_screen" in ids(kids(result))
        assert result["stats"]["capped"] is False

    def test_a_bar_narrower_than_a_step_is_asked_in_its_middle(self, fill: Fill):
        narrow = {"x": 100.0, "y": 795.0, "width": 10.0, "height": 54.0}
        result = fill(app(bar("Toolbar", narrow)), [el("Button", 102, 800, 6, 40, "dot")])
        assert result["asked"] == [[105.0, 822.0]]
        assert ids(kids(result)) == ["dot"]


class TestTheSweep:
    """Ported from the server's adaptive sweep (#196), which this replaces."""

    FIVE_TABS = [tab(x, 77, f"tab_{i}") for i, x in enumerate((25, 94, 162, 231, 300))]
    TOOLBAR = [tab(x, 38, f"tool_{i}") for i, x in enumerate(range(12, 402, 60))]
    TOUCHING = [tab(x, 50, f"seg_{i}") for i, x in enumerate(range(1, 352, 50))]

    def test_the_measured_five_tab_bar(self, fill: Fill):
        result = fill(app(bar("Toolbar")), self.FIVE_TABS)
        assert set(ids(kids(result))) == fixed_sweep(self.FIVE_TABS)
        assert len(kids(result)) == 5
        assert result["stats"]["probes"] < 10          # the fixed sweep asks 20

    @pytest.mark.parametrize("items", [TOOLBAR, TOUCHING], ids=["toolbar-22pt-gaps", "touching"])
    def test_same_elements_as_the_fixed_sweep(self, fill: Fill, items: list[dict]):
        result = fill(app(bar("Toolbar")), items)
        assert set(ids(kids(result))) == fixed_sweep(items)
        assert len(kids(result)) == len(items)

    @pytest.mark.parametrize("items", [FIVE_TABS, TOOLBAR, TOUCHING],
                             ids=["tabs", "toolbar", "touching"])
    def test_every_step_is_the_rule_and_no_further(self, fill: Fill, items: list[dict]):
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
    def test_only_grid_points_and_every_one_outside_a_hit(self, fill: Fill, items: list[dict]):
        asked = {round(x, 6) for x, _ in fill(app(bar("Toolbar")), items)["asked"]}
        grid = {round(STEP / 2 + n * STEP, 6) for n in range(20)}
        assert asked <= grid
        for x in grid - asked:
            assert any(i["frame"]["x"] <= x < i["frame"]["x"] + i["frame"]["width"]
                       for i in items), x

    def test_a_background_spanning_the_bar_is_not_skipped_across(self, fill: Fill):
        items = [tab(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220, 320))]
        screen = items + [tab(0, 400, "bar_content")]
        result = fill(app(bar("Toolbar")), screen)
        assert set(ids(kids(result))) == fixed_sweep(screen)
        assert len(kids(result)) == 5                  # four tabs and the background

    def test_a_hit_reported_away_from_its_point_skips_nothing(self, fill: Fill):
        # x=10 answers with an element at the bar's far end: skipping past
        # that frame would step over every tab.
        answer = dict(tab(350, 40, "elsewhere"),
                      at={"x": 0.0, "y": 795.0, "width": 15.0, "height": 54.0})
        items = [tab(x, 60, f"tab_{i}") for i, x in enumerate((20, 120, 220))]
        result = fill(app(bar("Toolbar")), [answer, *items])
        assert {"tab_0", "tab_1", "tab_2"} <= set(ids(kids(result)))

    def test_a_hit_on_another_row_skips_nothing(self, fill: Fill):
        # x=10 on the bar's row answers with a frame covering x but above the
        # row, and reaching past a real control at x=40.
        answer = dict(el("Button", 0, 0, 100, 20, "off_row"),
                      at={"x": 0.0, "y": 795.0, "width": 15.0, "height": 54.0})
        result = fill(app(bar("Toolbar")), [answer, tab(40, 40, "on_row")])
        assert "on_row" in ids(kids(result))

    @pytest.mark.parametrize("kind", ["Group", "Other", "Image"])
    def test_a_background_narrower_than_half_is_not_skipped_across(self, fill: Fill, kind: str):
        # x=10 hits the background; a button drawn in front of it at 20-60
        # answers x=30, which a skip to the background's right edge passes.
        screen = [tab(20, 40, "front"), el(kind, 0, 795, 100, 54, "behind")]
        result = fill(app(bar("Toolbar")), screen)
        assert "front" in ids(kids(result))
        assert set(ids(kids(result))) == fixed_sweep(screen)

    def test_the_container_answering_for_itself_is_neither_found_nor_skipped(self, fill: Fill):
        screen = [tab(200, 60, "tab_mid"), el("Toolbar", **BAR)]
        result = fill(app(bar("Toolbar")), screen)
        assert ids(kids(result)) == ["tab_mid"]
