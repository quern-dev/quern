"""Unnamed controls and small touch targets on a screen read (#812).

Shapes from the live checks: Settings and a probe-app copy with planted faults
on an iOS 27.2 simulator (points), and on an Android 13 emulator at 2.625 px
per dp (pixels, uiautomator attributes, nesting depth).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from server.device.a11y_check import check
from server.models import UIElement

APP_IOS = {"type": "Application", "label": "Probe",
           "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}


def ios(type_, label, x, y, w, h, **kw):
    return UIElement(type=type_, label=label, frame={"x": x, "y": y, "width": w, "height": h}, **kw)


def droid(type_, label, x1, y1, x2, y2, depth, clickable=True, scrollable=False,
          package="com.android.settings", **kw):
    attrs = {"clickable": "true" if clickable else "false",
             "scrollable": "true" if scrollable else "false", "package": package}
    return UIElement(type=type_, label=label, depth=depth, extra_attrs=attrs,
                     frame={"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}, **kw)


def screen_ios(*els):
    return [UIElement(**APP_IOS), *els]


class TestIOS:
    def test_a_well_labelled_screen_says_nothing(self):
        assert check(screen_ios(ios("Button", "Done", 300, 50, 80, 44)), "ios") is None

    def test_planted_faults_are_found(self):
        """The probe copy's 24 pt and 30 pt buttons."""
        found = check(screen_ios(ios("Button", "Gear shape", 20, 276, 24, 24),
                                 ios("Button", "Go", 70, 276, 30, 30)), "ios")
        assert found["small_target_count"] == 2
        assert [t["label"] for t in found["small_targets"]] == ["Gear shape", "Go"]
        assert found["small_targets"][0]["width"] == 24
        assert found["minimum_target"] == "44 pt" and "Confirm on a screenshot" in found["note"]

    def test_a_control_with_no_name_is_found(self):
        found = check(screen_ios(ios("Slider", "", 20, 200, 360, 26, identifier="widget_pages")),
                      "ios")
        assert found["unnamed"] == [{"type": "Slider", "x": 200, "y": 213,
                                     "identifier": "widget_pages"}]

    def test_a_control_named_by_the_text_inside_it_is_named(self):
        found = check(screen_ios(ios("Button", "", 20, 100, 200, 50),
                                 ios("StaticText", "Continue", 30, 110, 100, 30)), "ios")
        assert found is None

    def test_a_field_named_by_its_placeholder_is_named(self):
        found = check(screen_ios(ios("TextField", "", 8, 495, 338, 44, value="Search")), "ios")
        assert found is None

    def test_switches_and_fields_are_not_size_checked(self):
        """Settings' switches read as 28 pt CheckBoxes inside 52 pt rows, and
        the search field as 28 pt inside its bar: both take larger taps."""
        found = check(screen_ios(ios("CheckBox", "Sound", 52, 534, 330, 28),
                                 ios("TextField", "", 28, 808, 346, 28, value="Search")), "ios")
        assert found is None

    def test_a_background_tap_area_is_not_asked_for_a_name(self):
        assert check(screen_ios(ios("Button", "", 0, 0, 402, 600)), "ios") is None

    def test_a_disabled_control_is_skipped(self):
        assert check(screen_ios(ios("Button", "", 20, 100, 20, 20, enabled=False)), "ios") is None

    def test_one_cut_by_the_screen_edge_is_not_judged_small(self):
        assert check(screen_ios(ios("Button", "Tab", 20, 850, 80, 24)), "ios") is None

    def test_one_off_screen_is_skipped(self):
        assert check(screen_ios(ios("Button", "", 20, 2000, 20, 20)), "ios") is None

    def test_at_most_four_of_each_are_listed(self):
        found = check(screen_ios(*(ios("Button", f"b{i}", 20 + 40 * i, 100, 30, 30)
                                   for i in range(6))), "ios")
        assert len(found["small_targets"]) == 4 and found["small_target_count"] == 6


