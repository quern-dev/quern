"""What on a screen read is the system's, not the app's (#815).

Shapes from the live checks: an iOS 27.2 simulator's SpringBoard (a location
alert over Maps, a widget alert, the home screen) as sim-bridge reads it, and
a moto x4's (Android 9) camera permission prompt and navigation bar.
"""

from __future__ import annotations

from server.device import system_ui
from server.device.a11y_check import check
from server.models import UIElement
from tests.test_a11y_check import droid, ios, summarize


def root(label=" ", springboard=None, bundle=None):
    attrs = None
    if springboard is not None:
        attrs = {"front_is_springboard": "true" if springboard else "false", "front_pid": "5383"}
        if bundle:
            attrs["front_bundle_id"] = bundle
    return UIElement(type="Application", label=label, extra_attrs=attrs,
                     frame={"x": 0, "y": 0, "width": 402, "height": 874})


def location_alert():
    """Maps' first launch: the read holds the alert alone, under SpringBoard."""
    return [root(springboard=True, bundle="com.apple.springboard"),
            ios("StaticText", "Allow “Maps” to use your location?", 71, 290, 260, 42),
            ios("StaticText", "Your location is used to show your position", 71, 339, 260, 98),
            ios("Button", "Allow Once", 57, 458, 288, 48),
            ios("Button", "Allow While Using App", 57, 514, 288, 48),
            ios("Button", "Don’t Allow", 57, 570, 288, 48)]


def home_screen():
    return [root(springboard=True, bundle="com.apple.springboard"),
            ios("Button", "Maps", 24, 88, 168, 191, identifier="Maps"),
            ios("Button", "Photos", 120, 288, 68, 90, identifier="Photos"),
            ios("Button", "Settings", 305, 389, 68, 90, identifier="Settings"),
            ios("Slider", "Search", 162, 703, 78, 30, identifier="spotlight-pill")]


def keyboard(app_label="Settings"):
    return [root(label=app_label, springboard=False, bundle="com.apple.Preferences"),
            ios("SearchField", "Search", 16, 120, 370, 36),
            ios("Button", "Dictate", 302, 503, 17, 22),
            ios("GenericElement", "", 0, 590, 402, 284),
            ios("Button", "Q", 5, 597, 39, 54),
            ios("Button", "shift", 5, 705, 51, 54, identifier="shift"),
            ios("Button", "delete", 348, 705, 52, 54, identifier="delete")]


def permission_prompt():
    """The moto x4's camera prompt: its own activity, and the nav bar."""
    pkg = "com.google.android.packageinstaller"
    return [droid("Group", "", 60, 36, 924, 1644, 0, clickable=False, package=pkg),
            droid("StaticText", "Allow Camera to take pictures and record video?",
                  276, 719, 924, 942, 1, clickable=False, package=pkg),
            droid("Button", "DENY", 521, 954, 713, 1098, 1, package=pkg),
            droid("Button", "ALLOW", 713, 954, 924, 1098, 1, package=pkg),
            droid("Image", "Back", 150, 1776, 390, 1920, 1, package="com.android.systemui"),
            droid("Image", "Home", 420, 1776, 660, 1920, 1, package="com.android.systemui")]


