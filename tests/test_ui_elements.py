"""Tests for UI element parsing, search, and screen summary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.device.ui_elements import (
    find_by_identifier,
    find_by_label,
    find_by_label_contains,
    find_by_label_prefix,
    find_by_type,
    find_element,
    generate_screen_summary,
    get_center,
    get_tap_point,
    parse_elements,
)
from server.models import UIElement

FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def raw_fixture():
    """Load the idb describe-all fixture data."""
    return json.loads((FIXTURES / "idb_describe_all_output.json").read_text())


@pytest.fixture
def elements(raw_fixture):
    """Parse fixture data into UIElement models."""
    return parse_elements(raw_fixture)


# ---------------------------------------------------------------------------
# parse_elements
# ---------------------------------------------------------------------------


class TestParseElements:
    def test_count(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        assert len(elements) == 14

    def test_application_element(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        app = elements[0]
        assert app.type == "Application"
        assert app.label == "Springboard"
        assert app.identifier is None
        assert app.role == "AXApplication"
        assert app.frame == {"x": 0, "y": 0, "width": 393, "height": 852}

    def test_button_element(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        maps = elements[1]
        assert maps.type == "Button"
        assert maps.label == "Maps"
        assert maps.identifier == "Maps"
        assert maps.role == "AXButton"
        assert maps.help == "Double tap to open"
        assert maps.enabled is True

    def test_slider_element(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        slider = elements[12]
        assert slider.type == "Slider"
        assert slider.label == "Search"
        assert slider.value == "Page 1 of 2"
        assert slider.identifier == "SearchSlider"

    def test_frame_parsing(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        maps = elements[1]
        assert maps.frame["x"] == 27.0
        assert maps.frame["y"] == 382.0
        assert maps.frame["width"] == 68.0
        assert maps.frame["height"] == 86.0

    def test_null_fields(self, raw_fixture):
        elements = parse_elements(raw_fixture)
        app = elements[0]
        assert app.identifier is None
        assert app.value is None
        assert app.help is None

    def test_empty_input(self):
        assert parse_elements([]) == []

    def test_minimal_element(self):
        raw = [{"type": "Button"}]
        elements = parse_elements(raw)
        assert len(elements) == 1
        assert elements[0].type == "Button"
        assert elements[0].label == ""
        assert elements[0].identifier is None
        assert elements[0].frame is None

    def test_missing_type_defaults(self):
        raw = [{"AXLabel": "something"}]
        elements = parse_elements(raw)
        assert elements[0].type == "Unknown"

    def test_non_dict_frame_becomes_none(self):
        raw = [{"type": "X", "frame": "not a dict"}]
        elements = parse_elements(raw)
        assert elements[0].frame is None


# ---------------------------------------------------------------------------
# find_by_label
# ---------------------------------------------------------------------------


class TestFindByLabel:
    def test_single_match(self, elements):
        results = find_by_label(elements, "Maps")
        assert len(results) == 1
        assert results[0].label == "Maps"

    def test_multiple_matches(self, elements):
        results = find_by_label(elements, "Calendar")
        assert len(results) == 2
        assert all(r.label == "Calendar" for r in results)

    def test_case_insensitive(self, elements):
        results = find_by_label(elements, "maps")
        assert len(results) == 1
        assert results[0].label == "Maps"

    def test_no_match(self, elements):
        results = find_by_label(elements, "Nonexistent")
        assert results == []

    def test_no_substring_match(self, elements):
        """'Search' should NOT match element with label 'SearchSlider' — but
        in our fixture, the Slider's label is 'Search', so search for a
        partial to confirm no substring matching occurs."""
        results = find_by_label(elements, "Sear")
        assert results == []


# ---------------------------------------------------------------------------
# find_by_label_contains
# ---------------------------------------------------------------------------


class TestFindByLabelContains:
    def test_substring_match(self, elements):
        results = find_by_label_contains(elements, "Map")
        assert any(r.label == "Maps" for r in results)

    def test_case_insensitive(self, elements):
        results = find_by_label_contains(elements, "map")
        assert any(r.label == "Maps" for r in results)

    def test_no_match(self, elements):
        results = find_by_label_contains(elements, "Nonexistent")
        assert results == []

    def test_matches_middle_of_label(self, elements):
        results = find_by_label_contains(elements, "alendar")
        assert len(results) == 2


# ---------------------------------------------------------------------------
# find_by_label_prefix
# ---------------------------------------------------------------------------


class TestFindByLabelPrefix:
    def test_prefix_match(self, elements):
        results = find_by_label_prefix(elements, "Map")
        assert any(r.label == "Maps" for r in results)

    def test_case_insensitive(self, elements):
        results = find_by_label_prefix(elements, "map")
        assert any(r.label == "Maps" for r in results)

    def test_no_match(self, elements):
        results = find_by_label_prefix(elements, "Nonexistent")
        assert results == []

    def test_does_not_match_middle(self, elements):
        results = find_by_label_prefix(elements, "alendar")
        assert results == []


# ---------------------------------------------------------------------------
# find_element with label_contains / label_prefix
# ---------------------------------------------------------------------------


class TestFindElementLabelModes:
    def test_exact_label(self, elements):
        results = find_element(elements, label="Maps")
        assert len(results) == 1

    def test_label_contains(self, elements):
        results = find_element(elements, label_contains="Map")
        assert any(r.label == "Maps" for r in results)

    def test_label_prefix(self, elements):
        results = find_element(elements, label_prefix="Map")
        assert any(r.label == "Maps" for r in results)

    def test_label_contains_with_type_filter(self, elements):
        results = find_element(
            elements,
            label_contains="Calendar",
            element_type="Button",
        )
        assert all(r.type == "Button" for r in results)

    def test_label_prefix_with_type_filter(self, elements):
        results = find_element(
            elements,
            label_prefix="Cal",
            element_type="Button",
        )
        assert all(r.type == "Button" for r in results)


# ---------------------------------------------------------------------------
# find_by_identifier
# ---------------------------------------------------------------------------


class TestFindByIdentifier:
    def test_exact_match(self, elements):
        results = find_by_identifier(elements, "Maps")
        assert len(results) == 1
        assert results[0].identifier == "Maps"

    def test_case_sensitive(self, elements):
        results = find_by_identifier(elements, "maps")
        assert results == []

    def test_no_match(self, elements):
        results = find_by_identifier(elements, "DoesNotExist")
        assert results == []

    def test_distinguishes_calendar_variants(self, elements):
        r1 = find_by_identifier(elements, "Calendar-1")
        r2 = find_by_identifier(elements, "Calendar-2")
        assert len(r1) == 1
        assert len(r2) == 1
        assert r1[0].identifier != r2[0].identifier


# ---------------------------------------------------------------------------
# find_by_type
# ---------------------------------------------------------------------------


class TestFindByType:
    def test_buttons(self, elements):
        results = find_by_type(elements, "Button")
        assert len(results) == 11  # 11 buttons in fixture

    def test_case_insensitive(self, elements):
        results = find_by_type(elements, "button")
        assert len(results) == 11

    def test_slider(self, elements):
        results = find_by_type(elements, "Slider")
        assert len(results) == 1
        assert results[0].label == "Search"

    def test_no_match(self, elements):
        results = find_by_type(elements, "TextField")
        assert results == []


# ---------------------------------------------------------------------------
# get_center
# ---------------------------------------------------------------------------


class TestGetCenter:
    def test_center_calculation(self):
        el = UIElement(type="Button", frame={"x": 100, "y": 200, "width": 50, "height": 30})
        cx, cy = get_center(el)
        assert cx == 125.0
        assert cy == 215.0

    def test_center_from_fixture(self, elements):
        maps = elements[1]
        cx, cy = get_center(maps)
        assert cx == 61.0  # 27 + 68/2
        assert cy == 425.0  # 382 + 86/2

    def test_no_frame_raises(self):
        el = UIElement(type="Button", label="NoFrame")
        with pytest.raises(ValueError, match="has no frame"):
            get_center(el)

    def test_zero_size_element(self):
        el = UIElement(type="Button", frame={"x": 50, "y": 50, "width": 0, "height": 0})
        cx, cy = get_center(el)
        assert cx == 50.0
        assert cy == 50.0


# ---------------------------------------------------------------------------
# get_tap_point
# ---------------------------------------------------------------------------


class TestGetTapPoint:
    def test_regular_element_uses_center(self):
        el = UIElement(type="Button", frame={"x": 100, "y": 200, "width": 50, "height": 30})
        x, y = get_tap_point(el)
        assert x == 125.0
        assert y == 215.0

    def test_checkbox_taps_right_side(self):
        """CheckBox elements (iOS toggles) should tap the right side where the switch knob is."""
        el = UIElement(
            type="CheckBox",
            role_description="switch",
            frame={"x": 16, "y": 151, "width": 370, "height": 52},
        )
        x, y = get_tap_point(el)
        # 85% of width: 16 + 370 * 0.85 = 330.5
        assert x == 330.5
        # Vertical center: 151 + 52 / 2 = 177
        assert y == 177.0

    def test_switch_type_taps_right_side(self):
        el = UIElement(
            type="Switch",
            frame={"x": 0, "y": 0, "width": 200, "height": 40},
        )
        x, y = get_tap_point(el)
        assert x == 170.0  # 0 + 200 * 0.85
        assert y == 20.0

    def test_role_description_switch_taps_right_side(self):
        """Even if type isn't CheckBox, role_description='switch' should trigger right-side tap."""
        el = UIElement(
            type="Other",
            role_description="switch",
            frame={"x": 10, "y": 100, "width": 300, "height": 50},
        )
        x, y = get_tap_point(el)
        assert x == 265.0  # 10 + 300 * 0.85
        assert y == 125.0

    def test_no_frame_raises(self):
        el = UIElement(type="CheckBox", label="NoFrame")
        with pytest.raises(ValueError, match="has no frame"):
            get_tap_point(el)


