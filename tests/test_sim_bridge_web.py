"""sim-bridge adds the web pages on screen to the tree, by hit test (#817).

The pass is Swift, in `tools/sim-bridge.swift` between the "Web pages" and
"End of web pages" marks, and uses the fill section's tree nodes. So these
tests compile both sections alone with a small driver and run the pass over
fake screens: what a point answers is the first element of the screen whose
frame contains it -- a page if it carries one, something native otherwise --
and nothing where no element does.

macOS only: it needs `swiftc`, and so does sim-bridge itself.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SWIFT = ROOT / "tools" / "sim-bridge.swift"
SECTIONS = [
    ("// MARK: - Filling childless containers (#817)", "// MARK: - End of container filling"),
    ("// MARK: - Web pages (#817)", "// MARK: - End of web pages"),
]

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("swiftc") is None,
                                reason="needs macOS and swiftc, as sim-bridge does")

#: The `web` fixture: a tree, a screen and the driver's options in; the
#: driver's `tree`, `stats` and `asked` out.
Web = Callable[..., dict[str, Any]]

DRIVER = r'''
import Foundation
import CoreGraphics

let input = try! JSONSerialization.jsonObject(
    with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let screen = input["screen"] as? [[String: Any]] ?? []
// A fake clock that only a hit test moves, by hit_delay_s.
var clock = Date(timeIntervalSince1970: 0)
let deadline = clock.addingTimeInterval(input["deadline_s"] as? Double ?? 30)
let delay = input["hit_delay_s"] as? Double ?? 0
var asked: [[Double]] = []
let result = addWebPages(input["tree"] as! [String: Any], reason: "asked",
                         options: WebOptions(), deadline: deadline, now: { clock }) { x, y in
    asked.append([x, y])
    clock = clock.addingTimeInterval(delay)
    guard let e = screen.first(where: { e in
        fillRect(e)?.contains(CGPoint(x: x, y: y)) ?? false
    }) else { return nil }
    if let page = e["page"] as? [String: Any] {
        return .page(page, complete: e["cut_short"] as? Bool != true)
    }
    return .native
}
// [mode, bundle or "", remembered] through the rule that decides whether a
// read runs the pass.
let reasons: [Any] = (input["reasons"] as? [[Any]] ?? []).map { c in
    let mode = WebMode(rawValue: c[0] as! String)!
    let bundle = c[1] as! String
    return webPassReason(mode, bundle: bundle.isEmpty ? nil : bundle,
                         remembered: c[2] as! Bool) ?? NSNull()
}
// "same_front": true, false or null applies the check that the app read is
// still in front; absent, the pass's own result.
let kept = input.keys.contains("same_front")
    ? keepWebPass(result, original: input["tree"] as! [String: Any],
                  sameFront: input["same_front"] as? Bool)
    : result
let out: [String: Any] = ["tree": kept.tree, "stats": kept.stats, "asked": asked,
                          "reasons": reasons]
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out))
'''

APP = {"x": 0.0, "y": 0.0, "width": 400.0, "height": 800.0}
#: The grid's points on APP: four columns, eight rows, at cell centres.
XS = [50.0, 150.0, 250.0, 350.0]
YS = [50.0, 150.0, 250.0, 350.0, 450.0, 550.0, 650.0, 750.0]


@pytest.fixture(scope="module")
def web_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    source = SWIFT.read_text()
    parts = [source[source.index(begin):source.index(end)] for begin, end in SECTIONS]
    work = tmp_path_factory.mktemp("web")
    (work / "web.swift").write_text("import Foundation\nimport CoreGraphics\n\n"
                                    + "\n".join(parts))
    (work / "main.swift").write_text(DRIVER)
    binary = work / "web"
    subprocess.run(
        ["swiftc", "-o", str(binary), str(work / "web.swift"), str(work / "main.swift"),
         "-framework", "Foundation", "-framework", "CoreGraphics"],
        check=True, capture_output=True, timeout=300)
    return binary


@pytest.fixture
def web(web_binary: Path) -> Web:
    def run(tree: dict | None = None, screen: list[dict] | None = None,
            **opts: Any) -> dict[str, Any]:
        done = subprocess.run([str(web_binary)], input=json.dumps(
            {"tree": tree or app(), "screen": screen or [], **opts}).encode(),
            capture_output=True, check=True, timeout=60)
        return json.loads(done.stdout)
    return run


def el(kind: str, x: float, y: float, width: float, height: float, label: str = "",
       **extra: Any) -> dict:
    return {"type": kind, "AXUniqueId": None, "AXLabel": label, "role_description": "",
            "frame": {"x": x, "y": y, "width": width, "height": height}, **extra}


def app(*children: dict) -> dict:
    return {**el("Application", **APP, label="App"), "children": list(children)}


def page(x: float, y: float, width: float, height: float, *kids: dict,
         label: str = "") -> dict:
    """A web area, walked with its children, as the bridge's climb returns it."""
    return {**el("Group", x, y, width, height, label), "children": list(kids)}


