"""Replaying a #813 path with no agent (phase 2).

A replay runs each step through the handler an agent's call would reach,
stops at the first step that does not do what the recording saw, and says why
with what was in front. These drive the route against fake handlers and a fake
controller: what is checked is which calls are made, in which order, with
which values, and what the answer says -- never a real device.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server import principal as principal_mod
from server.api import device as device_api
from server.api import device_ui
from server.api import replays as replays_api
from server.models import PathReplayRequest, UIElement
from server.recording import path as path_mod
from server.recording import recorder as recording_mod
from server.recording import replay as replay_mod
from server.recording import steps as steps_mod

UDID = "SIM-1111"
SECRET = "hunter2-secret"


def _path(*steps, complete=True, gaps=(), why=()):
    numbered = [{"n": i + 1, "at": f"2026-12-02T10:00:{i + 1:02d}+00:00",
                 "outcome": "ok", **s} for i, s in enumerate(steps)]
    return {"format": "quern-path", "version": 1, "udid": UDID, "steps": numbered,
            "gaps": list(gaps), "missing_values": [], "params": {"file": None, "names": []},
            "complete": complete, "incomplete_because": list(why)}


_ELEMENTS = [
    UIElement(type="Button", label="Big", frame={"x": 0, "y": 0, "width": 400,
                                                  "height": 400}),
    UIElement(type="Button", label="Other", identifier="other.id",
              frame={"x": 90, "y": 190, "width": 20, "height": 20}),
]


def _reader(app_frame=(393.0, 852.0)):
    """get_ui_elements: the screen's elements, or with filter_type
    "Application" only its Application element -- absent when app_frame is
    None, as on a read that has no Application element."""
    async def read(udid, use_cache=True, filter_type=None, **_):
        if filter_type == "Application":
            if app_frame is None:
                return [], "sim-bridge"
            w, h = app_frame
            return [UIElement(type="Application", label="Probe",
                              frame={"x": 0, "y": 0, "width": w, "height": h})], "sim-bridge"
        return list(_ELEMENTS), "sim-bridge"
    return AsyncMock(side_effect=read)


def _controller(**over):
    c = SimpleNamespace(
        resolve_udid=AsyncMock(return_value=UDID),
        _screen_bounds={UDID: (0, 0, 393.0, 852.0)},
        screenshot=AsyncMock(return_value=(b"PNG-BYTES", "image/png")),
        _is_android=lambda udid: False,
        _is_physical=lambda udid: False,
        simctl=SimpleNamespace(app_display_name=AsyncMock(return_value="Probe"),
                               running_pid=AsyncMock(return_value=4242)),
        _foreground_app=AsyncMock(return_value=("Springboard", None)),
        get_ui_elements=_reader(),
    )
    for k, v in over.items():
        setattr(c, k, v)
    return c


def _request(controller):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            device_controller=controller, recordings=None, landmark_registry=None)),
        is_disconnected=AsyncMock(return_value=False))


@pytest.fixture
def calls(monkeypatch):
    """Every handler the replay can reach, faked; each records what it was
    called with, in order."""
    class Seen(list):
        fake = None

    seen = Seen()

    def fake(name, answer=None):
        async def handler(request, body):
            seen.append((name, body.model_dump(exclude_unset=True, by_alias=True)))
            if isinstance(answer, Exception):
                raise answer
            return dict(answer or {"status": "ok"})
        return handler

    for mod, name in [(device_ui, "tap"), (device_ui, "swipe"), (device_ui, "tap_element"),
                      (device_ui, "scroll_to_element"), (device_ui, "type_text"),
                      (device_ui, "clear_text"), (device_ui, "press_button"),
                      (device_api, "launch_app"), (device_api, "terminate_app"),
                      (device_api, "open_url")]:
        monkeypatch.setattr(mod, name, fake(name))
    monkeypatch.setattr(device_ui, "wait_for_element", fake("wait_for_element",
                                                             {"matched": True}))
    monkeypatch.setattr(replays_api, "_capture_screen_context",
                        AsyncMock(return_value={"screen_title": "Settings",
                                                "summary": "a list"}))
    seen.fake = fake
    return seen


async def _replay(controller, **body):
    request = _request(controller)
    return await replays_api.replay_path(request, PathReplayRequest(**body)), request


# -- checking the path before anything runs --------------------------------------


class TestCheck:
    def test_a_whole_path_is_its_steps(self):
        p = _path({"kind": "tap", "x": 1, "y": 2})
        assert replay_mod.check(p, {}, allow_gaps=False) == p["steps"]

    @pytest.mark.parametrize("path, says", [
        ([], "JSON object"),
        ({"format": "maestro", "version": 1}, "not a quern-path"),
        ({**_path({"kind": "tap", "x": 1, "y": 2}), "version": 2}, "version 1"),
        (_path(), "no steps"),
        (_path({"kind": "gesture"}), "cannot run: gesture"),
    ])
    def test_what_cannot_be_run_is_refused(self, path, says):
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(path, {}, allow_gaps=True)
        assert says in e.value.detail["reason"]

    def test_an_incomplete_path_is_refused_without_allow_gaps(self):
        p = _path({"kind": "tap", "x": 1, "y": 2}, complete=False,
                  gaps=[{"at": "x", "action": "set_location"}], why=["1 gap(s): see gaps"])
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(p, {}, allow_gaps=False)
        assert e.value.detail["gaps"] == p["gaps"]
        assert e.value.detail["incomplete_because"] == ["1 gap(s): see gaps"]
        assert replay_mod.check(p, {}, allow_gaps=True) == p["steps"]

    def test_a_value_not_given_is_refused_even_with_allow_gaps(self):
        p = _path({"kind": "type_text", "text": "TEXT_1", "chars": 5})
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(p, {}, allow_gaps=True)
        assert e.value.detail["missing"] == ["TEXT_1"]

    def test_a_value_the_recording_never_kept_is_refused(self):
        p = _path({"kind": "type_text", "text": None, "chars": 5}, complete=False)
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(p, {}, allow_gaps=True)
        assert e.value.detail["unnamed"] == [{"step": 1, "kind": "text"}]

    def test_a_plain_url_is_a_url_not_a_name(self):
        """Only a URL beside url_shown is a name: one with no secret is kept
        as it is, and needs no value."""
        plain = _path({"kind": "open_url", "url": "myapp://home"})
        assert replay_mod.check(plain, {}, allow_gaps=False)
        named = _path({"kind": "open_url", "url": "URL_1", "url_shown": "x?token=[hidden]"})
        with pytest.raises(replay_mod.ReplayRefused):
            replay_mod.check(named, {}, allow_gaps=False)

    @pytest.mark.parametrize("step, field, problem", [
        ({"kind": "tap", "y": 2}, "x", "missing"),
        ({"kind": "tap", "x": "1", "y": 2}, "x", "not a int or float"),
        ({"kind": "tap", "x": True, "y": 2}, "x", "not a int or float"),
        ({"kind": "swipe", "start_x": 1, "start_y": 2, "end_x": 3}, "end_y", "missing"),
        ({"kind": "tap_element", "select": {}}, "select", "empty: it selects nothing"),
        ({"kind": "tap_element", "select": {"text": "x"}}, "select",
         "names fields no selector has: text"),
        ({"kind": "tap_element", "select": {"label": 3}}, "select",
         "its values are not strings"),
        ({"kind": "scroll_to_element", "select": {"element_type": "Cell"}}, "select",
         "scroll_to_element finds by label or identifier"),
        ({"kind": "press_button"}, "button", "missing"),
        ({"kind": "tap", "x": 1, "y": 2, "duration": "long"}, "duration",
         "not a int or float"),
    ])
    def test_a_malformed_step_is_refused_before_anything_runs(self, step, field, problem):
        """Found half-way, it would be found after the steps before it had
        changed the device (CodeRabbit, #845)."""
        p = _path({"kind": "press_button", "button": "home"}, step)
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(p, {}, allow_gaps=True)
        assert e.value.detail["malformed"] == [
            {"step": 2, "kind": step["kind"], "field": field, "problem": problem}]

    @pytest.mark.parametrize("env", ["not json", "[1]", '{"A": 1}'])
    def test_an_environment_that_is_not_one_is_refused_by_name(self, env):
        p = _path({"kind": "launch_app", "bundle_id": "com.x", "env": "ENV_1"})
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(p, {"ENV_1": env}, allow_gaps=False)
        assert e.value.detail["values"] == ["ENV_1"]
        assert env not in json.dumps(e.value.detail)

    def test_params_json_is_read_as_names_and_values(self):
        assert replay_mod.values_of({"TEXT_1": {"ref": "v-1", "value": "a"},
                                     "URL_1": "b"}) == {"TEXT_1": "a", "URL_1": "b"}
        with pytest.raises(replay_mod.ReplayRefused):
            replay_mod.values_of({"TEXT_1": {"ref": "v-1", "value": 3}})


# -- running it --------------------------------------------------------------------


class TestAPassingReplay:
    async def test_each_step_runs_through_its_handler_in_order_with_its_values(self, calls):
        path = _path(
            {"kind": "launch_app", "bundle_id": "com.x", "env_keys": ["TOKEN"], "env": "ENV_1"},
            {"kind": "tap_element", "select": {"label": "Email"},
             "matched": {"label": "Email", "x": 100, "y": 200}},
            {"kind": "type_text", "text": "TEXT_1", "chars": len(SECRET),
             "field": {"identifier": "email"}},
            {"kind": "open_url", "url": "URL_1", "url_shown": "x://a?token=[hidden]",
             "bundle_id": "com.x"},
            {"kind": "press_button", "button": "home"},
            {"kind": "terminate_app", "bundle_id": "com.x"},
        )
        result, _ = await _replay(_controller(), path=path, params={
            "ENV_1": json.dumps({"TOKEN": "env-secret"}), "TEXT_1": SECRET,
            "URL_1": "x://a?token=url-secret"})

        assert result["outcome"] == "passed"
        assert result["steps_run"] == result["steps_total"] == 6
        assert [n for n, _ in calls if n != "wait_for_element"] == [
            "launch_app", "tap_element", "type_text", "open_url", "press_button",
            "terminate_app"]
        bodies = dict((n, b) for n, b in calls if n != "wait_for_element")
        assert bodies["launch_app"]["env"] == {"TOKEN": "env-secret"}
        assert bodies["tap_element"]["label"] == "Email"
        assert bodies["type_text"] == {"text": SECRET, "udid": UDID, "identifier": "email"}
        assert bodies["open_url"]["url"] == "x://a?token=url-secret"
        assert all(b["udid"] == UDID for b in bodies.values())

    async def test_no_value_is_in_the_answer(self, calls):
        path = _path({"kind": "type_text", "text": "TEXT_1", "chars": 3})
        result, _ = await _replay(_controller(), path=path, params={"TEXT_1": SECRET})
        assert SECRET not in json.dumps(result)

    async def test_an_element_step_waits_for_its_element_first(self, calls):
        """A replay runs faster than the agent did: a tap sent while its screen
        is still arriving fails for no reason the app has."""
        path = _path({"kind": "tap_element", "select": {"element_type": "Button",
                                                        "label": "Go", "value": "1"}})
        await _replay(_controller(), path=path, wait_s=3)
        (name, wait), (tapped, _) = calls
        assert (name, tapped) == ("wait_for_element", "tap_element")
        assert wait == {"label": "Go", "type": "Button", "condition": "exists",
                        "timeout": 3.0, "udid": UDID}

    async def test_a_recording_id_replays_with_its_own_values(self, calls, tmp_path,
                                                             monkeypatch):
        (tmp_path / recording_mod.EVENTS).write_text("")
        (tmp_path / recording_mod.PARAMS).write_text(json.dumps(
            {"TEXT_1": {"ref": "v-1", "value": SECRET}}))
        rec = SimpleNamespace(id="rec_000000000000", dir=tmp_path)
        monkeypatch.setattr("server.api.recordings._own_recording", lambda r, i: rec)
        monkeypatch.setattr(path_mod, "export", lambda d, live: _path(
            {"kind": "type_text", "text": "TEXT_1", "chars": 3}))
        result, _ = await _replay(_controller(), recording_id="rec_000000000000")
        assert result["outcome"] == "passed"
        assert calls[-1][1]["text"] == SECRET

    async def test_allow_gaps_reports_each_gap_where_it_was_passed(self, calls):
        path = _path({"kind": "tap", "x": 1, "y": 2}, {"kind": "tap", "x": 3, "y": 4},
                     complete=False, gaps=[
                         {"at": "2026-12-02T10:00:01.500000+00:00", "action": "set_location"},
                         {"from": "2026-12-02T10:00:09+00:00", "to": None, "why": "dropped"}])
        result, _ = await _replay(_controller(), path=path, allow_gaps=True)
        assert [(g.get("action"), g["before_step"]) for g in result["gaps_passed"]] == [
            ("set_location", 2), (None, None)]


class TestADivergence:
    async def test_it_stops_at_the_step_and_says_what_was_in_front(self, calls, monkeypatch):
        monkeypatch.setattr(device_ui, "tap_element", calls.fake("tap_element", HTTPException(
            404, detail={"status": "not_found", "message": "no Save", "big": "x" * 10})))
        path = _path(
            {"kind": "launch_app", "bundle_id": "com.x"},
            {"kind": "tap_element", "select": {"label": "Save"},
             "matched": {"label": "Save", "x": 100, "y": 200}},
            {"kind": "press_button", "button": "home"},
        )
        result, request = await _replay(_controller(), path=path)

        assert result["outcome"] == "diverged" and result["steps_run"] == 1
        assert "press_button" not in [n for n, _ in calls]
        d = result["divergence"]
        assert (d["n"], d["kind"], d["status_code"]) == (2, "tap_element", 404)
        assert d["answer"] == {"status": "not_found", "message": "no Save"}
        assert d["screen"]["screen_title"] == "Settings"
        assert d["app"] == {"expected": "com.x", "front": "Springboard", "in_front": False,
                            "running": True}
        assert d["at_point"]["elements"] == [
            {"type": "Button", "label": "Other", "identifier": "other.id"},
            {"type": "Button", "label": "Big"}]
        assert result["screenshot_url"] == f"/api/v1/replays/{result['replay_id']}/screenshot"
        served = await replays_api.replay_screenshot(request, result["replay_id"])
        assert served.body == b"PNG-BYTES"

    async def test_a_steps_disconnect_ends_the_replay_rather_than_diverging(
            self, calls, monkeypatch):
        """A step's own guard can see the caller leave before the replay's
        does. Read as a divergence, the replay went on to report a result to
        nobody and logged itself `ok` (#848)."""
        from server.api.actions import CLIENT_DISCONNECTED
        monkeypatch.setattr(device_ui, "tap_element", calls.fake("tap_element", HTTPException(
            CLIENT_DISCONNECTED, detail="tap_element cancelled: client disconnected")))
        path = _path(
            {"kind": "tap_element", "select": {"label": "Save"},
             "matched": {"label": "Save", "x": 100, "y": 200}},
            {"kind": "press_button", "button": "home"},
        )
        with pytest.raises(HTTPException) as excinfo:
            await _replay(_controller(), path=path)

        assert excinfo.value.status_code == CLIENT_DISCONNECTED
        assert "press_button" not in [n for n, _ in calls]

    async def test_an_ambiguous_answer_is_a_divergence_though_it_is_a_200(self, calls,
                                                                          monkeypatch):
        monkeypatch.setattr(device_ui, "tap_element", calls.fake(
            "tap_element", {"status": "ambiguous", "matches": [1, 2]}))
        path = _path({"kind": "tap_element", "select": {"label": "Row"}})
        result, _ = await _replay(_controller(), path=path)
        assert result["outcome"] == "diverged"
        assert result["divergence"]["answer"]["matches"] == [1, 2]

    @pytest.mark.parametrize("width, height", [(375.0, 667.0), (375.0, 852.0),
                                               (393.0, 932.0)])
    async def test_a_coordinate_step_on_another_screen_size_is_not_tapped(
            self, calls, width, height):
        path = _path({"kind": "tap", "x": 10, "y": 20,
                      "screen": {"width": width, "height": height}})
        result, _ = await _replay(_controller(), path=path)
        assert result["outcome"] == "diverged"
        assert f"{width}x{height}" in result["divergence"]["reason"]
        assert [n for n, _ in calls] == []

    async def test_a_screen_size_that_cannot_be_read_is_not_a_match(self, calls):
        """Could not tell is not "the same size"."""
        controller = _controller(get_ui_elements=_reader(app_frame=None))
        path = _path({"kind": "tap", "x": 10, "y": 20,
                      "screen": {"width": 393.0, "height": 852.0}})
        result, _ = await _replay(controller, path=path)
        assert result["outcome"] == "diverged"
        assert "could not be read" in result["divergence"]["reason"]
        assert [n for n, _ in calls] == []

    async def test_the_size_is_read_fresh_not_the_one_last_kept(self, calls):
        """A device rotated since quern's last read still has the old size
        kept: that one would match, and the tap would land elsewhere
        (CodeRabbit, #845)."""
        controller = _controller(get_ui_elements=_reader(app_frame=(852.0, 393.0)))
        assert controller._screen_bounds[UDID][2:] == (393.0, 852.0)
        path = _path({"kind": "tap", "x": 10, "y": 20,
                      "screen": {"width": 393.0, "height": 852.0}})
        result, _ = await _replay(controller, path=path)
        assert result["outcome"] == "diverged"
        assert "852.0x393.0" in result["divergence"]["reason"]
        assert [n for n, _ in calls] == []

    async def test_a_refused_field_says_where_never_what(self, calls, monkeypatch):
        """pydantic's message carries the input it refused: for a launch, the
        environment the recording kept by name (CodeRabbit, #845). The real
        LaunchAppRequest refuses a name with '=' in it."""
        logged = []
        monkeypatch.setattr(replays_api.logger, "exception",
                            lambda *a, **k: logged.append(a))
        path = _path({"kind": "launch_app", "bundle_id": "com.x", "env": "ENV_1"})
        result, _ = await _replay(_controller(), path=path,
                                  params={"ENV_1": json.dumps({"T=": SECRET})})
        d = result["divergence"]
        assert d["reason"] == "the step's fields were refused"
        assert d["errors"][0]["loc"] == ["env"]
        assert SECRET not in json.dumps(result)
        assert logged == []
        assert [n for n, _ in calls] == []

    async def test_a_step_that_recorded_no_size_runs_unchecked(self, calls):
        path = _path({"kind": "tap", "x": 10, "y": 20},
                     {"kind": "tap", "x": 1, "y": 2, "screen": {"width": 393.0,
                                                                "height": 852.0}})
        result, _ = await _replay(_controller(), path=path)
        assert result["outcome"] == "passed"
        assert [r.get("screen_checked") for r in result["results"]] == [None, True]

    async def test_a_report_that_cannot_be_read_says_so(self, calls, monkeypatch):
        monkeypatch.setattr(device_ui, "press_button", calls.fake(
            "press_button", HTTPException(500, detail="gone")))
        controller = _controller(
            _foreground_app=AsyncMock(side_effect=RuntimeError("no tree")),
            screenshot=AsyncMock(side_effect=RuntimeError("no screen")))
        result, request = await _replay(controller, path=_path(
            {"kind": "press_button", "button": "home"}))
        d = result["divergence"]
        assert "no tree" in d["app"]["error"]
        assert "no screen" in d["screenshot_error"]
        assert result["screenshot_url"] is None
        with pytest.raises(HTTPException) as e:
            await replays_api.replay_screenshot(request, result["replay_id"])
        assert e.value.status_code == 404


class TestTheRoute:
    async def test_a_refusal_is_a_400_and_runs_nothing(self, calls):
        with pytest.raises(HTTPException) as e:
            await _replay(_controller(), path=_path({"kind": "gesture"}))
        assert e.value.status_code == 400
        assert calls == []

    def test_one_source_only(self):
        with pytest.raises(ValueError):
            PathReplayRequest()
        with pytest.raises(ValueError):
            PathReplayRequest(recording_id="rec_000000000000", path={})
        with pytest.raises(ValueError):
            PathReplayRequest(recording_id="rec_000000000000", params_file="/x")

    async def test_another_principals_screenshot_reads_as_missing(self, calls, monkeypatch):
        monkeypatch.setattr(device_ui, "press_button", calls.fake(
            "press_button", HTTPException(500, detail="gone")))
        result, request = await _replay(_controller(), path=_path(
            {"kind": "press_button", "button": "home"}))
        token = principal_mod.set_principal(principal_mod.client("someone"))
        try:
            with pytest.raises(HTTPException) as e:
                await replays_api.replay_screenshot(request, result["replay_id"])
        finally:
            principal_mod.reset_principal(token)
        assert e.value.status_code == 404

    def test_only_the_newest_are_kept(self):
        store = replay_mod.ReplayStore(kept=2)
        for i in range(3):
            store.put(f"rep_{i}", replay_mod.Kept(result={}, principal="owner"))
        assert store.get("rep_0") is None and store.get("rep_2") is not None


class TestARecordingOfAReplay:
    def test_the_replay_entry_is_neither_step_nor_gap(self, tmp_path):
        """Its steps are their own entries; the replay itself is not something
        a replay would do."""
        def line(action, step=None):
            data = {"id": action, "timestamp": "2026-12-02T10:00:01+00:00",
                    "message": action, "source": "server", "action": action,
                    "outcome": "ok", "udid": UDID, "category": "device.action"}
            if step:
                data["step"] = step
            return recording_mod._line("action", data)

        (tmp_path / recording_mod.EVENTS).write_text("\n".join([
            recording_mod._line("started", recording_id="rec_x", udid=UDID),
            line("tap", steps_mod.step("tap", x=1, y=2)),
            line("replay_path"),
            recording_mod._line("stopped")]) + "\n")
        path = path_mod.export(tmp_path)
        assert [s["kind"] for s in path["steps"]] == ["tap"]
        assert path["gaps"] == [] and path["complete"] is True
