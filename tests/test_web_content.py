"""Placing Web Inspector page geometry onto the screen.

The failure this module has to prevent is silent: a wrong offset still produces
well-formed elements with plausible frames, and the only symptom is taps landing
on the wrong pixels. So most of what follows is about refusing a correspondence
rather than finding one.

An earlier design searched for any DOM text matching any probe hit. It is gone,
and one of these tests records why: on joinmastodon.org a logo whose aria-label
is "Mastodon" matched the body paragraph "Mastodon is not a single website...",
and the search anchored the page 215pt from where it sat -- confidently, with no
error anywhere. Hypothesising an origin and confirming one predicted element
cannot make that mistake, because it asks "is this the element I expected here"
instead of "which element is this".
"""

from __future__ import annotations

import asyncio
import time

import pytest

from server.device.web.web_content import (
    Anchor,
    _texts_correspond,
    anchor_verification_targets,
    candidate_anchors,
    collect_web_content,
    confirm_anchor,
    normalise,
    project,
    to_screen,
)
from server.models import WebContentAnchor, WebContentHint

SCREEN = {"x": 0, "y": 0, "width": 402, "height": 874}


def dom(text, x, y, w=100, h=20, **kw):
    return {"text": text, "x": x, "y": y, "width": w, "height": h, **kw}


def native_el(type_, label, x, y, w, h):
    return {"type": type_, "AXLabel": label,
            "frame": {"x": x, "y": y, "width": w, "height": h}}


def page(elements, vw=402, vh=746):
    return {"viewport": {"width": vw, "height": vh}, "scroll": {"x": 0, "y": 0},
            "elements": elements}


class FakeInspector:
    def __init__(self, apps, listing=None, contents=None):
        self.apps, self.listing, self.contents = apps, listing or [], contents or {}

    async def connected_applications(self):
        return self.apps

    async def pages(self, application_id):
        return self.listing

    async def page_contents(self, application_id, page_id):
        return self.contents.get(page_id)


class FakeScreen:
    """Elements answer hit-tests; whitespace answers with the nearest element,
    which is what the real AXPTranslator does and why containment is checked."""

    def __init__(self, elements):
        self.elements, self.probes = elements, []

    async def describe_point(self, udid, x, y):
        self.probes.append((x, y))
        for element in self.elements:
            f = element["frame"]
            if f["x"] <= x <= f["x"] + f["width"] and f["y"] <= y <= f["y"] + f["height"]:
                return element
        return self.elements[0] if self.elements else None


# ------------------------------------------------------------ correspondence

def test_an_exact_label_identifies_a_node():
    assert _texts_correspond("Servers", "Servers")


def test_a_truncated_label_identifies_a_node_by_prefix():
    """Accessibility clips long labels; the prefix still names the element."""
    assert _texts_correspond(
        "Mastodon is not a single website. ",
        "Mastodon is not a single website. To use it, you need an account",
    )


def test_a_short_prefix_identifies_nothing():
    """The measured failure: a logo's aria-label prefixes a body paragraph."""
    assert not _texts_correspond(
        "Mastodon", "Mastodon is not a single website. To use it")


def test_a_substring_that_is_not_a_prefix_is_refused():
    assert not _texts_correspond(
        "single website. To use", "Mastodon is not a single website. To use it")


def test_empty_text_never_corresponds():
    assert not _texts_correspond("", "Servers")
    assert not _texts_correspond("Servers", "")


# ------------------------------------------------------------ candidate origins

def test_candidate_origins_include_bottom_anchored_and_below_chrome():
    native = [native_el("Application", "App", 0, 0, 402, 874),
              native_el("Group", "", 0, 72, 402, 56)]
    ys = [a.dy for a in candidate_anchors(native, page([]), SCREEN)]
    assert 128 in ys       # 874 - 746, a view running to the foot of the screen
    assert 0 in ys


def test_the_host_view_is_not_mistaken_for_top_chrome():
    """A full-screen container's bottom edge is the bottom of the screen, which
    would put the page origin below everything and confirm nothing."""
    native = [native_el("Application", "App", 0, 0, 402, 874),
              native_el("Group", "", 0, 0, 402, 860)]
    assert 860 not in [a.dy for a in candidate_anchors(native, page([]), SCREEN)]