class TestAndroid:
    WINDOW = droid("Group", "", 0, 0, 1080, 2400, 0, clickable=False)

    def test_sizes_are_judged_in_dp(self):
        """84 px at 2.625 px/dp is 32 dp; 126 px is 48 dp."""
        found = check([self.WINDOW,
                       droid("Button", "Go", 543, 283, 627, 367, 1),
                       droid("Button", "Ok", 700, 283, 826, 409, 1)], "android", 2.625)
        assert [(t["label"], t["width"]) for t in found["small_targets"]] == [("Go", 32)]
        assert found["minimum_target"] == "48 dp"

    def test_a_clickable_row_named_by_its_child_text_is_named(self):
        """Settings' rows: a clickable Group with no text of its own."""
        found = check([self.WINDOW,
                       droid("Group", "", 0, 400, 1080, 631, 1),
                       droid("StaticText", "Network & internet", 160, 440, 900, 500, 2,
                             clickable=False)], "android", 2.625)
        assert found is None

    def test_a_label_after_the_control_ends_is_not_its_name(self):
        found = check([self.WINDOW,
                       droid("Button", "", 480, 300, 543, 363, 2),
                       droid("StaticText", "Elsewhere", 600, 300, 900, 363, 2, clickable=False)],
                      "android", 2.625)
        assert found["unnamed_count"] == 1

    def test_one_flush_with_a_scrolling_area_is_not_size_checked(self):
        """The known limit: uiautomator clips bounds to what is visible."""
        found = check([self.WINDOW,
                       droid("Group", "", 0, 262, 1080, 2337, 1, clickable=False,
                             scrollable=True),
                       droid("Button", "Gear", 480, 262, 543, 325, 2)], "android", 2.625)
        assert found is None

    def test_a_clipped_control_is_not_asked_for_a_name(self):
        """The moto x4's last Settings tile, 22 px into view under the list's
        bottom edge: its text was clipped out of the tree."""
        found = check([self.WINDOW,
                       droid("Group", "", 0, 312, 1080, 1776, 1, clickable=False,
                             scrollable=True),
                       droid("Group", "", 0, 1754, 1080, 1776, 2)], "android", 3.0)
        assert found is None

    def test_an_unnamed_control_clear_of_the_edges_is_still_found(self):
        found = check([self.WINDOW,
                       droid("Group", "", 0, 312, 1080, 1776, 1, clickable=False,
                             scrollable=True),
                       droid("Group", "", 0, 890, 1080, 1106, 2)], "android", 3.0)
        assert found["unnamed_count"] == 1

    def test_a_scroller_stops_applying_after_its_subtree(self):
        found = check([self.WINDOW,
                       droid("Group", "", 0, 262, 1080, 800, 1, clickable=False,
                             scrollable=True),
                       droid("Group", "", 0, 900, 1080, 1200, 1, clickable=False),
                       droid("Button", "Gear", 480, 900, 543, 963, 2)], "android", 2.625)
        assert found["small_target_count"] == 1

    def test_an_unreadable_density_says_sizes_were_not_checked(self):
        """Could not tell is said, never read as a pass."""
        found = check([self.WINDOW, droid("Button", "Go", 543, 283, 627, 367, 1)],
                      "android", None)
        assert found["sizes_checked"] is False and "small_targets" not in found
        assert "density could not be read" in found["note"]


async def summarize(elements, android=False, facts=(None, None), ctrl=None):
    """A screen summary of these elements, through get_screen_summary itself,
    with the read and the device mocked."""
    from server.device.controller import DeviceController

    ctrl = ctrl or DeviceController()
    ctrl.resolve_udid = AsyncMock(return_value="DEV")
    ctrl.get_ui_elements = AsyncMock(return_value=(elements, "DEV"))
    ctrl._is_android = lambda u: android
    ctrl.backend_that_served = lambda u: "u2" if android else "sim-bridge"
    ctrl._ui_backend = lambda u: None
    if not isinstance(ctrl.u2.screen_facts, AsyncMock) and facts is not None:
        ctrl.u2.screen_facts = AsyncMock(return_value=facts)
    summary, _, _ = await ctrl.get_screen_summary(udid="DEV")
    return summary