# ---------------------------------------------------------------------------
# generate_screen_summary
# ---------------------------------------------------------------------------


class TestGenerateScreenSummary:
    def test_summary_structure(self, elements):
        result = generate_screen_summary(elements)
        assert "summary" in result
        assert "element_count" in result
        assert "element_types" in result
        assert "interactive_elements" in result

    def test_element_count(self, elements):
        result = generate_screen_summary(elements)
        assert result["element_count"] == 14

    def test_element_types(self, elements):
        result = generate_screen_summary(elements)
        types = result["element_types"]
        assert types["Button"] == 11
        assert types["Slider"] == 1
        assert types["Application"] == 1
        assert types["StaticText"] == 1

    def test_interactive_elements(self, elements):
        result = generate_screen_summary(elements)
        interactive = result["interactive_elements"]
        # 11 buttons + 1 slider = 12 interactive elements
        assert len(interactive) == 12
        labels = [e["label"] for e in interactive]
        assert "Maps" in labels
        assert "Settings" in labels
        assert "Search" in labels

    def test_summary_text_mentions_app(self, elements):
        result = generate_screen_summary(elements)
        assert "Springboard" in result["summary"]

    def test_summary_text_mentions_buttons(self, elements):
        result = generate_screen_summary(elements)
        assert "button" in result["summary"].lower()

    def test_interactive_elements_include_values(self, elements):
        result = generate_screen_summary(elements)
        slider = [e for e in result["interactive_elements"] if e["type"] == "Slider"]
        assert len(slider) == 1
        assert slider[0]["value"] == "Page 1 of 2"

    def test_empty_elements(self):
        result = generate_screen_summary([])
        assert result["element_count"] == 0
        assert result["element_types"] == {}
        assert result["interactive_elements"] == []
        assert "Screen" in result["summary"]