def test_a_narrower_viewport_offers_a_centred_origin():
    anchors = candidate_anchors([], page([], vw=354, vh=199), SCREEN)
    assert any(a.dx == (402 - 354) / 2 for a in anchors)
    assert any(a.dx == 0 for a in anchors)


def test_verification_targets_are_the_largest_text_elements():
    contents = page([
        dom("small", 0, 0, 10, 10), dom("huge", 0, 20, 300, 200),
        dom("", 0, 300, 400, 400), dom("medium", 0, 40, 100, 50),
    ])
    assert [t["text"] for t in anchor_verification_targets(contents)] == [
        "huge", "medium", "small",
    ]


# ------------------------------------------------------------ confirming

async def test_a_confirmed_hypothesis_yields_the_observed_offset_not_the_guess():
    """The hypothesis only has to land inside the element; the frame that comes
    back is what fixes the offset exactly."""
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    anchor, probes = await confirm_anchor(
        "SIM", screen.describe_point, page([dom("Servers", 24, 170, 144, 53)]),
        [Anchor(dx=0, dy=128)], native_screen=SCREEN,
    )
    assert anchor is not None
    assert (anchor.dx, anchor.dy) == (0.0, 126.0), "refined from the hit, not the 128 guess"
    assert probes == 1


async def test_a_hypothesis_landing_in_whitespace_is_rejected():
    """The nearest-element answer looks like a hit and must not be treated as one."""
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    anchor, _ = await confirm_anchor(
        "SIM", screen.describe_point, page([dom("Servers", 24, 170, 144, 53)]),
        [Anchor(dx=0, dy=600)], native_screen=SCREEN,
    )
    assert anchor is None


async def test_a_different_element_sitting_at_the_predicted_point_is_rejected():
    """The live failure, reconstructed: the prediction lands squarely inside a
    logo link whose label prefixes the paragraph's text. Containment alone would
    accept it; only the prefix-length rule refuses."""
    logo = native_el("Link", "Mastodon", 24, 154, 300, 120)
    screen = FakeScreen([logo])
    paragraph = dom("Mastodon is not a single website. To use it", 24, 240, 350, 148)
    # Chosen so the predicted centre falls inside the logo's frame.
    anchor, probes = await confirm_anchor(
        "SIM", screen.describe_point, page([paragraph]),
        [Anchor(dx=0, dy=-131)], native_screen=SCREEN,
    )
    assert probes == 1, "the point must actually have been probed"
    assert anchor is None


async def test_predictions_off_the_screen_cost_no_probe():
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    _, probes = await confirm_anchor(
        "SIM", screen.describe_point, page([dom("Servers", 24, 170, 144, 53)]),
        [Anchor(dx=0, dy=5000)], native_screen=SCREEN,
    )
    assert probes == 0


async def test_predictions_beside_the_screen_cost_no_probe():
    """A centred-origin hypothesis for a wide element can put the predicted
    point past the right edge; probing there would query the wrong app."""
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    _, probes = await confirm_anchor(
        "SIM", screen.describe_point, page([dom("Servers", 24, 170, 144, 53)]),
        [Anchor(dx=4000, dy=126)], native_screen=SCREEN,
    )
    assert probes == 0


async def test_confirmation_respects_its_probe_budget():
    screen = FakeScreen([native_el("Other", "nothing matches", 0, 0, 402, 874)])
    contents = page([dom(f"t{i}", 0, i * 30, 100, 20) for i in range(6)])
    _, probes = await confirm_anchor(
        "SIM", screen.describe_point, contents,
        [Anchor(dx=0, dy=d) for d in range(0, 400, 20)],
        native_screen=SCREEN, max_probes=3,
    )
    assert probes == 3


# ------------------------------------------------------------ projecting

def test_projection_places_the_page_on_screen():
    assert to_screen(dom("x", 24, 170, 354, 50), Anchor(dx=0, dy=126)) == {
        "x": 24, "y": 296, "width": 354, "height": 50}


def test_projection_honours_scale():
    assert to_screen(dom("x", 10, 10, 100, 20), Anchor(dx=5, dy=5, scale=2.0)) == {
        "x": 25, "y": 25, "width": 200, "height": 40}


def test_zero_area_elements_are_dropped():
    contents = page([dom("real", 0, 0), dom("collapsed", 0, 0, 0, 0)])
    assert [e["AXLabel"] for e in project(contents, Anchor(0, 0))] == ["real"]