class TestOnTheRead:
    async def test_the_summary_carries_it_and_a_failure_leaves_it_out(self, monkeypatch):
        from server.device import a11y_check

        summary = await summarize(screen_ios(ios("Button", "Go", 70, 276, 30, 30)))
        assert summary["accessibility"]["small_target_count"] == 1

        def boom(*a, **k):
            raise RuntimeError("bug")
        monkeypatch.setattr(a11y_check, "check", boom)
        quiet = await summarize(screen_ios(ios("Button", "Go", 70, 276, 30, 30)))
        assert "accessibility" not in quiet and quiet["element_count"] == 2

    async def test_android_reads_its_density(self):
        key = droid("Button", "q", 0, 2000, 100, 2100, 1, package="com.lge.ime")
        summary = await summarize(
            [TestAndroid.WINDOW, droid("Button", "Go", 543, 283, 627, 367, 1), key],
            android=True, facts=(2.625, "com.lge.ime"))
        assert summary["accessibility"]["small_targets"][0]["width"] == 32
        assert summary["accessibility"]["small_target_count"] == 1     # not the key


class TestTheKeyboardIsNotTheApps:
    def test_ios_keys_and_the_predictive_bar_are_left_out(self):
        """Measured with Settings' search up on an iOS 27.2 simulator: 26
        letter keys at 39-40 pt, and unlabelled suggestion cells above."""
        keyboard = ios("GenericElement", "", 0, 590, 402, 284)
        keys = [ios("Button", "Q", 5, 597, 39, 54), ios("Button", "shift", 5, 705, 51, 54,
                identifier="shift"), ios("Button", "delete", 348, 705, 52, 54,
                identifier="delete"), ios("Button", "", 20, 550, 120, 36)]
        app_button = ios("Button", "Dictate", 302, 503, 17, 22)
        found = check(screen_ios(keyboard, *keys, app_button), "ios")
        assert [t["label"] for t in found["small_targets"]] == ["Dictate"]
        assert "unnamed" not in found

    def test_with_no_container_the_rows_above_the_lowest_key_are_left_out(self):
        keys = [ios("Button", "Q", 5, 597, 39, 54), ios("Button", "space", 103, 759, 197, 54,
                identifier="space"), ios("Button", "emoji", 54, 759, 49, 54,
                identifier="emoji")]
        assert check(screen_ios(*keys), "ios") is None

    def test_the_window_is_never_the_keyboard(self):
        """With no container in the tree, the full-screen Application holds
        the keys too: taking it would hide every control on the screen."""
        keys = [ios("Button", "space", 103, 759, 197, 54, identifier="space"),
                ios("Button", "emoji", 54, 759, 49, 54, identifier="emoji")]
        found = check(screen_ios(*keys, ios("Button", "Go", 20, 100, 30, 30)), "ios")
        assert [t["label"] for t in found["small_targets"]] == ["Go"]

    def test_without_its_keys_a_full_width_bottom_area_is_not_a_keyboard(self):
        found = check(screen_ios(ios("Group", "", 0, 590, 402, 284),
                                 ios("Button", "Go", 20, 600, 30, 30)), "ios")
        assert found["small_target_count"] == 1

    def test_android_keys_are_told_by_the_keyboards_package(self):
        """An LG's keyboard is com.lge.ime, with no "inputmethod" in it."""
        els = [TestAndroid.WINDOW,
               droid("Button", "q", 0, 2000, 100, 2100, 1, package="com.lge.ime"),
               droid("Button", "q", 0, 2000, 100, 2100, 1,
                     package="com.google.android.inputmethod.latin"),
               droid("Button", "Back", 0, 2300, 100, 2400, 1, package="com.android.systemui")]
        assert check(els, "android", 3.0, keyboard_package="com.lge.ime") is None
        assert check(els[:2], "android", 3.0)["small_target_count"] == 1    # unread: kept