class TestCombinedSelectors:
    """Naming a label and an identifier must mean both, not just the label.

    It used to mean just the label, silently: a caller naming both to
    disambiguate two same-labelled fields got the first of them regardless, and
    tap_element passes both.
    """

    def _field(self, label, identifier, type_="TextField"):
        return UIElement(type=type_, label=label, identifier=identifier,
                         frame={"x": 0, "y": 0, "width": 10, "height": 10})

    def test_identifier_narrows_a_label_match(self):
        fields = [self._field("Email", "field.a"), self._field("Email", "field.b")]
        got = find_element(fields, label="Email", identifier="field.b")
        assert [e.identifier for e in got] == ["field.b"]

    def test_selectors_that_disagree_match_nothing(self):
        fields = [self._field("Email", "field.a")]
        assert find_element(fields, label="Email", identifier="field.z") == []

    def test_identifier_still_works_alone(self):
        fields = [self._field("Email", "field.a"), self._field("Name", "field.b")]
        got = find_element(fields, identifier="field.b")
        assert [e.label for e in got] == ["Name"]

    def test_label_still_works_alone(self):
        fields = [self._field("Email", "field.a"), self._field("Name", "field.b")]
        got = find_element(fields, label="Email")
        assert [e.identifier for e in got] == ["field.a"]

    def test_identifier_narrows_a_substring_match_too(self):
        fields = [self._field("Email address", "field.a"),
                  self._field("Email address", "field.b")]
        got = find_element(fields, label_contains="Email", identifier="field.b")
        assert [e.identifier for e in got] == ["field.b"]

    def test_all_three_selectors_must_agree(self):
        fields = [self._field("Email", "field.a", "TextField"),
                  self._field("Email", "field.a", "Button")]
        got = find_element(fields, label="Email", identifier="field.a",
                           element_type="Button")
        assert [e.type for e in got] == ["Button"]


class TestTheSummaryProseQuotesLabels:
    """The prose joins labels with commas, and a label can hold one: iOS gives
    a Settings row and its value as one label, "iOS Version, 27.2". Bare, it
    read as two labels, and a check written from it as `iOS Version` missed."""

    def _row(self, label, value=None, type="Button"):
        return UIElement(type=type, label=label, value=value,
                         frame={"x": 0, "y": 0, "width": 100, "height": 44})

    def test_a_label_with_a_comma_reads_as_one(self):
        summary = generate_screen_summary(
            [self._row("General"), self._row("iOS Version, 27.2")])["summary"]
        assert 'Interactive elements: "General", "iOS Version, 27.2".' in summary

    def test_a_quote_inside_a_label_is_escaped(self):
        summary = generate_screen_summary([self._row('Say "hi"')])["summary"]
        assert '"Say \\"hi\\""' in summary

    def test_values_are_quoted_and_an_unlabelled_one_keeps_its_type(self):
        summary = generate_screen_summary([
            self._row("Search", value="it's, here", type="TextField"),
            self._row("", value="50%", type="Slider"),
        ])["summary"]
        assert 'Values: "Search": "it\'s, here", Slider: "50%".' in summary

    def test_the_structured_labels_are_unchanged(self):
        result = generate_screen_summary([self._row("iOS Version, 27.2")])
        assert result["interactive_elements"][0]["label"] == "iOS Version, 27.2"