def test_projected_elements_carry_their_provenance_and_dom_identity():
    contents = page([dom("Sign up", 10, 20, tag="button", id="cta", role=None)])
    element = project(contents, Anchor(dx=0, dy=100), page_id=3)[0]
    assert element["source"] == "web-inspector"
    assert element["dom_id"] == "cta"        # what the tree walk can never supply
    assert element["page_id"] == 3
    assert element["frame"]["y"] == 120


def test_dom_tags_map_onto_the_accessibility_vocabulary():
    """tap_element takes an element_type, so a web button must answer to the
    same name a native one does."""
    contents = page([
        dom("a", 0, 0, tag="button"), dom("b", 0, 20, tag="a"),
        dom("c", 0, 40, tag="h1"), dom("d", 0, 60, tag="input"),
        dom("e", 0, 80, tag="p"), dom("f", 0, 100, tag="div", role="button"),
    ])
    assert [e["type"] for e in project(contents, Anchor(0, 0))] == [
        "Button", "Link", "Heading", "TextField", "StaticText", "Button",
    ]


def test_labels_are_whitespace_normalised_to_match_accessibility():
    assert normalise("  Mastodon is\n  not one   site ") == "Mastodon is not one site"
    assert project(page([dom("Two\n\n  lines", 0, 0)]), Anchor(0, 0))[0]["AXLabel"] == "Two lines"


# ------------------------------------------------------------ collection

APP = {"application_id": "PID:1", "bundle_id": "com.example.app", "name": "Example"}


async def test_an_offscreen_page_cannot_starve_a_visible_one():
    """The live regression: an embedded video player elsewhere in the app spent
    the entire probe budget, so the page actually on screen was never tried."""
    inspector = FakeInspector(
        [APP],
        [{"page_id": 1, "title": "Video", "url": "https://v"},
         {"page_id": 3, "title": "Servers", "url": "https://s"}],
        {1: page([dom(f"hidden{i}", 0, i * 40, 300, 30) for i in range(5)], vw=354, vh=199),
         3: page([dom("Servers", 24, 170, 144, 53)])},
    )
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
    )
    assert result["anchored"] is True
    assert [e["AXLabel"] for e in result["elements"]] == ["Servers"]


async def test_a_page_whose_title_matches_native_chrome_is_probed_first():
    """A nav title bound to the page <title> identifies the frontmost page for
    free, so the visible page should confirm on the very first probe."""
    inspector = FakeInspector(
        [APP],
        [{"page_id": 1, "title": "Video", "url": "https://v"},
         {"page_id": 3, "title": "Servers - Mastodon", "url": "https://s"}],
        {1: page([dom("hidden", 0, 0, 300, 30)]),
         3: page([dom("Servers", 24, 170, 144, 53)])},
    )
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874),
         native_el("Heading", "Servers - Mastodon", 123, 90, 156, 20)],
    )
    assert result["anchored"] is True
    # The very first probe is the prediction for the titled page's heading.
    # Other pages are still tried afterwards -- two web views can be on screen
    # at once -- so the total probe count does not show the ordering; this does.
    assert screen.probes[0] == (96.0, 324.5)
    assert [e["AXLabel"] for e in result["elements"]] == ["Servers"]


async def test_an_app_that_never_connected_says_why():
    result = await collect_web_content(
        "SIM", "com.example.app", FakeScreen([]).describe_point, FakeInspector([]), [])
    assert result["anchored"] is False
    assert "isInspectable" in result["reason"]


async def test_a_connected_app_with_no_inspectable_pages_says_why():
    result = await collect_web_content(
        "SIM", "com.example.app", FakeScreen([]).describe_point,
        FakeInspector([APP], []), [])
    assert "per WKWebView instance" in result["reason"]


async def test_pages_that_cannot_be_located_are_reported_not_guessed():
    """Elements with no anchor have no screen position. Emitting them at a
    guessed origin would put taps on arbitrary pixels."""
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "T", "url": "u"}],
        {1: page([dom("nowhere on screen", 0, 0, 300, 30)])})
    screen = FakeScreen([native_el("Other", "unrelated", 0, 0, 402, 874)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)])
    assert result["anchored"] is False
    assert result["elements"] == []
    assert "position on screen is unknown" in result["reason"]


# ------------------------------------------------- which simulator answered