class TestIOSSimulator:
    def test_a_springboard_alert_is_the_systems(self):
        els = location_alert()
        found = system_ui.origins(els, "ios")
        assert sorted(found) == [1, 2, 3, 4, 5] and set(found.values()) == {"system"}
        said = system_ui.describe(els, "ios", found)
        assert said["alert"] == {"title": "Allow “Maps” to use your location?",
                                 "buttons": ["Allow Once", "Allow While Using App", "Don’t Allow"]}
        assert said["front"] == "com.apple.springboard"
        assert said["note"].startswith("A system alert is in front: \"Allow “Maps”")
        assert "the system's, not the app's" in said["note"]

    def test_the_home_screen_is_springboards_but_no_alert(self):
        els = home_screen()
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said
        assert "SpringBoard is in front, not an app" in said["note"]

    def test_control_center_is_no_alert(self):
        """Measured: its two buttons are 29 pt icons in its corners, and a
        "Carrier" label. Read as an alert until buttons had to be an alert's."""
        els = [root(springboard=True), ios("StaticText", "Carrier", 40, 60, 60, 20),
               ios("Button", "Add Controls", 38, 23, 29, 29),
               ios("Button", "Power", 335, 23, 29, 29),
               *[ios("GenericElement", "Dynamic Island, Empty", 138, 13, 125, 36)] * 3]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said and "SpringBoard is in front" in said["note"]

    def test_a_two_button_alert_side_by_side(self):
        """The widget-location alert: 140 pt buttons side by side."""
        els = [root(springboard=True),
               ios("StaticText", "Allow widgets from “Maps” to use your location?",
                   71, 366, 260, 42),
               ios("Button", "Don’t Allow", 57, 494, 140, 48),
               ios("Button", "Allow", 205, 494, 140, 48)]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert said["alert"]["buttons"] == ["Don’t Allow", "Allow"]

    def test_a_permission_alert_whose_buttons_carry_identifiers(self):
        """Measured: Maps' contacts prompt. Missed while any identifier ruled
        an alert out, which was meant for the home screen's icons."""
        els = [root(springboard=True),
               ios("StaticText", "Allow “Maps” to access your contacts?", 71, 400, 260, 42),
               ios("Button", "Don’t Allow", 57, 548, 140, 48,
                   identifier="kTCCServiceAddressBook-deny-button"),
               ios("Button", "Continue", 205, 548, 140, 48,
                   identifier="kTCCServiceAddressBook-learn-more-button")]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert said["alert"]["title"] == "Allow “Maps” to access your contacts?"

    def test_a_box_as_wide_as_the_screen_is_no_alert(self):
        """Two large buttons spanning the screen, centred: a panel, not an alert."""
        els = [root(springboard=True), ios("StaticText", "Now Playing", 150, 100, 100, 30),
               ios("Button", "Previous", 16, 140, 180, 48),
               ios("Button", "Next", 206, 140, 180, 48)]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said

    def test_a_home_screen_widget_is_no_alert(self):
        """A centred widget is an alert-sized button, named by its identifier."""
        els = [root(springboard=True), ios("StaticText", "Monday", 140, 100, 120, 30),
               ios("Button", "Calendar", 117, 88, 168, 191, identifier="Calendar")]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said

    def test_text_with_no_buttons_is_no_alert(self):
        """Notification Center reads as its date and time alone."""
        els = [root(springboard=True), ios("StaticText", "Mon Nov 30", 100, 77, 200, 36),
               ios("StaticText", "8:48 PM", 120, 120, 160, 100)]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said and "SpringBoard is in front" in said["note"]

    def test_an_alert_may_have_many_buttons(self):
        els = [root(springboard=True), ios("StaticText", "Choose", 71, 200, 260, 42),
               *[ios("Button", f"Option {n}", 57, 260 + 56 * n, 288, 48) for n in range(6)]]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert len(said["alert"]["buttons"]) == 6

    def test_an_off_centre_box_is_no_alert(self):
        els = [root(springboard=True), ios("StaticText", "Now Playing", 200, 100, 180, 30),
               ios("Button", "Play", 200, 140, 180, 48)]
        said = system_ui.describe(els, "ios", system_ui.origins(els, "ios"))
        assert "alert" not in said

    def test_the_keyboard_over_an_app(self):
        els = keyboard()
        found = system_ui.origins(els, "ios")
        assert {els[i].label for i in found} == {"", "Q", "shift", "delete"}
        assert set(found.values()) == {"keyboard"}
        said = system_ui.describe(els, "ios", found)
        assert said == {"keyboard": True,
                        "note": "The keyboard is up: it is the system's, not the app's."}

    def test_the_keyboards_first_use_sheet(self):
        """Measured over Settings' search on a new iOS 27.2 simulator: the
        sheet is in the app's tree, with no key to find it by."""
        els = [root(label="Settings", springboard=False, bundle="com.apple.Preferences"),
               ios("Button", "Privacy & Security", 16, 300, 370, 52),
               ios("TextField", "", 8, 500, 326, 28), ios("Button", "close", 351, 495, 38, 38),
               ios("StaticText", "Speed up your typing by sliding your finger across the "
                   "letters to compose a word.", 24, 754, 354, 40),
               ios("Button", "Continue", 77, 809, 248, 33)]
        found = system_ui.origins(els, "ios")
        assert {els[i].label for i in found} == {
            "Speed up your typing by sliding your finger across the letters to compose a word.",
            "Continue"}
        assert check(els, "ios")["small_target_count"] == 1     # close, not Continue

    def test_toolbar_buttons_named_like_keys_are_the_apps(self):
        """Two 44 pt buttons at the top named `more` and `delete` (CodeRabbit
        on #831): no keyboard ends there, so nothing is the keyboard's."""
        els = [root(label="Notes", springboard=False, bundle="com.apple.mobilenotes"),
               ios("Button", "More", 300, 100, 44, 44, identifier="more"),
               ios("Button", "Delete", 350, 100, 44, 44, identifier="delete"),
               ios("Button", "Done", 20, 400, 80, 44)]
        assert system_ui.origins(els, "ios") == {}

    def test_an_apps_web_elements_stay_the_apps_under_springboard(self):
        """Kept from get_web_content and merged into a read SpringBoard
        answered, once a prompt came up over the page (CodeRabbit on #831)."""
        web = ios("Link", "Sign in", 20, 120, 100, 30,
                  extra_attrs={"source": "web-inspector"})
        els = location_alert() + [web]
        found = system_ui.origins(els, "ios")
        assert len(els) - 1 not in found and set(found) == {1, 2, 3, 4, 5}

    def test_an_app_alone_says_nothing(self):
        els = [root(label="Maps", springboard=False, bundle="com.apple.Maps"),
               ios("Button", "Directions", 20, 700, 120, 44)]
        assert system_ui.origins(els, "ios") == {}
        assert system_ui.describe(els, "ios", {}) is None

    def test_a_backend_that_does_not_name_the_front_says_nothing(self):
        """WDA, idb, the tree push: a blank Application is no evidence."""
        els = [root(), *location_alert()[1:]]
        assert system_ui.origins(els, "ios") == {}

    def test_the_accessibility_check_leaves_springboards_alone(self):
        """The alert's controls are Apple's: not the app's to fix."""
        els = location_alert() + [ios("Button", "", 0, 0, 30, 30)]
        assert check(els, "ios") is None


