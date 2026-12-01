"""Environment variables for the app a profile launches: `xctrace record --env` (#616).

Measured on Xcode 27.2 with the Leaks template: `--env MallocStackLogging=1`
reached the probe (each leaked ProbeLeakNode grew from 32 to 48 bytes) and
gave no stacks the profile lacked: Allocations records every allocation's stack
itself. So env is for the app's own switches. Its values are kept out of the
profile's record, which is shown, but not out of the trace: xctrace writes the
launch environment into it (measured: `export --toc` prints each one), so the
docs say not to pass secrets.
"""

import json
from pathlib import Path

import pytest

from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture


def _argv(profile) -> list[str]:
    return (profile.dir / "record-argv").read_text().split("\n")


def _envs(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]


class TestTheCommand:
    def test_each_variable_is_its_own_argument_before_the_launch(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x",
                                env={"FLAG": "on", "QUERY": "a=b c"})
        assert _envs(cmd) == ["FLAG=on", "QUERY=a=b c"]   # a value keeps its = and spaces
        assert max(i for i, a in enumerate(cmd) if a == "--env") < cmd.index("--launch")

    @pytest.mark.parametrize("env", [None, {}])
    def test_none_sets_nothing(self, env):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x", env=env)
        assert "--env" not in cmd


class TestTheManager:
    async def test_the_names_are_kept_and_the_values_are_not(self, state):
        m = _manager()
        profile, _ = await _start(m, env={"TOKEN": "s3cret", "FLAG": "1"})
        done = await _finished(profile)
        assert done.state == "finished"
        assert sorted(_envs(_argv(done))) == ["FLAG=1", "TOKEN=s3cret"]
        assert done.record()["env_names"] == ["FLAG", "TOKEN"]
        assert done.view()["env_names"] == ["FLAG", "TOKEN"]
        assert "s3cret" not in json.dumps(done.view())
        stored = list(state.rglob("*.json"))
        assert any("env_names" in p.read_text() for p in stored)  # the record was written
        for path in stored:
            assert "s3cret" not in path.read_text(), path

    async def test_the_names_survive_a_restart(self, state):
        first = _manager()
        profile, _ = await _start(first, env={"FLAG": "1"})
        await _finished(profile)
        second = _manager()
        await second.resume()
        again = second.get(profile.id)
        assert again.env_names == ["FLAG"] and again.env is None

    async def test_without_env_there_are_no_names(self, state):
        m = _manager()
        done = await _finished((await _start(m))[0])
        assert done.env_names is None and "--env" not in _argv(done)

    async def test_android_is_refused_before_anything_runs(self, state):
        m = _manager()
        m.adb = "adb"           # past "no adb": the env is what is refused
        with pytest.raises(ProfileError, match="env is iOS only") as e:
            await _start(m, udid="emulator-5554", platform="android", env={"FLAG": "1"})
        assert e.value.status == 422 and m.list() == []
        assert not (state / "profiles").exists() or not any((state / "profiles").iterdir())


class TestTheRoute:
    async def test_a_start_with_env_shows_its_names(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "env": {"FLAG": "on"}})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["env_names"] == ["FLAG"]
            assert '"FLAG": "on"' not in r.text and "FLAG=on" not in r.text
            done = await _finished(app.state.profiles.get(body["id"]))
            assert _envs(_argv(done)) == ["FLAG=on"]

    @pytest.mark.parametrize("env", [
        {"1FLAG": "x"},             # starts with a digit
        {"A-B": "x"},               # not a shell name
        {"A=B": "x"},               # would split into another name and value
        {"": "x"},
        {"FLAG": "x\0y"},           # cannot be an argument
        {"FLAG": "x" * 4097},
        {f"V{i}": "x" for i in range(33)},
    ])
    async def test_what_cannot_be_set_is_refused(self, app, env):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "env": env})
        assert r.status_code == 422, r.text
        assert app.state.profiles.list() == []


SECRET = "zz-s3cret-zz"


class TestARefusalShowsNoValue:
    """A 422 echoes what it refused, and an env value may be a token
    (CodeRabbit on #839): every refusal hides them, however it was refused."""

    @pytest.mark.parametrize("body", [
        {"env": {"TOKEN": SECRET, "BAD-NAME": "x"}},          # one bad name: the whole env
        {"env": {"TOKEN": SECRET}, "time_limit_s": 301},       # the model's own check: the body
        {"env": {"TOKEN": SECRET * 400}},                      # the value itself refused
        {"env": {f"V{i}": SECRET for i in range(33)}},         # too many
        {"env": {"TOKEN": SECRET, "N": 5}},                    # one not a string
    ])
    async def test_start_profile(self, app, body):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com.x", "udid": SIM,
                                                          **body})
        assert r.status_code == 422, r.text
        assert SECRET not in r.text
        assert "[hidden]" in r.text          # the refusal still says where it was

    @pytest.mark.parametrize("body", [
        [{"bundle_id": "com.x", "env": {"TOKEN": SECRET}}],              # a list for a body
        [[{"env": {"TOKEN": SECRET}}]],                                  # nested deeper
        "TOKEN=" + SECRET,                                               # not an object at all
    ])
    async def test_a_body_of_another_shape(self, app, body):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json=body)
        assert r.status_code == 422, r.text
        if isinstance(body, list):
            assert SECRET not in r.text and "[hidden]" in r.text

    @pytest.mark.parametrize("route, extra", [
        ("/api/v1/profiles", {"udid": SIM}), ("/api/v1/device/app/launch", {})])
    @pytest.mark.parametrize("name", [f"TOKEN={SECRET}", f"TOKEN {SECRET}"])
    async def test_a_value_written_into_the_name(self, app, route, extra, name):  # noqa: F811
        # The obvious mistake: the variable as one string (review on #839).
        if route.endswith("/launch") and "=" not in name:
            pytest.skip("launch_app accepts any name without = or NUL")
        async with _client(app) as http:
            r = await http.post(route, json={"bundle_id": "com.x", **extra,
                                             "env": {name: "x"}})
        assert r.status_code == 422, r.text
        assert SECRET not in r.text and "TOKEN" in r.text     # still says which one

    async def test_launch_app(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/device/app/launch", json={
                "bundle_id": "com.x", "env": {"TOKEN": SECRET, "A=B": "x"}})
        assert r.status_code == 422, r.text
        assert SECRET not in r.text

    async def test_other_refusals_still_echo_their_input(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com x", "udid": SIM})
        assert r.status_code == 422 and "com x" in r.text