async def test_content_from_another_simulator_is_refused():
    """The webinspectord socket carries no UDID, so a connection can belong to a
    different booted simulator. Returning its page as this device's would be
    wrong in a way no caller could detect."""
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "T", "url": "u"}],
        {1: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])

    async def attribute(_application_id):
        return "SOME-OTHER-SIM"

    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        attribute_udid=attribute,
    )
    assert result["device_mismatch"] is True
    assert result["elements"] == []
    assert "SOME-OTHER-SIM" in result["reason"]


async def test_an_unattributable_connection_is_refused_when_it_matters():
    """With several simulators booted, "could not tell" has to fail closed."""
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "T", "url": "u"}],
        {1: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])

    async def unknown(_application_id):
        return None

    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        attribute_udid=unknown, require_device_match=True,
    )
    assert result["device_mismatch"] is True


async def test_an_unattributable_connection_is_allowed_when_only_one_is_booted():
    """With a single simulator there is nothing to confuse it with, and failing
    would make the tool unusable on the ordinary setup."""
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "T", "url": "u"}],
        {1: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])

    async def unknown(_application_id):
        return None

    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        attribute_udid=unknown, require_device_match=False,
    )
    assert not result.get("device_mismatch")
    assert result["anchored"] is True


async def test_a_matching_attribution_proceeds():
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "T", "url": "u"}],
        {1: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])

    async def attribute(_application_id):
        return "SIM"

    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        attribute_udid=attribute, require_device_match=True,
    )
    assert result["device_verified"] is True
    assert [e["AXLabel"] for e in result["elements"]] == ["Servers"]


# ------------------------------------------------- sweeping for an origin

async def test_a_swept_origin_needs_two_probes_to_agree():
    """One match is not evidence. A page and a native screen can share a string
    by coincidence, and the offset derived from that pairing is arbitrary --
    which is how the deleted search-based design put a page 215pt out."""
    contents = page([dom("Shared", 0, 100, 402, 40), dom("Unique", 0, 300, 402, 40)])
    # Full-width so the sweep actually lands inside it; only this one element
    # can ever match, because nothing else on screen shares any DOM text.
    screen = FakeScreen([native_el("StaticText", "Shared", 0, 206, 402, 40)])
    from server.device.web.web_content import anchor_by_probe
    # 14 probes so a sweep row (y=233) genuinely lands inside the element --
    # with a coarser budget none of them do, and the test would pass because
    # nothing matched rather than because one match was refused.
    anchor, probes = await anchor_by_probe(
        "SIM", screen.describe_point, contents, SCREEN, max_probes=14)
    assert anchor is None, "a lone match must not decide the offset"
    assert probes == 14


async def test_two_agreeing_probes_fix_the_origin():
    contents = page([dom("Alpha", 0, 100, 402, 40), dom("Beta", 0, 300, 402, 40)])
    screen = FakeScreen([
        native_el("StaticText", "Alpha", 0, 206, 402, 40),
        native_el("StaticText", "Beta", 0, 406, 402, 40),
    ])
    from server.device.web.web_content import anchor_by_probe
    anchor, _ = await anchor_by_probe(
        "SIM", screen.describe_point, contents, SCREEN, max_probes=14)
    assert anchor is not None
    assert anchor.dy == 106.0 and anchor.matched >= 2


async def test_sweeping_matches_exactly_never_by_containment():
    """The measured failure that killed the earlier design: a short label that
    is a prefix of a longer one is not the same element."""
    contents = page([dom("Mastodon is not a single website", 0, 100, 402, 40),
                     dom("Other text entirely", 0, 300, 402, 40)])
    screen = FakeScreen([native_el("Link", "Mastodon", 0, 206, 402, 40)])
    from server.device.web.web_content import anchor_by_probe
    anchor, _ = await anchor_by_probe(
        "SIM", screen.describe_point, contents, SCREEN, max_probes=8)
    assert anchor is None


async def test_two_samples_of_one_element_are_not_two_agreeing_probes():
    """A tall element can swallow two sweep rows and hand back the same offset
    twice. Counting that as corroboration is counting one piece of evidence
    twice, which is precisely what the agreement rule is for."""
    contents = page([dom("Tall block", 0, 100, 402, 300)])
    screen = FakeScreen([native_el("StaticText", "Tall block", 0, 206, 402, 300)])
    from server.device.web.web_content import anchor_by_probe
    anchor, _ = await anchor_by_probe(
        "SIM", screen.describe_point, contents, SCREEN, max_probes=14)
    assert anchor is None, "one element sampled repeatedly is still one element"


