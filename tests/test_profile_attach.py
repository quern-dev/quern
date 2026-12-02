"""Profiling an app already running: `xctrace record --attach` (#616).

Measured on Xcode 27.2: on an iOS 27.2 simulator xctrace attached by pid and
by name, recorded, and left the app running at the stop. On an iPhone 11
(iOS 27.2.1) it answered "Cannot find process" within a second for a running
app's pid and its name alike, as #245 found, so attach is simulators only.
"""

import asyncio
from pathlib import Path

import pytest

from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import PHONE, SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture


def _argv(profile) -> list[str]:
    return (profile.dir / "record-argv").read_text().split("\n")


def _finds(pid):
    asked = []

    async def find_pid(udid, bundle_id):
        asked.append((udid, bundle_id))
        if isinstance(pid, Exception):
            raise pid
        return pid
    find_pid.asked = asked
    return find_pid


class TestTheCommand:
    def test_attach_replaces_the_launch(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x", attach_pid=4236)
        assert cmd[-2:] == ["--attach", "4236"]
        assert "--launch" not in cmd and "com.x" not in cmd

    def test_without_it_xctrace_launches(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x")
        assert cmd[-3:] == ["--launch", "--", "com.x"] and "--attach" not in cmd


class TestTheManager:
    async def test_it_attaches_to_the_running_pid(self, state):
        m = _manager()
        find = _finds(4236)
        profile, _ = await _start(m, attach=True, find_pid=find)
        done = await _finished(profile)
        assert done.state == "finished", done.error
        argv = _argv(done)
        assert argv[argv.index("--attach") + 1] == "4236" and "--launch" not in argv
        assert find.asked == [(SIM, "com.quern.probe")]
        assert done.record()["attached_pid"] == 4236 and done.view()["attached_pid"] == 4236

    async def test_the_pid_survives_a_restart(self, state):
        first = _manager()
        profile, _ = await _start(first, attach=True, find_pid=_finds(77))
        await _finished(profile)
        second = _manager()
        await second.resume()
        assert second.get(profile.id).attached_pid == 77

    async def test_an_app_that_is_not_running_is_a_409(self, state):
        m = _manager()
        with pytest.raises(ProfileError, match="not running .*launch_app") as e:
            await _start(m, attach=True, find_pid=_finds(None))
        assert e.value.status == 409 and m.list() == [] and SIM not in m._active

    async def test_a_lookup_that_fails_says_so(self, state):
        m = _manager()
        with pytest.raises(ProfileError, match="could not tell whether") as e:
            await _start(m, attach=True, find_pid=_finds(RuntimeError("launchctl broke")))
        assert e.value.status == 502 and "launchctl broke" in str(e.value)
        assert m.list() == [] and SIM not in m._active

    @pytest.mark.parametrize("kw, status, words", [
        ({"udid": PHONE, "platform": "device"}, 422, "Cannot find process"),
        ({"udid": "emulator-5554", "platform": "android"}, 422, "never relaunches"),
        ({"preset": "launch"}, 400, "launch preset"),
        ({"env": {"FLAG": "1"}}, 400, "env does not go with attach"),
    ])
    async def test_what_it_cannot_do_is_refused_before_asking(self, state, kw, status, words):
        m = _manager()
        m.adb = "adb"
        find = _finds(4236)
        with pytest.raises(ProfileError, match=words) as e:
            await _start(m, attach=True, find_pid=find, **kw)
        assert e.value.status == status and m.list() == [] and find.asked == []

    async def test_two_attaches_at_once_are_one_profile(self, state):
        # The lookup awaits a subprocess: the second start must find the
        # simulator taken, not pass the check while the first is looking (review).
        m = _manager()
        go = asyncio.Event()

        async def slow_find(udid, bundle_id):
            await go.wait()
            return 4236
        first = asyncio.create_task(_start(m, attach=True, find_pid=slow_find))
        await asyncio.sleep(0)
        try:
            with pytest.raises(ProfileError, match="already being profiled") as e:
                # Bounded: without the claim this start waits on the lookup too.
                await asyncio.wait_for(_start(m, attach=True, find_pid=slow_find), 5)
        finally:
            go.set()
        assert e.value.status == 409
        profile, _ = await first
        assert [p.id for p in m.list()] == [profile.id] and m._active[SIM] == profile.id
        await _finished(profile)
        assert SIM not in m._active

    async def test_one_profiles_end_does_not_free_anothers_claim(self, state):
        m = _manager()
        profile, _ = await _start(m)
        m._active[SIM] = "prof_someone_else"
        await _finished(profile)
        assert m._active[SIM] == "prof_someone_else"

    async def test_no_lookup_is_a_503(self, state):
        with pytest.raises(ProfileError, match="not available") as e:
            await _start(_manager(), attach=True)
        assert e.value.status == 503


class TestTheRoute:
    async def test_the_answer_says_it_was_not_relaunched(self, app, monkeypatch):  # noqa: F811
        async def running_pid(udid, bundle_id):
            return 4236
        monkeypatch.setattr(app.state.device_controller.simctl, "running_pid", running_pid)
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com.x", "udid": SIM,
                                                          "attach": True})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["attached_pid"] == 4236
            assert any("not relaunched" in n and "4236" in n for n in body["notes"])
            assert not any("terminates it" in n for n in body["notes"])
            await _finished(app.state.profiles.get(body["id"]))

    async def test_a_launched_profile_still_says_it_relaunches(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com.x", "udid": SIM})
            assert r.status_code == 200, r.text
            assert r.json()["attached_pid"] is None
            assert any("terminates it" in n for n in r.json()["notes"])
            await _finished(app.state.profiles.get(r.json()["id"]))
