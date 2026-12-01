"""Replay steps on action entries, and a recording's path (#813).

An action that changed the device carries a `step`: what was asked for and
what answered, in a form a replay can run with no agent. Typed text is named,
never kept in the step. A recording's path is its steps in order, with what it
lacks said rather than skipped.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.models import LogEntry, LogSource
from server.recording import path as path_mod
from server.recording import recorder as recording_mod
from server.recording import steps
from tests.test_action_log import (
    _capture,
    _controller,
    _request,
    _restore_get_controller,  # noqa: F401 -- autouse fixture
)

UDID = "RESOLVED-UDID-1111"


# -- the step on the entry ----------------------------------------------------


class TestTheStepOnTheEntry:
    async def test_a_tap_element_keeps_the_selector_and_what_matched(self):
        from server.api import device_ui
        from server.models import TapElementRequest

        controller = _controller(tap_element=AsyncMock(return_value={
            "status": "ok",
            "tapped": {"label": "Sign in", "identifier": "signin", "type": "Button",
                       "x": 120.0, "y": 640.0}}))
        controller._screen_bounds = {UDID: (0.0, 0.0, 390.0, 844.0)}
        request = _request(controller)

        entry = (await _capture(lambda: device_ui.tap_element(
            request=request,
            body=TapElementRequest(label="Sign in", element_type="Button"))))[0]

        assert entry.step == {
            "kind": "tap_element", "v": steps.STEP_VERSION,
            "select": {"label": "Sign in", "element_type": "Button"},
            "matched": {"label": "Sign in", "identifier": "signin", "type": "Button",
                        "x": 120.0, "y": 640.0},
            "screen": {"width": 390.0, "height": 844.0},
        }

    async def test_a_tap_that_found_nothing_has_no_step(self):
        """Nothing happened, so a replay must not repeat it."""
        from server.api import device_ui
        from server.models import TapElementRequest

        controller = _controller(tap_element=AsyncMock(return_value={"status": "not_found"}))
        entry = (await _capture(lambda: device_ui.tap_element(
            request=_request(controller), body=TapElementRequest(label="Nope"))))[0]

        assert entry.outcome == "not_found"
        assert entry.step is None

    async def test_an_ambiguous_tap_has_no_step(self):
        from server.api import device_ui
        from server.models import TapElementRequest

        controller = _controller(tap_element=AsyncMock(return_value={
            "status": "ambiguous", "matches": []}))
        entry = (await _capture(lambda: device_ui.tap_element(
            request=_request(controller), body=TapElementRequest(label="OK"))))[0]

        assert entry.outcome == "ambiguous"
        assert entry.step is None

    async def test_a_step_set_before_a_failure_is_dropped(self):
        """The handler sets the step once the action has happened; if anything
        after that fails, the entry is a failure and carries none."""
        from server.api.actions import action

        async def run():
            with action("tap") as act:
                act.udid = UDID
                act.step = steps.step("tap", x=1, y=2)
                raise RuntimeError("after the tap")

        entry = (await _capture(run))[0]
        assert entry.outcome == "failed"
        assert entry.step is None

    async def test_a_coordinate_tap_keeps_its_point_and_no_screen_it_never_read(self):
        from server.api import device_ui
        from server.models import TapRequest

        controller = _controller(tap_and_report=AsyncMock(return_value={"udid": UDID}))
        entry = (await _capture(lambda: device_ui.tap(
            request=_request(controller), body=TapRequest(x=10.0, y=20.0))))[0]

        assert entry.step == {"kind": "tap", "v": steps.STEP_VERSION, "x": 10.0, "y": 20.0}

    async def test_typed_text_is_never_in_the_step(self):
        from server.api import device_ui
        from server.models import TypeTextRequest

        controller = _controller(type_text=AsyncMock(
            return_value={"udid": UDID, "verified": True}))
        entry = (await _capture(lambda: device_ui.type_text(
            request=_request(controller), body=TypeTextRequest(text="hunter2-secret"))))[0]

        assert "hunter2" not in json.dumps(entry.step)
        assert entry.step["kind"] == "type_text"
        assert entry.step["chars"] == len("hunter2-secret")
        assert entry.step["text_ref"].startswith("v-")

    @pytest.mark.parametrize("was_running", [True, False, None])
    async def test_a_terminate_keeps_its_step_and_says_whether_it_ran(
            self, was_running, monkeypatch):
        """Kept when the app was not running: a replay may find it running,
        and terminating it then gives the next step the recorded state."""
        from server.api import device
        from server.models import TerminateAppRequest

        controller = _controller(terminate_app=AsyncMock(return_value=(UDID, was_running)))
        monkeypatch.setattr(device, "_get_controller", lambda request: controller)
        entry = (await _capture(lambda: device.terminate_app(
            request=_request(controller),
            body=TerminateAppRequest(bundle_id="com.x"))))[0]

        assert entry.step["kind"] == "terminate_app"
        assert entry.step["bundle_id"] == "com.x"
        assert entry.step.get("was_running") == was_running

    async def test_an_entry_with_no_step_shows_none(self):
        """Absent, not null: nearly every log line has no step."""
        entry = LogEntry(id="1", timestamp="2026-12-01T00:00:00Z", message="m",
                         source=LogSource.SERVER)
        assert "step" not in entry.model_dump(mode="json")
        with_step = entry.model_copy(update={"step": {"kind": "tap"}})
        assert with_step.model_dump(mode="json")["step"] == {"kind": "tap"}


class TestTheScreenSize:
    def test_it_is_the_application_frame_every_read_keeps(self):
        """Kept by every tree read, so it is there after the tap that has just
        invalidated the tree cache."""
        from server.device.controller import DeviceController

        controller = DeviceController.__new__(DeviceController)
        controller._screen_bounds = {}
        controller._remember_screen(UDID, [
            {"type": "Button", "frame": {"x": 0, "y": 0, "width": 50, "height": 50}},
            {"type": "Application", "frame": {"x": 0, "y": 0, "width": 390, "height": 844}},
        ])
        assert steps.screen(controller, UDID) == {"width": 390.0, "height": 844.0}

    def test_no_application_is_no_screen(self):
        """The elements' extent is a guess; a step that records a guess as the
        screen misleads the replay that compares against it."""
        from server.device.controller import DeviceController

        controller = DeviceController.__new__(DeviceController)
        controller._screen_bounds = {}
        controller._remember_screen(UDID, [
            {"type": "Button", "frame": {"x": 0, "y": 0, "width": 50, "height": 900}}])
        assert steps.screen(controller, UDID) is None


# -- kept values ----------------------------------------------------------------


def _recording(tmp_path: Path, *, udid=UDID, state="recording", kinds=None):
    d = tmp_path / f"rec-{len(list(tmp_path.iterdir()))}"
    d.mkdir()
    return SimpleNamespace(
        id=f"rec_{d.name}", udid=udid, state=state, dir=d, warnings=[],
        filters=SimpleNamespace(kinds=kinds or recording_mod.KINDS))


def _manager(*recs):
    manager = recording_mod.RecordingManager.__new__(recording_mod.RecordingManager)
    manager._recordings = {r.id: r for r in recs}
    return manager


class TestKeptValues:
    def test_each_value_is_named_in_turn_and_owner_only(self, tmp_path):
        rec = _recording(tmp_path)
        manager = _manager(rec)

        assert manager.keep_value(UDID, "v-1", "TEXT", "alice@example.com") == [rec.id]
        manager.keep_value(UDID, "v-2", "TEXT", "hunter2")
        manager.keep_value(UDID, "v-3", "URL", "app://x?token=abc")

        params = json.loads((rec.dir / recording_mod.PARAMS).read_text())
        assert params == {
            "TEXT_1": {"ref": "v-1", "value": "alice@example.com"},
            "TEXT_2": {"ref": "v-2", "value": "hunter2"},
            "URL_1": {"ref": "v-3", "value": "app://x?token=abc"},
        }
        mode = stat.S_IMODE(os.stat(rec.dir / recording_mod.PARAMS).st_mode)
        assert mode == 0o600

    @pytest.mark.parametrize("which", ["other device", "paused", "no actions"])
    def test_only_a_recording_taking_this_devices_actions_now_keeps_it(self, tmp_path, which):
        rec = _recording(
            tmp_path,
            udid="OTHER" if which == "other device" else UDID,
            state="paused" if which == "paused" else "recording",
            kinds=("flows",) if which == "no actions" else None)
        assert _manager(rec).keep_value(UDID, "v-1", "TEXT", "x") == []
        assert not (rec.dir / recording_mod.PARAMS).exists()

    def test_an_unreadable_params_file_is_warned_not_overwritten(self, tmp_path):
        """Writing over it would lose every value kept before."""
        rec = _recording(tmp_path)
        (rec.dir / recording_mod.PARAMS).write_text("not json")

        assert _manager(rec).keep_value(UDID, "v-1", "TEXT", "x") == []
        assert (rec.dir / recording_mod.PARAMS).read_text() == "not json"
        assert rec.warnings and recording_mod.PARAMS in rec.warnings[0]

    def test_the_file_routes_never_serve_it(self):
        from server.api.recordings import _FILE
        assert not _FILE.fullmatch(recording_mod.PARAMS)


class TestAUrlWithASecret:
    def test_a_plain_url_is_kept_as_it_is(self):
        assert steps.url_fields(None, UDID, "myapp://home") == {"url": "myapp://home"}

    def test_a_secret_query_is_shown_redacted_and_kept_by_name(self, monkeypatch, tmp_path):
        from server.proxy import redact

        monkeypatch.setattr(redact, "redact_text", lambda u: u.replace("abc", "‹redacted›"))
        rec = _recording(tmp_path)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            recordings=_manager(rec))))

        fields = steps.url_fields(request, UDID, "myapp://login?token=abc")

        assert fields["url_shown"] == "myapp://login?token=‹redacted›"
        assert "url" not in fields
        params = recording_mod.read_params(rec.dir)
        assert params["URL_1"] == {"ref": fields["url_ref"], "value": "myapp://login?token=abc"}


# -- the path -------------------------------------------------------------------


def _action(action, *, outcome="ok", step=None, category="device.action", at="00",
            duration_ms=None):
    data = {"id": action + at, "timestamp": f"2026-12-01T10:00:{at}+00:00",
            "message": action, "source": "server", "action": action,
            "outcome": outcome, "udid": UDID, "category": category}
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    if step is not None:
        data["step"] = step
    return recording_mod._line("action", data)


def _write(d: Path, lines, *, params=None, stopped=True):
    lines = [recording_mod._line("started", recording_id="rec_x", udid=UDID), *lines]
    if stopped:
        lines.append(recording_mod._line("stopped"))
    (d / recording_mod.EVENTS).write_text("\n".join(lines) + "\n")
    if params is not None:
        (d / recording_mod.PARAMS).write_text(json.dumps(params))


class TestThePath:
    def test_steps_in_order_with_values_named_never_given(self, tmp_path):
        _write(tmp_path, [
            _action("launch_app", step=steps.step("launch_app", bundle_id="com.x"), at="01"),
            _action("get_screen_summary", category="device.read", at="02"),
            _action("tap_element", step=steps.step(
                "tap_element", select={"label": "Email"}), at="03"),
            _action("type_text", step=steps.step(
                "type_text", text_ref="v-a", chars=17), at="04"),
        ], params={"TEXT_1": {"ref": "v-a", "value": "alice@example.com"}})

        path = path_mod.export(tmp_path)

        assert [s["kind"] for s in path["steps"]] == ["launch_app", "tap_element", "type_text"]
        assert [s["n"] for s in path["steps"]] == [1, 2, 3]
        assert path["steps"][2]["text"] == "TEXT_1"
        assert "text_ref" not in path["steps"][2]
        assert "alice" not in json.dumps(path)
        assert path["params"]["names"] == ["TEXT_1"]
        assert path["complete"] is True, path["incomplete_because"]

    def test_an_action_that_did_nothing_is_neither_step_nor_gap(self, tmp_path):
        _write(tmp_path, [
            _action("tap_element", outcome="not_found", at="01"),
            _action("tap_element", outcome="started", at="02"),
        ])
        path = path_mod.export(tmp_path)
        assert path["steps"] == [] and path["gaps"] == []

    def test_a_change_with_no_step_is_a_gap(self, tmp_path):
        """A replay of a path with a hole in it fails somewhere unrelated."""
        _write(tmp_path, [
            _action("set_location", at="01"),
            _action("tap", step=steps.step("tap", x=1, y=2), at="02"),
        ])
        path = path_mod.export(tmp_path)

        assert path["gaps"] == [{"at": "2026-12-01T10:00:01+00:00", "action": "set_location",
                                 "why": "this action has no replay step"}]
        assert path["complete"] is False

    def test_a_value_params_does_not_hold_is_said(self, tmp_path):
        _write(tmp_path, [_action("type_text", step=steps.step(
            "type_text", text_ref="v-lost", chars=3))])
        path = path_mod.export(tmp_path)

        assert path["steps"][0]["text"] is None
        assert path["missing_values"] == [{"step": 1, "kind": "text"}]
        assert path["complete"] is False

    def test_a_step_of_another_version_is_a_gap_not_a_guess(self, tmp_path):
        _write(tmp_path, [_action("tap", step={"kind": "tap", "v": 99})])
        path = path_mod.export(tmp_path)
        assert path["steps"] == [] and len(path["gaps"]) == 1

    def test_a_recording_that_never_stopped_is_not_complete(self, tmp_path):
        _write(tmp_path, [_action("tap", step=steps.step("tap", x=1, y=2))], stopped=False)
        path = path_mod.export(tmp_path)
        assert path["complete"] is False
        assert "never stopped" in path["incomplete_because"][0]

    def test_a_running_recording_is_not_complete(self, tmp_path):
        _write(tmp_path, [_action("tap", step=steps.step("tap", x=1, y=2))], stopped=False)
        path = path_mod.export(tmp_path, live=True)
        assert path["incomplete_because"][0] == "the recording is still running"

    def test_dropped_actions_are_a_gap(self, tmp_path):
        _write(tmp_path, [
            _action("tap", step=steps.step("tap", x=1, y=2), at="01"),
            recording_mod._line("dropped", what="action", count=3, total=3,
                                first="2026-12-01T10:00:02+00:00",
                                last="2026-12-01T10:00:03+00:00"),
        ])
        path = path_mod.export(tmp_path)
        assert any("from" in g for g in path["gaps"]), path["gaps"]
        assert path["complete"] is False

    def test_steps_are_in_the_order_the_actions_began(self, tmp_path):
        """An entry is written when its action ends. A launch waiting on its
        after-screenshot ends after a tap that began later, and a replay that
        taps before it launches is not the run it recorded (CodeRabbit, #841)."""
        _write(tmp_path, [
            _action("press_button", step=steps.step("press_button", button="home"),
                    at="03", duration_ms=500),
            _action("launch_app", step=steps.step("launch_app", bundle_id="com.x"),
                    at="05", duration_ms=4000),
        ])
        path = path_mod.export(tmp_path)
        assert [s["kind"] for s in path["steps"]] == ["launch_app", "press_button"]
        assert [s["n"] for s in path["steps"]] == [1, 2]

    def test_a_cancelled_change_is_a_gap_and_a_failure_neither(self, tmp_path):
        """A cancelled action may be half-applied, since input is not
        idempotent; a replay that skips it silently runs a different path."""
        _write(tmp_path, [
            _action("type_text", outcome="cancelled", at="01"),
            _action("get_ui_tree", outcome="cancelled", category="device.read", at="02"),
            _action("tap", outcome="failed", at="03"),
        ])
        path = path_mod.export(tmp_path)
        assert path["steps"] == []
        assert [g["action"] for g in path["gaps"]] == ["type_text"]
        assert "may have taken effect" in path["gaps"][0]["why"]
        assert path["complete"] is False

    def test_a_stop_landing_mid_export_never_reads_complete_and_short(
            self, tmp_path, monkeypatch):
        """A stop writes its last actions and its stopped marker in one batch.
        An export that read the actions before it and the markers after would
        see a clean stop with the last steps missing (CodeRabbit, #841)."""
        _write(tmp_path, [_action("tap", step=steps.step("tap", x=1, y=2), at="01")],
               stopped=False)
        real = path_mod._actions

        def actions_then_the_stop_lands(events):
            read = real(events)
            with open(events, "a") as f:
                f.write(_action("tap", step=steps.step("tap", x=3, y=4), at="02") + "\n")
                f.write(recording_mod._line("stopped") + "\n")
            return read

        monkeypatch.setattr(path_mod, "_actions", actions_then_the_stop_lands)
        path = path_mod.export(tmp_path)
        assert not (path["complete"] and len(path["steps"]) < 2), path

    def test_an_unreadable_params_file_is_refused(self, tmp_path):
        """A path whose values cannot be named is not one to hand out whole."""
        _write(tmp_path, [], params=None)
        (tmp_path / recording_mod.PARAMS).write_text("[1, 2]")
        with pytest.raises(ValueError):
            path_mod.export(tmp_path)


class TestALaunchEnvironment:
    async def test_its_names_are_kept_and_its_values_never(self, monkeypatch, tmp_path):
        """A token passed to a launch is the commonest secret in one."""
        from server.api import device as device_api
        from server.models import LaunchAppRequest

        controller = _controller(launch_app=AsyncMock(return_value=(UDID, {})))
        monkeypatch.setattr(device_api, "_get_controller", lambda request: controller)
        rec = _recording(tmp_path)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            recordings=_manager(rec))))

        entry = (await _capture(lambda: device_api.launch_app(
            request=request, body=LaunchAppRequest(
                bundle_id="com.x", env={"API_TOKEN": "sekrit-123"}))))[0]

        assert "sekrit" not in json.dumps(entry.step)
        assert entry.step["env_keys"] == ["API_TOKEN"]
        params = recording_mod.read_params(rec.dir)
        assert params["ENV_1"]["ref"] == entry.step["env_ref"]
        assert json.loads(params["ENV_1"]["value"]) == {"API_TOKEN": "sekrit-123"}


class TestTheRoute:
    def test_the_path_has_a_response_schema(self):
        import server.main as m
        from server.config import ServerConfig

        spec = m.create_app(ServerConfig(api_key="k")).openapi()
        op = spec["paths"]["/api/v1/recordings/{recording_id}/path"]["get"]
        ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("/RecordingPath")