async def test_the_sweep_cannot_exceed_the_remaining_budget():
    """A page that is not on screen must not sweep away the budget."""
    inspector = FakeInspector(
        [APP], [{"page_id": 1, "title": "A", "url": "u"}, {"page_id": 2, "title": "B", "url": "u"}],
        {1: page([dom(f"x{i}", 0, i * 40, 402, 30) for i in range(4)]),
         2: page([dom(f"y{i}", 0, i * 40, 402, 30) for i in range(4)])})
    screen = FakeScreen([native_el("Other", "matches nothing", 0, 0, 402, 874)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)], max_probes=9)
    assert result["anchored"] is False
    assert result["probes"] <= 9, f"spent {result['probes']} of a 9 probe budget"


async def test_every_page_gets_a_cheap_pass_before_any_page_sweeps():
    """Otherwise the first page listed sweeps away the budget and a later page
    that geometry would have located instantly is never tried."""
    inspector = FakeInspector(
        [APP],
        [{"page_id": 1, "title": "Offscreen", "url": "u"},
         {"page_id": 2, "title": "Visible", "url": "u"}],
        {1: page([dom(f"hidden{i}", 0, i * 40, 402, 30) for i in range(4)]),
         2: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)])
    assert result["anchored"] is True
    assert [e["AXLabel"] for e in result["elements"]] == ["Servers"]


# ------------------------------------------------- recorded origins

def hint(url, origin, **kw):
    return WebContentHint(url=url, anchor=WebContentAnchor(origin=origin), **kw)


async def test_a_recorded_origin_is_confirmed_in_one_probe():
    """Measured: an SFSafariViewController page cost a 17-probe sweep to locate
    and one probe once its origin had been written down."""
    inspector = FakeInspector(
        [APP], [{"page_id": 3, "title": "T", "url": "https://example.test/settings"}],
        {3: page([dom("GoToSocial Settings", 35, 147, 233, 34)])})
    screen = FakeScreen([native_el("Heading", "GoToSocial Settings", 35, 253, 233, 34)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        hints=[hint("https://example.test/settings", [0, 106])])
    assert result["anchored"] is True
    assert result["probes"] == 1
    assert result["anchors"][0]["strategy"] == "hint"
    assert result["anchors"][0]["origin"] == [0.0, 106.0]


async def test_a_recorded_origin_that_no_longer_holds_is_discarded():
    """Devices, iOS versions and text sizes move it. A stale hint must cost a
    probe, not a wrong tap."""
    inspector = FakeInspector(
        [APP], [{"page_id": 3, "title": "T", "url": "https://example.test/settings"}],
        {3: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        hints=[hint("https://example.test/settings", [0, 600])])
    assert result["anchored"] is True, "a bad hint must not prevent locating the page"
    assert result["anchors"][0]["strategy"] != "hint"
    assert result["anchors"][0]["origin"] == [0.0, 126.0]


async def test_a_hint_for_another_page_is_not_applied():
    inspector = FakeInspector(
        [APP], [{"page_id": 3, "title": "T", "url": "https://example.test/settings"}],
        {3: page([dom("Servers", 24, 170, 144, 53)])})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)],
        hints=[hint("https://elsewhere.test/other", [0, 106])])
    assert result["anchors"][0]["strategy"] == "geometry"


async def test_what_is_emitted_is_what_should_be_written_down():
    """The response has to carry everything the knowledge base block needs, or
    a discovery cannot be recorded without measuring it again by hand."""
    inspector = FakeInspector(
        [APP], [{"page_id": 3, "title": "T", "url": "https://example.test/s"}],
        # 874 - 748 = 126, the offset the heading actually sits at, so the
        # bottom-anchored candidate is the one that confirms.
        {3: page([dom("Servers", 24, 170, 144, 53)], vw=402, vh=748)})
    screen = FakeScreen([native_el("Heading", "Servers", 24, 296, 144, 53)])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)])
    recorded = result["anchors"][0]
    assert recorded["url"] == "https://example.test/s"
    assert recorded["origin"] == [0.0, 126.0]
    assert recorded["viewport"] == [402, 748]
    assert recorded["strategy"] in ("geometry", "sweep", "hint")