class TestTheRuleIsUnrounded:
    def test_a_target_just_under_the_minimum_is_found(self):
        """125 px at 2.625 px/dp is 47.6 dp, which rounds to 48 (CodeRabbit on #825)."""
        found = check([TestAndroid.WINDOW, droid("Button", "Go", 500, 300, 625, 425, 1)],
                      "android", 2.625)
        assert found["small_target_count"] == 1

    def test_one_at_the_minimum_passes(self):
        found = check([TestAndroid.WINDOW, droid("Button", "Go", 500, 300, 626, 426, 1)],
                      "android", 2.625)
        assert found is None


class TestTheDensityCache:
    def _backend(self, monkeypatch, units):
        from server.device.android import u2_client

        backend = u2_client.U2Backend()
        reads = []

        class Device:
            @property
            def info(self):
                reads.append(1)
                return {"displayWidth": 1080, "displaySizeDpX": 1080 / units[len(reads) - 1]}

        monkeypatch.setattr(backend, "_connect", lambda udid: Device())
        return backend, reads, u2_client

    async def test_a_reading_is_kept_for_a_while_then_read_again(self, monkeypatch):
        """The density can change on the phone without quern seeing it."""
        backend, reads, mod = self._backend(monkeypatch, [3.0, 2.0])
        assert (await backend.screen_facts("phone"))[0] == 3.0
        assert (await backend.screen_facts("phone"))[0] == 3.0 and len(reads) == 1
        now = mod.time.monotonic()
        monkeypatch.setattr(mod.time, "monotonic", lambda: now + mod.DENSITY_TTL_S + 1)
        assert (await backend.screen_facts("phone"))[0] == 2.0 and len(reads) == 2

    async def test_a_dropped_connection_forgets_it(self, monkeypatch):
        backend, reads, _ = self._backend(monkeypatch, [3.0, 2.0])
        (await backend.screen_facts("phone"))[0]
        backend._disconnect("phone")
        assert (await backend.screen_facts("phone"))[0] == 2.0

    async def test_a_read_overlapping_a_change_is_not_kept(self, monkeypatch):
        """Sampled before set_display_density, finished after its clear."""
        import asyncio as aio

        backend, reads, mod = self._backend(monkeypatch, [3.0, 2.0])
        started, release = aio.Event(), aio.Event()
        real = aio.to_thread

        async def slow(fn):
            value = await real(fn)
            started.set()
            await release.wait()
            return value

        monkeypatch.setattr(mod.asyncio, "to_thread", slow)
        task = aio.create_task(backend.screen_facts("phone"))
        await aio.wait_for(started.wait(), 5)
        backend.forget_density("phone")
        release.set()
        assert (await task)[0] == 3.0               # the old value, said once
        monkeypatch.setattr(mod.asyncio, "to_thread", real)
        assert (await backend.screen_facts("phone"))[0] == 2.0   # but not kept

    async def test_a_phone_that_cannot_be_read_is_asked_once_a_summary(self, monkeypatch):
        """Asked for the density and the keyboard apart, a failing phone was
        read twice per summary: a failed read is not cached."""
        from server.device.controller import DeviceController

        ctrl = DeviceController()
        connects = []

        def fail(udid):
            connects.append(udid)
            raise RuntimeError("no device")

        monkeypatch.setattr(ctrl.u2, "_connect", fail)
        summary = await summarize(
            [TestAndroid.WINDOW, droid("Button", "Go", 543, 283, 627, 367, 1)],
            android=True, facts=None, ctrl=ctrl)
        assert connects == ["DEV"]
        assert summary["accessibility"]["sizes_checked"] is False