class TestAndroid:
    def test_a_permission_prompt_is_a_system_alert(self):
        els = permission_prompt()
        found = system_ui.origins(els, "android")
        assert set(found) == set(range(6)) and set(found.values()) == {"system"}
        said = system_ui.describe(els, "android", found)
        assert said["alert"] == {"title": "Allow Camera to take pictures and record video?",
                                 "buttons": ["DENY", "ALLOW"],
                                 "package": "com.google.android.packageinstaller"}

    def test_the_system_bars_alone_are_marked_but_not_said(self):
        els = [droid("Button", "OK", 0, 0, 300, 150, 0), *permission_prompt()[4:]]
        found = system_ui.origins(els, "android")
        assert sorted(found) == [1, 2]
        assert system_ui.describe(els, "android", found) is None

    def test_the_keyboard_by_its_package(self):
        """An LG's is com.lge.ime, with no "inputmethod" in it."""
        els = [droid("Button", "Go", 0, 0, 300, 150, 0),
               droid("Button", "q", 0, 2000, 100, 2100, 1, package="com.lge.ime")]
        assert system_ui.origins(els, "android") == {}       # unread: not guessed
        found = system_ui.origins(els, "android", "com.lge.ime")
        assert found == {1: "keyboard"}
        assert system_ui.describe(els, "android", found, "com.lge.ime")["keyboard"] is True


class TestOnTheSummary:
    async def test_the_alert_is_said_and_its_buttons_marked(self):
        summary = await summarize(location_alert())
        assert summary["system_ui"]["alert"]["title"].startswith("Allow “Maps”")
        assert "A system alert is in front" in summary["summary"]
        assert {e["label"]: e.get("from") for e in summary["interactive_elements"]} == {
            "Allow Once": "system", "Allow While Using App": "system", "Don’t Allow": "system"}

    async def test_the_apps_elements_carry_no_from(self):
        summary = await summarize(keyboard())
        froms = {e["label"]: e.get("from") for e in summary["interactive_elements"]}
        assert froms["Dictate"] is None and froms["Search"] is None
        assert froms["shift"] == "keyboard"
        assert summary["system_ui"]["keyboard"] is True

    async def test_the_keyboards_keys_go_last(self):
        """`shift` and `delete` carry identifiers and outranked the app's buttons."""
        els = keyboard() + [ios("Button", f"Row {n}", 20, 200 + 30 * n, 300, 28)
                            for n in range(3)]
        summary = await summarize(els)
        from server.device.ui_elements import generate_screen_summary
        top = generate_screen_summary(els, max_elements=4,
                                      origins=system_ui.origins(els, "ios"))
        assert [e["label"] for e in top["interactive_elements"]] == [
            "Search", "Dictate", "Row 0", "Row 1"]
        assert summary["system_ui"]["keyboard"] is True

    async def test_android_reads_the_keyboard_package_once(self):
        els = [droid("Group", "", 0, 0, 1080, 2400, 0, clickable=False),
               droid("Button", "Go", 0, 0, 300, 150, 1),
               droid("Button", "q", 0, 2000, 100, 2100, 1, package="com.lge.ime")]
        summary = await summarize(els, android=True, facts=(3.0, "com.lge.ime"))
        assert summary["system_ui"]["keyboard"] is True
        assert {e["label"]: e.get("from") for e in summary["interactive_elements"]}["q"] \
            == "keyboard"

    async def test_a_detector_that_fails_marks_nothing(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("bug")
        monkeypatch.setattr(system_ui, "origins", boom)
        summary = await summarize(location_alert())
        assert "system_ui" not in summary and summary["element_count"] == 6
        assert all("from" not in e for e in summary["interactive_elements"])