async def test_a_second_page_is_still_swept_after_the_first_is_located():
    """Two web views can be on screen together -- a page and an embedded player.
    One being found cheaply is no reason to leave the other unreachable."""
    inspector = FakeInspector(
        [APP],
        [{"page_id": 1, "title": "Cheap", "url": "https://a.test/"},
         {"page_id": 2, "title": "Needs sweeping", "url": "https://b.test/"}],
        # Page 1 sits where geometry predicts; page 2 does not, so only a sweep
        # can place it.
        {1: page([dom("Alpha", 0, 100, 402, 40)], vw=402, vh=748),
         # Placed so two sweep rows (y=350, y=525) land inside them; both sit
         # at the same +280 offset, which is what the two-distinct-hits rule
         # needs before it will believe a swept origin.
         2: page([dom("Beta", 0, 60, 402, 40), dom("Gamma", 0, 220, 402, 40)])})
    screen = FakeScreen([
        native_el("StaticText", "Alpha", 0, 226, 402, 40),
        native_el("StaticText", "Beta", 0, 340, 402, 40),
        native_el("StaticText", "Gamma", 0, 500, 402, 40),
    ])
    result = await collect_web_content(
        "SIM", "com.example.app", screen.describe_point, inspector,
        [native_el("Application", "App", 0, 0, 402, 874)])
    located = {a["page_id"] for a in result["anchors"]}
    assert located == {1, 2}, f"only located {located}"
    assert {a["strategy"] for a in result["anchors"]} == {"geometry", "sweep"}


# ------------------------------------------------- probed elements

def test_probed_hits_arrive_looking_like_projected_ones():
    """A caller should not have to know which route found an element."""
    from server.device.web.web_content import from_probe
    elements = from_probe([
        {"type": "Button", "AXLabel": "Sign in",
         "frame": {"x": 16, "y": 503, "width": 370, "height": 39}},
        {"type": "StaticText", "AXLabel": "Email",
         "frame": {"x": 19, "y": 319, "width": 42, "height": 24}},
    ])
    assert [e["type"] for e in elements] == ["Button", "StaticText"]
    assert [e["interactive"] for e in elements] == [True, False]
    assert {e["source"] for e in elements} == {"web-probe"}
    # No DOM behind a probe, so nothing may be invented for these.
    assert all(e["dom_id"] is None and e["tag"] is None for e in elements)


def test_a_probed_element_with_no_area_is_dropped():
    from server.device.web.web_content import from_probe
    assert from_probe([{"type": "Button", "AXLabel": "x",
                        "frame": {"x": 0, "y": 0, "width": 0, "height": 10}}]) == []


def test_a_probed_field_keeps_its_value():
    """Filling a form means checking what actually landed in the field."""
    from server.device.web.web_content import from_probe
    element = from_probe([{"type": "TextField", "AXLabel": "Email",
                           "AXValue": "someone@example.test",
                           "frame": {"x": 0, "y": 0, "width": 10, "height": 10}}])[0]
    assert element["value"] == "someone@example.test"
    assert element["interactive"] is True


def test_a_password_input_never_reports_its_value():
    """The page script reads `n.value`, which for a password input is the real
    password; projected as a plain TextField with that value, it came back from
    type_text in `value` and in a mismatch error, and stood in for the label in
    the tree. It is a SecureTextField reporting dots -- whatever the page script
    sent, so an older script cannot leak it either."""
    from server.device.web.web_content import project

    raw = {"tag": "input", "type": "password", "text": "hunter2", "value": "hunter2",
           "x": 10, "y": 10, "width": 200, "height": 40, "interactive": True}
    [element] = project({"elements": [raw]}, Anchor(dx=0, dy=0))
    assert element["type"] == "SecureTextField"
    assert element["value"] == "•" * 7
    assert "hunter2" not in repr(element)

    with_role = dict(raw, role="textbox")
    [element] = project({"elements": [with_role]}, Anchor(dx=0, dy=0))
    assert element["type"] == "SecureTextField", "an ARIA role hid the password type"

    labelled = dict(raw, text="Password (hunter2)")
    [element] = project({"elements": [labelled]}, Anchor(dx=0, dy=0))
    assert "hunter2" not in repr(element), "a label repeating the password kept it"
    assert element["AXLabel"] == "Password ()"

    plain = dict(raw, type="text", text="hello", value="hello")
    [element] = project({"elements": [plain]}, Anchor(dx=0, dy=0))
    assert element["type"] == "TextField"
    assert element["value"] == "hello"


