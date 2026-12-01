"""A flight-recorder profile: `xctrace record --window` (#616).

xctrace keeps only the end of a windowed recording -- measured on Xcode 27.2,
windows of 5 and 10 s kept 9.8 and 17.2 s of a 30 s run, ending at the stop,
with the trace's times starting again from zero -- and exits 54 when its time
limit ends it, after saving. So a windowed profile may run far longer than an
unwindowed one, and its summary says what was kept and where its times count
from.
"""

import json
from pathlib import Path

import pytest

from server.profiling import manager as manager_mod
from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import PHONE, SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture


def _argv(profile) -> list[str]:
    return (profile.dir / "record-argv").read_text().split("\n")


class TestTheCommand:
    def test_a_window_is_asked_of_xctrace(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 1800,
                                Path("/p/profile.trace"), "com.x", window_s=10)
        i = cmd.index("--window")
        assert cmd[i + 1] == "10s" and cmd[cmd.index("--time-limit") + 1] == "1800s"
        assert i < cmd.index("--launch")                 # an option of record, not of the app

    def test_none_is_not(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x")
        assert "--window" not in cmd


class TestTheManager:
    async def test_a_windowed_profile_runs_long_and_says_what_it_kept(self, state, monkeypatch):
        monkeypatch.setenv("FAKE_XCTRACE_SCALE", "0.0005")      # 1800 s is 0.9 s
        m = _manager()
        profile, _ = await _start(m, limit=1800, window_s=10)
        done = await _finished(profile)
        # xctrace exits 54 when the time limit ends a windowed recording; the
        # trace it saved is still the result.
        assert (done.state, done.stop_reason, done.error) == ("finished", "time_limit", None)
        argv = _argv(done)
        assert argv[argv.index("--window") + 1] == "10s"
        window = done.summary()["window"]
        assert window["window_s"] == 10
        assert window["kept_s"] == done.summary()["duration_s"] is not None
        assert "10 to 20 s" in window["note"] and "time_start_s" in window["note"]
        assert done.record()["window_s"] == 10 and done.view()["window_s"] == 10

    async def test_an_unwindowed_profile_has_no_window(self, state):
        m = _manager()
        profile, _ = await _start(m, limit=10)
        done = await _finished(profile)
        assert "window" not in done.summary() and done.window_s is None
        assert "--window" not in _argv(done)

    async def test_the_window_survives_a_restart(self, state, monkeypatch):
        monkeypatch.setenv("FAKE_XCTRACE_SCALE", "0.0005")
        first = _manager()
        profile, _ = await _start(first, limit=600, window_s=30)
        await _finished(profile)
        second = _manager()
        await second.resume()
        assert second.get(profile.id).window_s == 30

    async def test_a_record_from_before_windows_still_loads(self, state):
        first = _manager()
        profile, _ = await _start(first, limit=10)
        await _finished(profile)
        path = state / "profiles" / "profiles.json"
        record = json.loads(path.read_text())
        for entry in record["profiles"]:
            del entry["window_s"]
        path.write_text(json.dumps(record))
        second = _manager()
        await second.resume()
        assert second.get(profile.id).window_s is None

    @pytest.mark.parametrize("limit,window,says", [
        (301, None, "up to 1800 with window_s"),      # the way to a longer one is named
        (1801, 10, "1 to 1800"),
        (30, 4, "window_s must be 5 to 60"),
        (30, 61, "window_s must be 5 to 60"),
        (10, 10, "must be shorter than time_limit_s"),   # it would keep everything
        (10, 60, "must be shorter than time_limit_s"),
    ])
    async def test_limits(self, state, limit, window, says):
        m = _manager()
        with pytest.raises(ProfileError, match=says) as e:
            await _start(m, limit=limit, window_s=window)
        assert e.value.status == 400 and m.list() == [] and SIM not in m._active

    async def test_android_is_refused_before_anything_runs(self, state):
        m = _manager()
        m.adb = "adb"           # past "no adb": the window is what is refused
        with pytest.raises(ProfileError, match="iOS only") as e:
            await _start(m, udid="emulator-5554", platform="android", window_s=10)
        assert e.value.status == 422 and m.list() == []
        assert not (state / "profiles").exists() or not any((state / "profiles").iterdir())

    async def test_the_launch_preset_is_refused(self, state):
        # A launch is at the start of the recording, and a window keeps its end:
        # the summary would say no launch was recorded when the window dropped it.
        m = _manager()
        with pytest.raises(ProfileError, match="launch preset") as e:
            await _start(m, udid=PHONE, platform="device", preset="launch", limit=600,
                         window_s=10)
        assert e.value.status == 400 and m.list() == [] and PHONE not in m._active

    def test_the_bounds_are_what_was_decided(self):
        assert (manager_mod.WINDOW_MIN_S, manager_mod.WINDOW_MAX_S) == (5, 60)
        assert (manager_mod.TIME_LIMIT_MAX_S, manager_mod.WINDOWED_TIME_LIMIT_MAX_S) == (300, 1800)


class TestTheRoute:
    async def test_a_windowed_start_says_what_it_keeps(self, app, monkeypatch):  # noqa: F811
        monkeypatch.setenv("FAKE_XCTRACE_SCALE", "0.0005")
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "time_limit_s": 1800, "window_s": 15})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["window_s"] == 15 and "15 to 30 s" in body["keeps"]
            await _finished(app.state.profiles.get(body["id"]))
            got = (await http.get(f"/api/v1/profiles/{body['id']}")).json()
            assert got["summary"]["window"]["window_s"] == 15

    async def test_an_unwindowed_start_says_nothing_of_keeping(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com.x", "udid": SIM,
                                                          "time_limit_s": 10})
            body = r.json()
            assert "keeps" not in body and body["window_s"] is None
            await _finished(app.state.profiles.get(body["id"]))

    @pytest.mark.parametrize("extra,says", [
        ({"time_limit_s": 301}, "needs window_s"),
        ({"time_limit_s": 1801, "window_s": 10}, "less than or equal to 1800"),
        ({"window_s": 4}, "greater than or equal to 5"),
        ({"window_s": 61}, "less than or equal to 60"),
        ({"udid": "emulator-5554", "window_s": 10}, "iOS only"),
    ])
    async def test_refusals(self, app, extra, says):  # noqa: F811
        app.state.profiles.adb = "adb"
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles",
                                json={"bundle_id": "com.x", "udid": SIM, **extra})
        assert r.status_code == 422 and says in r.text, r.text
        assert app.state.profiles.list() == []