def showing(area: dict) -> dict:
    """The screen element a hit inside `area` answers with: the page."""
    return {**el("StaticText", **area["frame"]), "page": area}


def nodes(tree: dict) -> list[dict]:
    out = [tree]
    for kid in tree.get("children", []):
        out.extend(nodes(kid))
    return out


ARTICLE = page(0, 100, 400, 600,
               el("Heading", 20, 120, 300, 40, "Title"),
               {**el("Group", 20, 200, 360, 60), "children": [
                   el("Link", 30, 210, 100, 20, "Learn more")]},
               el("Button", 20, 300, 100, 44, "Search"),
               label="Example")


class TestWhenItRuns:
    """Measured: nothing in the tree says a screen has a page, and the pass
    costs 12-28 hit tests where there is none. So it runs in Safari, where
    the last pass found a page, and when a lookup asks."""

    def test_the_rule(self, web: Web):
        cases = [
            ["off", "com.apple.mobilesafari", True],
            ["force", "", False],
            ["force", "com.example.native", False],
            ["auto", "com.apple.mobilesafari", False],
            ["auto", "com.example.app", True],
            ["auto", "com.example.app", False],
            ["auto", "", False],
        ]
        assert web(reasons=cases)["reasons"] == [
            None, "asked", "asked", "safari", "remembered", None, None]


class TestWhatItAdds:
    def test_a_page_goes_under_the_app_with_every_node_marked(self, web: Web):
        native = el("Button", 0, 0, 60, 44, "Back")
        out = web(tree=app(native), screen=[showing(ARTICLE)])
        root = out["tree"]
        assert root["children"][0] == native, "the native tree is kept as it was"
        added = root["children"][1]
        assert added["AXLabel"] == "Example"
        marked = nodes(added)
        assert [n["AXLabel"] for n in marked] == ["Example", "Title", "", "Learn more", "Search"]
        assert all(n.get("web_page") is True for n in marked)
        assert "web_page" not in native and "web_page" not in root
        assert out["stats"]["pages"] == 1
        assert out["stats"]["added"] == 5

    def test_a_links_own_text_run_is_not_a_second_link(self, web: Web):
        """Measured in Safari: Link 'Learn more' holding Link 'Learn more' with
        the same frame, and every tap on it answered ambiguous."""
        inner = {**el("Link", 160, 860, 82, 21, "Learn more"),
                 "children": [el("StaticText", 160, 860, 82, 21, "Learn more")]}
        link = {**el("Link", 160, 860, 82, 21, "Learn more"), "children": [inner]}
        heading = {**el("Heading", 24, 140, 354, 39, "Title"),
                   "children": [el("Heading", 24, 140, 295, 39, "Title")]}
        other = {**el("Link", 10, 10, 100, 20, "Home"),
                 "children": [el("Link", 10, 10, 100, 20, "Away")]}
        area = page(0, 0, 400, 800, link, heading, other)
        out = web(screen=[showing(area)])
        found = [(n["type"], n["AXLabel"]) for n in nodes(out["tree"]["children"][0])]
        assert found.count(("Link", "Learn more")) == 1
        assert ("StaticText", "Learn more") in found, "the run's own children are kept"
        assert found.count(("Heading", "Title")) == 1
        assert ("Link", "Away") in found, "a child with another label is its own element"
        assert out["stats"]["added"] == len(found)

    def test_a_page_is_added_once_and_its_points_are_not_asked_again(self, web: Web):
        out = web(screen=[showing(ARTICLE)])
        assert len(out["tree"]["children"]) == 1
        inside = [p for p in out["asked"] if 100 <= p[1] < 700]
        # The first point inside answers with the page; the rest are inside it.
        assert inside == [[50.0, 150.0]]
        # Every point outside the page is still asked: a second page may be there.
        assert len(out["asked"]) == 1 + 4 * 2

    def test_two_pages_are_both_added(self, web: Web):
        top = page(0, 0, 400, 400, el("Link", 10, 10, 50, 20, "Top"))
        bottom = page(0, 400, 400, 400, el("Link", 10, 410, 50, 20, "Bottom"))
        out = web(screen=[showing(top), showing(bottom)])
        labels = [n["AXLabel"] for n in nodes(out["tree"])]
        assert "Top" in labels and "Bottom" in labels
        assert out["stats"]["pages"] == 2

    def test_the_same_page_answering_from_two_places_is_one_page(self, web: Web):
        # A page whose frame the grid misses still answers its own points, as
        # a hit in whitespace answers the nearest element: the same area twice.
        area = page(0, 0, 10, 10, el("Link", 0, 0, 5, 5, "Only"))
        left = {**el("StaticText", 0, 0, 200, 800), "page": area}
        right = {**el("StaticText", 200, 0, 200, 800), "page": area}
        out = web(screen=[left, right])
        assert out["stats"]["pages"] == 1
        assert [n["AXLabel"] for n in nodes(out["tree"])].count("Only") == 1

    def test_native_answers_add_nothing_and_leave_the_tree_alone(self, web: Web):
        tree = app(el("Button", 0, 0, 100, 100, "Back"))
        out = web(tree=tree, screen=[el("Group", **APP)])
        assert out["tree"] == tree
        assert out["stats"] == {**out["stats"], "ran": True, "reason": "asked",
                                "pages": 0, "added": 0, "timed_out": False}
        assert out["stats"]["probes"] == 32 - 1, "every point but the Back button's"