def test_a_probed_password_field_is_secure_and_redacted():
    """The sweep reads the accessibility tree, which names a password field a
    TextField with the subrole AXSecureTextField. Taking the type alone made it
    an ordinary field, and copied AXValue straight through."""
    from server.device.web.web_content import from_probe

    frame = {"x": 0, "y": 0, "width": 10, "height": 10}
    [element] = from_probe([{"type": "TextField", "subrole": "AXSecureTextField",
                             "AXLabel": "Password", "AXValue": "hunter2", "frame": frame}])
    assert element["type"] == "SecureTextField"
    assert "hunter2" not in repr(element)
    assert element["interactive"] is True
    # What the simulator's tree actually reports, read from QuernProbe's
    # field_secure on iOS 26.5.
    [element] = from_probe([{"type": "TextField", "role": "AXTextField",
                             "role_description": "AXSecureTextField",
                             "AXValue": "hunter2", "frame": frame}])
    assert element["type"] == "SecureTextField"
    assert "hunter2" not in repr(element)
    [element] = from_probe([{"type": "TextField", "role_description": "AXSecureTextField",
                             "AXLabel": "Password hunter2", "AXValue": "hunter2",
                             "frame": frame}])
    assert "hunter2" not in repr(element), "a label repeating the password kept it"
    [element] = from_probe([{"type": "TextField", "AXValue": "hello", "frame": frame}])
    assert element["type"] == "TextField" and element["value"] == "hello"


def test_an_empty_probed_password_field_keeps_its_label():
    """Measured in Safari on iOS 26.5: an empty password field reports its
    placeholder as AXValue -- AXLabel "Password", AXValue "Password" -- and a
    filled one reports dots, even when the password is "Password". Treating
    the placeholder as the secret stripped the label to nothing, so the field
    could not be found by label, and reported eight characters in it."""
    from server.device.web.web_content import from_probe

    frame = {"x": 0, "y": 0, "width": 10, "height": 10}
    [empty] = from_probe([{"type": "TextField", "role_description": "AXSecureTextField",
                           "AXLabel": "Password", "AXValue": "Password", "frame": frame}])
    assert empty["AXLabel"] == "Password"
    assert empty["value"] == "", "the placeholder is not content"
    [filled] = from_probe([{"type": "TextField", "role_description": "AXSecureTextField",
                            "AXLabel": "Password", "AXValue": "\u2022" * 8, "frame": frame}])
    assert filled["AXLabel"] == "Password"
    assert filled["value"] == "\u2022" * 8
    # WebKit can briefly show the last character typed. That is content, not
    # a placeholder: still redacted, and still counted.
    [revealing] = from_probe([{"type": "TextField", "role_description": "AXSecureTextField",
                               "AXLabel": "Password", "AXValue": "\u2022" * 7 + "d",
                               "frame": frame}])
    assert revealing["value"] == "\u2022" * 8
    assert revealing["AXLabel"] == "Password"


def test_the_page_script_redacts_a_password_before_it_leaves_the_page():
    """The first guard is in the page: the value is dots and never the label."""
    from server.device.web.webinspector import _COLLECT_JS as source

    assert "var secret = tag === 'input'" in source
    assert "(secret ? '' : n.value)" in source
    assert "if (secret && n.value) text = text.split(n.value).join('');" in source
    assert "secret ? ('\u2022'.repeat(" in source


# ------------------------------------------------- choosing the app (#817)

SAFARI = {"application_id": "PID:10", "bundle_id": "com.apple.mobilesafari", "name": "Safari"}
SERVICES = [
    {"application_id": "PID:11", "bundle_id": "com.apple.amsengagementd", "name": "amsengagementd"},
    {"application_id": "PID:12", "bundle_id": "com.apple.fitcored", "name": "fitcored"},
]
OTHER = {"application_id": "PID:13", "bundle_id": "com.example.other", "name": "Other"}


class AppsInspector:
    """Pages listed per app, as the real Inspector lists them; `shown` names
    the pages that say they are on screen, or None for an inspector that
    cannot ask (a phone's)."""

    def __init__(self, apps, listings, contents, shown=None):
        self.apps, self.listings, self.contents = apps, listings, contents
        if shown is not None:
            self.shown = shown
            self.on_screen = self._on_screen

    async def connected_applications(self):
        return self.apps

    async def pages(self, application_id):
        return self.listings.get(application_id, [])

    async def page_contents(self, application_id, page_id):
        return self.contents.get((application_id, page_id))

    async def _on_screen(self, application_id, page_id):
        return (application_id, page_id) in self.shown


def _example_page(app_id):
    return {(app_id, 1): page([dom("Example Domain", 24, 100, 300, 40)])}


async def _collect(inspector):
    screen = FakeScreen([native_el("Heading", "Example Domain", 24, 226, 300, 40)])
    return await collect_web_content(
        "SIM", None, screen.describe_point, inspector,
        [native_el("Application", "Safari", 0, 0, 402, 874)])


async def test_background_services_beside_the_app_are_not_a_choice():
    """Measured on iOS 27.2: Safari is listed with two services that have no
    pages, and every call without a bundle_id was refused as ambiguous."""
    inspector = AppsInspector(
        [SAFARI, *SERVICES],
        {"PID:10": [{"page_id": 1, "title": "Example Domain", "url": "https://example.com/"}]},
        _example_page("PID:10"))
    result = await _collect(inspector)
    assert result["bundle_id"] == "com.apple.mobilesafari"
    assert result["anchored"] is True
    assert [p["page_id"] for p in result["pages"]] == [1]


async def test_no_app_with_a_page_says_so_and_names_them():
    result = await _collect(AppsInspector([SAFARI, *SERVICES], {}, {}))
    assert result["elements"] == []
    assert "no connected app lists an inspectable page" in result["reason"]
    assert "com.apple.mobilesafari" in result["reason"]


async def test_of_two_apps_with_pages_the_one_on_screen_is_read():
    inspector = AppsInspector(
        [OTHER, SAFARI, *SERVICES],
        {"PID:13": [{"page_id": 1, "title": "Hidden", "url": "https://h/"}],
         "PID:10": [{"page_id": 1, "title": "Example Domain", "url": "https://example.com/"}]},
        _example_page("PID:10"), shown={("PID:10", 1)})
    result = await _collect(inspector)
    assert result["bundle_id"] == "com.apple.mobilesafari"
    assert result["anchored"] is True


@pytest.mark.parametrize("shown", [None, {("PID:13", 1), ("PID:10", 1)}, set()],
                         ids=["cannot-ask", "both-on-screen", "neither-on-screen"])
async def test_two_apps_with_pages_and_no_way_to_tell_is_refused(shown):
    inspector = AppsInspector(
        [OTHER, SAFARI, *SERVICES],
        {"PID:13": [{"page_id": 1, "title": "Hidden", "url": "https://h/"}],
         "PID:10": [{"page_id": 1, "title": "Example Domain", "url": "https://example.com/"}]},
        _example_page("PID:10"), shown=shown)
    result = await _collect(inspector)
    assert result["elements"] == []
    assert "pass bundle_id" in result["reason"]
    assert "com.example.other" in result["reason"] and "com.apple.mobilesafari" in result["reason"]
    assert "amsengagementd" not in result["reason"]


async def test_choosing_among_apps_spends_one_budget_not_one_per_page(monkeypatch):
    """Each page that does not answer could cost VISIBLE_S, under the
    Inspector lock; twenty of them were forty seconds (CodeRabbit on #846).
    Out of time, the caller is told to choose."""
    from server.device.web import web_content
    monkeypatch.setattr(web_content, "CHOOSE_S", 0.2)
    asked = []

    async def hangs(application_id, page_id):
        asked.append((application_id, page_id))
        await asyncio.sleep(10)
        return False

    inspector = AppsInspector(
        [OTHER, SAFARI, *SERVICES],
        {"PID:13": [{"page_id": n, "title": "Hidden", "url": "https://h/"} for n in range(20)],
         "PID:10": [{"page_id": 1, "title": "Example Domain", "url": "https://example.com/"}]},
        _example_page("PID:10"), shown=set())
    inspector.on_screen = hangs
    started = time.monotonic()
    result = await _collect(inspector)
    assert time.monotonic() - started < 2
    assert len(asked) == 1
    assert result["elements"] == []
    assert "pass bundle_id" in result["reason"]