class TestWhereItLooks:
    def test_a_point_inside_a_native_leaf_is_not_asked(self, web: Web):
        row = el("Button", 0, 100, 400, 100, "Row")
        out = web(tree=app(row), screen=[showing(ARTICLE)])
        assert not [p for p in out["asked"] if 100 <= p[1] < 200]

    def test_a_full_screen_native_leaf_does_not_hide_a_page_in_front_of_it(self, web: Web):
        # A background the size of the screen covers every point; skipping
        # them all would hide any page drawn over it.
        background = el("Image", **APP)
        out = web(tree=app(background), screen=[showing(ARTICLE)])
        assert out["stats"]["pages"] == 1

    def test_a_native_container_does_not_cover_its_area(self, web: Web):
        # A container is not what a point answers: its children are.
        holder = {**el("Group", 0, 100, 400, 300), "children": [
            el("Button", 0, 100, 400, 44, "Top row")]}
        out = web(tree=app(holder), screen=[el("Group", **APP)])
        assert [p for p in out["asked"] if 100 <= p[1] < 400] == [
            [x, y] for y in (150.0, 250.0, 350.0) for x in XS]

    def test_the_grid_spans_the_app_frame(self, web: Web):
        out = web()
        assert out["asked"] == [[x, y] for y in YS for x in XS]


class TestStoppingEarly:
    def test_the_deadline_stops_the_pass_and_says_so(self, web: Web):
        out = web(screen=[el("Group", **APP)], hit_delay_s=1.0, deadline_s=3.0)
        assert len(out["asked"]) == 3
        assert out["stats"]["timed_out"] is True

    def test_a_hit_that_answered_nothing_past_the_deadline_is_not_a_miss(self, web: Web):
        # The grid's last point, so no later point's own check can say it.
        rows = [el("Button", 0, y, 400, 100, f"row {y}") for y in range(0, 700, 100)]
        last = [el("Button", x, 700, 100, 100, f"cell {x}") for x in (0, 100, 200)]
        out = web(tree=app(*rows, *last), screen=[], hit_delay_s=1.0, deadline_s=1.0)
        assert out["asked"] == [[350.0, 750.0]]
        assert out["stats"]["timed_out"] is True

    def test_a_pass_that_finished_did_not_time_out(self, web: Web):
        out = web(screen=[], hit_delay_s=0.01, deadline_s=30.0)
        assert len(out["asked"]) == 32
        assert out["stats"]["timed_out"] is False

    def test_a_page_whose_walk_was_cut_short_is_kept_and_reported(self, web: Web):
        # The page covers every later point: without the check the pass
        # would end with no points left and report itself complete
        # (CodeRabbit on #854).
        whole = page(0, 0, 400, 800, el("Button", 20, 300, 100, 44, "Search"),
                     label="Example")
        out = web(screen=[{**showing(whole), "cut_short": True}], hit_delay_s=0.01)
        assert out["asked"] == [[50.0, 50.0]]
        assert "Search" in [n["AXLabel"] for n in nodes(out["tree"])]
        assert out["stats"]["timed_out"] is True

    def test_a_page_read_in_full_covers_its_points_even_past_the_deadline(
            self, web: Web):
        """The deadline passing after the walk finished is a late return,
        not missing work: the page covers every remaining point."""
        whole = page(0, 0, 400, 800, el("Button", 20, 300, 100, 44, "Search"))
        out = web(screen=[showing(whole)], hit_delay_s=1.0, deadline_s=1.0)
        assert out["asked"] == [[50.0, 50.0]]
        assert out["stats"]["timed_out"] is False


class TestTheAppInFront:
    """The front is asked again after the pass (CodeRabbit on #854): a page
    found while another app came to the front is not the walked app's."""

    def test_the_same_app_keeps_its_pages(self, web: Web):
        out = web(screen=[showing(ARTICLE)], same_front=True)
        assert out["stats"]["pages"] == 1
        assert "front_changed" not in out["stats"]

    @pytest.mark.parametrize("same, said", [(False, "true"), (None, "unknown")])
    def test_another_or_an_unknown_front_drops_the_pages_and_is_no_absence(
            self, web: Web, same: bool | None, said: str):
        out = web(screen=[showing(ARTICLE)], same_front=same)
        assert out["tree"] == app()
        assert out["stats"]["pages"] == 0
        assert out["stats"]["added"] == 0
        assert out["stats"]["timed_out"] is True
        assert out["stats"]["front_changed"] == said
