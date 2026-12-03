"""A stripped build's own frames, named from its dSYM (#616 item 4).

Measured on Xcode 27.2: a stripped build of the probe app whose dSYM
Spotlight had not indexed recorded every one of its own frames as a bare
address, on an iOS 27.2 simulator and an iPhone 11 alike; with the dSYM
indexed, xctrace named all 41 itself. `xctrace symbolicate` afterwards named
18 of 48. The fixtures are that recording (sim-stripped-*), and
sim-stripped-atos.json is what atos answered for its frames from the real
dSYM, so the fake runner here answers as atos did.
"""

import json
import re
import uuid
from pathlib import Path

import pytest

from server.profiling import symbols
from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from server.sources.symbolicate import SymbolFinder
from tests.test_macho import thin
from tests.test_profiles import _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture

FIXTURES = Path(__file__).parent / "fixtures" / "profiles"
UUID = "BD8AEDD2-A55D-30FE-949E-324320EC33FB"
ATOS = json.loads((FIXTURES / "sim-stripped-atos.json").read_text())
HANGS = ("stripped,toc=sim-stripped-toc,hangs=sim-stripped-potential-hangs,"
         "triage=sim-stripped-triage")
MEMORY = "stripped,toc=sim-stripped-memory-toc"


def _text(name: str) -> str:
    return (FIXTURES / name).read_text()


def dsym(where: Path, uid: str = UUID, name: str = "QuernProbeScene") -> Path:
    """A dSYM whose DWARF carries `uid`, as dsymutil lays one out."""
    bundle = where / f"{name}.dSYM"
    dwarf = bundle / "Contents" / "Resources" / "DWARF"
    dwarf.mkdir(parents=True)
    (dwarf / name).write_bytes(thin(uuid.UUID(uid)))
    return bundle


def runner(spotlight: list[str] = (), atos=None):
    """atos and mdfind as measured; `atos` replaces atos's answer."""
    calls = []

    async def run(argv):
        calls.append(argv)
        if argv[0] == "mdfind":
            return 0, "".join(f"{h}\n" for h in spotlight), ""
        assert argv[:2] == ["xcrun", "atos"], argv
        if atos is not None:
            return await atos(argv)
        at = argv.index("-l")
        table = ATOS[argv[at + 1]]
        return 0, "".join(f"{table.get(a, a)}\n" for a in argv[at + 2:]), ""
    run.calls = calls
    run.atos = lambda: [c for c in calls if c[:2] == ["xcrun", "atos"]]
    return run


def _wired(m, run, tmp_path):
    m.symbol_finder = SymbolFinder(records_root=tmp_path / "no-records", run=run)
    m.symbol_run = run
    return m


@pytest.fixture
def mode(monkeypatch):
    def set_mode(value: str) -> None:
        monkeypatch.setenv("FAKE_XCTRACE_MODE", value)
    return set_mode


class TestFindingTheFrames:
    def test_the_apps_image_is_read_from_the_export(self):
        image, ids = symbols.app_image(_text("sim-stripped-time-profile.xml"))
        assert image == symbols.AppImage("QuernProbeScene", UUID, 0x10220c000)
        assert len(symbols.bare_in_xml(_text("sim-stripped-time-profile.xml"), ids)) == 38

    def test_a_named_build_has_no_bare_frames(self):
        text = _text("device-time-profile.xml")
        image, ids = symbols.app_image(text)
        assert image is not None and symbols.bare_in_xml(text, ids) == set()

    def test_another_binarys_bare_frame_is_not_the_apps(self):
        text = _text("sim-stripped-time-profile.xml")
        image, ids = symbols.app_image(text)
        every = {int(a, 16) for a in re.findall(r'<frame id="\d+" name="(0x[0-9a-f]+)"', text)}
        assert every - symbols.bare_in_xml(text, ids)      # dyld_sim's, unnamed too

    def test_named_frames_merge_into_their_function(self):
        text = _text("sim-stripped-time-profile.xml")
        image, ids = symbols.app_image(text)
        table = ATOS[hex(image.load)]
        names = {int(a, 16): line.split(" (in ")[0] for a, line in table.items()}
        bare = xt.parse_time_profile(text, "QuernProbeScene")
        named = xt.parse_time_profile(symbols.name_xml(text, ids, names), "QuernProbeScene")
        assert all(symbols.is_bare(f["function"]) for f in bare["top_app_functions"])
        assert not any(symbols.is_bare(f["function"]) for f in named["top_app_functions"])
        assert named["samples"] == bare["samples"]
        assert sum(f["samples"] for f in named["top_app_functions"]) >= sum(
            f["samples"] for f in bare["top_app_functions"])

    def test_a_name_is_escaped_into_the_xml(self):
        text = _text("sim-stripped-time-profile.xml")
        image, ids = symbols.app_image(text)
        hottest = xt.parse_time_profile(text, "QuernProbeScene")["top_app_functions"][0]
        one = int(hottest["function"], 16)
        named = symbols.name_xml(text, ids, {one: 'f<T>(_: "a" & b)'})
        tp = xt.parse_time_profile(named, "QuernProbeScene", top=50)
        assert 'f<T>(_: "a" & b)' in {f["function"] for f in tp["top_app_functions"]}

    def test_a_stack_line_keeps_its_binary(self):
        image = symbols.AppImage("QuernProbeScene", UUID, 0x10220c000)
        line = "0x10222b0e4 (QuernProbeScene +0x1f0ff)"
        assert symbols.bare_in_text(line, image) == {0x10222b0e4}
        assert symbols.name_text(line, image, {0x10222b0e4: "main"}) == "main (QuernProbeScene)"
        other = "0x1c52e82bc (UIKitCore +0x17f131f)"
        assert symbols.name_text(other, image, {0x1c52e82bc: "x"}) == other


class TestTheDsym:
    async def _namer(self, tmp_path, dsym_path=None, run=None, spotlight=()):
        run = run or runner(spotlight)
        image = symbols.AppImage("QuernProbeScene", UUID, 0x10220c000)
        finder = SymbolFinder(records_root=tmp_path / "no-records", run=run)
        return symbols.Namer(image, finder, dsym_path, run), run

    async def test_a_dsym_given_names_them(self, tmp_path):
        namer, run = await self._namer(tmp_path, str(dsym(tmp_path)))
        names = await namer.names({0x10222b0e4, 0x10222afa4})
        assert names == {0x10222b0e4: "main", 0x10222afa4: "static UIApplicationDelegate.main()"}
        assert namer.source == "dsym_path" and not any(c[0] == "mdfind" for c in run.calls)

    @pytest.mark.parametrize("given", ["bundle", "dwarf", "folder"])
    async def test_each_way_of_giving_it(self, tmp_path, given):
        bundle = dsym(tmp_path / "deep" / "er")
        path = {"bundle": bundle, "folder": tmp_path,
                "dwarf": bundle / "Contents/Resources/DWARF/QuernProbeScene"}[given]
        namer, _ = await self._namer(tmp_path, str(path))
        assert await namer.names({0x10222b0e4}) == {0x10222b0e4: "main"}

    @pytest.mark.parametrize("given, words", [
        ("other", "a dSYM of another build"), ("missing", "does not exist"),
        ("empty", "has no dSYM under it"), ("others", "none of the 1 dSYMs")])
    async def test_one_that_is_not_this_builds_says_so(self, tmp_path, given, words):
        other = "00000000-0000-0000-0000-000000000001"
        path = {"other": lambda: dsym(tmp_path, other), "missing": lambda: tmp_path / "nope",
                "empty": lambda: tmp_path,
                "others": lambda: dsym(tmp_path / "x", other).parent}[given]()
        namer, run = await self._namer(tmp_path, str(path))
        assert await namer.names({0x10222b0e4}) == {}
        assert words in namer.note and run.atos() == []
        report = namer.report({0x10222b0e4})
        assert report["named"] == 0 and words in report["note"] and UUID in report["note"]

    async def test_spotlight_finds_it_when_none_is_given(self, tmp_path):
        found = dsym(tmp_path)
        namer, run = await self._namer(tmp_path, spotlight=[str(found)])
        assert await namer.names({0x10222b0e4}) == {0x10222b0e4: "main"}
        assert namer.source == "spotlight"
        assert ["mdfind", f"com_apple_xcode_dsym_uuids == {UUID}"] in run.calls

    async def test_none_found_says_what_to_do(self, tmp_path):
        namer, run = await self._namer(tmp_path)
        assert await namer.names({0x10222b0e4}) == {} and run.atos() == []
        note = namer.report({0x10222b0e4})["note"]
        assert "no dSYM" in note and "dsym_path" in note and "Spotlight indexes" in note
        assert UUID in note and "18 of 48" in note and "27.3" in note

    @pytest.mark.parametrize("answer, words", [
        ((1, "", "atos: no such file"), "atos exited 1: atos: no such file"),
        ((0, "main\n", ""), "atos gave 1 lines for 2 addresses"),
        (OSError("Xcode is not installed"), "atos could not run: OSError")])
    async def test_atos_failing_is_said_not_named(self, tmp_path, answer, words):
        async def atos(argv):
            if isinstance(answer, Exception):
                raise answer
            return answer
        namer, _ = await self._namer(tmp_path, str(dsym(tmp_path)), run=runner(atos=atos))
        assert await namer.names({0x10222b0e4, 0x10222afa4}) == {}
        report = namer.report({0x10222b0e4, 0x10222afa4})
        assert report["named"] == 0 and words in report["note"]
        # The dSYM was found: the note says atos failed, not to go find one (review).
        assert "found their dSYM, QuernProbeScene.dSYM, but atos named none" in report["note"]
        assert "Spotlight indexes" not in report["note"] and report["dsym_from"] == "dsym_path"

    async def test_an_address_atos_cannot_name_stays_bare(self, tmp_path):
        namer, _ = await self._namer(tmp_path, str(dsym(tmp_path)))
        names = await namer.names({0x10222b0e4, 0x1})      # atos echoes what it cannot name
        assert names == {0x10222b0e4: "main"}
        report = namer.report({0x10222b0e4, 0x1})
        assert report["named"] == 1 and "named 1 of them" in report["note"]

    async def test_many_go_in_batches_and_each_once(self, tmp_path, monkeypatch):
        monkeypatch.setattr(symbols, "ATOS_BATCH", 10)
        namer, run = await self._namer(tmp_path, str(dsym(tmp_path)))
        wanted = {int(a, 16) for a in ATOS[hex(0x10220c000)]}
        assert len(await namer.names(wanted)) == len(wanted) == 38
        assert len(run.atos()) == 4
        await namer.names(wanted)
        assert len(run.atos()) == 4                         # asked once

    async def test_a_note_names_no_path(self, tmp_path):
        missing = tmp_path / "secret-account" / "MyApp.dSYM"
        namer, _ = await self._namer(tmp_path, str(missing))
        await namer.names({0x10222b0e4})
        note = namer.report({0x10222b0e4})["note"]
        assert "dsym_path MyApp.dSYM does not exist" in note
        assert str(tmp_path) not in note and "secret-account" not in note

    async def test_a_lookup_that_breaks_is_a_note(self, tmp_path, monkeypatch):
        def broken(*_):
            raise PermissionError("Operation not permitted")
        monkeypatch.setattr(symbols, "_dwarf_at", broken)
        namer, _ = await self._namer(tmp_path, str(tmp_path))
        assert await namer.names({0x10222b0e4}) == {}
        assert "could not be looked for: PermissionError" in namer.note


class TestTheSummary:
    async def test_a_stripped_profile_is_named_from_the_dsym_given(self, state, mode, tmp_path):
        mode(HANGS)
        run = runner()
        m = _wired(_manager(), run, tmp_path)
        profile, _ = await _start(m, dsym_path=str(dsym(tmp_path)))
        done = await _finished(profile)
        summary = done.summary()
        assert done.state == "finished", done.error
        top = summary["time_profile"]["top_app_functions"]
        assert top[0]["function"] == "static UIApplicationDelegate.main()"
        assert not any(symbols.is_bare(f["function"]) for f in top)
        [hang] = summary["hangs"]
        assert hang["stack"][:3] == ["main (QuernProbeScene)",
                                     "static AppDelegate.$main() (QuernProbeScene)",
                                     "static UIApplicationDelegate.main() (QuernProbeScene)"]
        sym = summary["symbols"]
        assert sym["uuid"] == UUID and sym["load_address"] == "0x10220c000"
        assert sym["named"] == sym["bare_frames"] == 38 and sym["dsym_from"] == "dsym_path"
        assert "quern named them with atos" in sym["note"]
        # The dSYM's name, never where it is on the server's Mac (review).
        assert sym["dsym"] == "QuernProbeScene.dSYM" and str(tmp_path) not in json.dumps(sym)
        assert len(run.atos()) == 1                  # the hang's frames were in the profile's

    async def test_with_no_dsym_the_frames_stay_bare_and_it_says_why(self, state, mode, tmp_path):
        mode(HANGS)
        run = runner()
        done = await _finished((await _start(_wired(_manager(), run, tmp_path)))[0])
        summary = done.summary()
        assert done.state == "finished"
        assert symbols.is_bare(summary["time_profile"]["top_app_functions"][0]["function"])
        assert summary["hangs"][0]["stack"][0].startswith("0x10222b0e4 (QuernProbeScene")
        assert summary["symbols"]["named"] == 0 and summary["symbols"]["dsym"] is None
        assert "dsym_path" in summary["symbols"]["note"] and run.atos() == []

    async def test_spotlight_is_asked_by_the_builds_uuid(self, state, mode, tmp_path):
        mode(HANGS)
        run = runner(spotlight=[str(dsym(tmp_path))])
        done = await _finished((await _start(_wired(_manager(), run, tmp_path)))[0])
        assert done.summary()["symbols"]["dsym_from"] == "spotlight"
        assert done.summary()["symbols"]["named"] == 38

    async def test_naming_that_breaks_leaves_a_summary(self, state, mode, tmp_path):
        mode(HANGS)

        async def atos(argv):
            raise RuntimeError("atos fell over")
        m = _wired(_manager(), runner(atos=atos), tmp_path)
        done = await _finished((await _start(m, dsym_path=str(dsym(tmp_path))))[0])
        summary = done.summary()
        assert done.state == "finished" and summary["time_profile"]["samples"] == 200
        assert "Naming them failed part way: atos fell over" in summary["symbols"]["note"]

    async def test_a_hangs_frames_are_named_when_the_cpu_samples_were_not_bare(self, tmp_path):
        from server.profiling.manager import _Naming
        text = _text("sim-stripped-time-profile.xml")
        image, ids = symbols.app_image(text)
        every = {int(a, 16): line.split(" (in ")[0] for a, line in ATOS[hex(image.load)].items()}
        named = symbols.name_xml(text, ids, every)       # as a build with symbols records it
        m = _wired(_manager(), runner(), tmp_path)
        naming = _Naming(str(dsym(tmp_path)))
        assert await m._name_xml(naming, named) == named and naming.bare == set()
        stack = xt.parse_heaviest(_text("sim-stripped-calltree.md"), "QuernProbeScene")
        got = await m._name_strings(naming, stack)
        assert got[:2] == ["main (QuernProbeScene)", "static AppDelegate.$main() (QuernProbeScene)"]

    async def test_a_named_build_asks_nothing(self, state, tmp_path):
        run = runner()
        done = await _finished((await _start(_wired(_manager(), run, tmp_path)))[0])
        assert "symbols" not in done.summary() and run.calls == []

    async def test_the_dsym_path_is_kept_across_a_restart(self, state, mode, tmp_path):
        mode(HANGS)
        given = str(dsym(tmp_path))
        profile, _ = await _start(_wired(_manager(), runner(), tmp_path), dsym_path=given)
        await _finished(profile)
        again = _manager()
        await again.resume()
        assert again.get(profile.id).dsym_path == given

    async def test_a_dsym_path_that_is_not_there_is_refused(self, state, tmp_path):
        m = _manager()
        with pytest.raises(ProfileError, match="does not exist") as e:
            await _start(m, dsym_path=str(tmp_path / "gone.dSYM"))
        assert e.value.status == 400 and m.list() == []

    async def test_android_is_refused(self, state, tmp_path):
        m = _manager()
        m.adb = "adb"
        with pytest.raises(ProfileError, match="iOS only") as e:
            await _start(m, udid="emulator-5554", platform="android",
                         dsym_path=str(dsym(tmp_path)))
        assert e.value.status == 422


class TestQueries:
    async def test_a_call_tree_is_named(self, state, mode, tmp_path):
        mode(HANGS)
        run = runner()
        m = _wired(_manager(), run, tmp_path)
        done = await _finished((await _start(m))[0])           # no dSYM: bare
        given = str(dsym(tmp_path))
        bare = await m.query(done, what="show", max_chars=200_000, track="t",
                             detail="calltree", name="Profile")
        assert "0x10222b0e4 (QuernProbeScene +0x1f0ff)" in bare["output"]
        assert bare["symbols"]["named"] == 0
        named = await m.query(done, what="show", max_chars=200_000, track="t",
                              detail="calltree", name="Profile", dsym_path=given)
        assert "|main (QuernProbeScene) <" in named["output"]
        assert "0x10222b0e4" not in named["output"]
        assert named["symbols"]["named"] == named["symbols"]["bare_frames"] == 3

    async def test_a_summary_from_before_is_named_from_the_trace(self, state, mode, tmp_path):
        mode(HANGS)
        m = _wired(_manager(), runner(), tmp_path)
        done = await _finished((await _start(m))[0])
        summary = json.loads(done.summary_file.read_text())
        del summary["symbols"]                                  # as written before #616 item 4
        done.summary_file.write_text(json.dumps(summary))
        held = []
        export = m._export

        async def watched(trace, schema):
            held.append((schema, done.readers))
            return await export(trace, schema)
        m._export = watched
        named = await m.query(done, what="show", max_chars=200_000, track="t",
                              detail="calltree", name="Profile", dsym_path=str(dsym(tmp_path)))
        assert "|main (QuernProbeScene) <" in named["output"]
        assert named["symbols"]["named"] == 3
        # The trace is read again for the app's image, with the profile held,
        # so it cannot be removed to make room meanwhile (review).
        assert held == [("time-profile", 1)] and done.readers == 0

    async def test_leak_stacks_kept_before_are_read_again_once(self, state, mode, tmp_path):
        mode(MEMORY)
        m = _wired(_manager(), runner(), tmp_path)
        done = await _finished((await _start(m, preset="memory"))[0])
        await m.query(done, what="leak_stacks", max_chars=200_000)
        kept = done.dir / "leak-stacks.json"
        old = json.loads(kept.read_text())
        del old["app_image"]                                    # as kept before #616 item 4
        kept.write_text(json.dumps(old))
        exports = done.dir / "exports"
        before = exports.read_text().count("Allocations List")
        named = await m.query(done, what="leak_stacks", max_chars=200_000,
                              dsym_path=str(dsym(tmp_path)))
        assert "DiagViewController.leak()  [QuernProbeScene]" in named["output"]
        assert exports.read_text().count("Allocations List") == before + 1
        await m.query(done, what="leak_stacks", max_chars=200_000)
        assert exports.read_text().count("Allocations List") == before + 1

    async def test_leak_stacks_with_no_app_binary_say_why(self, state, mode, tmp_path,
                                                         monkeypatch):
        mode(MEMORY)
        monkeypatch.setattr(xt, "APP_CONTAINER", "/nowhere/")
        m = _wired(_manager(), runner(), tmp_path)
        done = await _finished((await _start(m, preset="memory"))[0])
        answer = await m.query(done, what="leak_stacks", max_chars=200_000,
                               dsym_path=str(dsym(tmp_path)))
        assert "0x10014b820  [QuernProbeScene]" in answer["output"]
        assert "records no installed app binary" in answer["symbols"]["note"]
        assert json.loads((done.dir / "leak-stacks.json").read_text())["app_image"] is None
        exports = (done.dir / "exports").read_text().count("Allocations List")
        await m.query(done, what="leak_stacks", max_chars=200_000)
        assert (done.dir / "exports").read_text().count("Allocations List") == exports

    async def test_a_named_profiles_answer_is_left_as_it_is(self, state, tmp_path):
        run = runner()
        m = _wired(_manager(), run, tmp_path)
        done = await _finished((await _start(m))[0])
        answer = await m.query(done, what="show", max_chars=200_000, track="t",
                               detail="calltree", name="Profile")
        assert "symbols" not in answer and run.calls == []

    async def test_leak_stacks_name_the_apps_frames(self, state, mode, tmp_path):
        mode(MEMORY)
        run = runner()
        m = _wired(_manager(), run, tmp_path)
        done = await _finished((await _start(m, preset="memory"))[0])
        bare = await m.query(done, what="leak_stacks", max_chars=200_000)
        assert "0x10014b820  [QuernProbeScene]" in bare["output"]
        assert bare["symbols"]["named"] == 0 and "dsym_path" in bare["symbols"]["note"]
        named = await m.query(done, what="leak_stacks", max_chars=200_000,
                              dsym_path=str(dsym(tmp_path)))
        assert "DiagViewController.leak()  [QuernProbeScene]" in named["output"]
        assert "ProbeLeakNode.__allocating_init()  [QuernProbeScene]" in named["output"]
        assert named["symbols"]["named"] == named["symbols"]["bare_frames"]
        kept = json.loads((done.dir / "leak-stacks.json").read_text())
        assert kept["app_image"]["uuid"] == UUID
        assert "DiagViewController.leak()" not in json.dumps(kept)   # kept as read


class TestTheRoutes:
    async def test_a_client_key_may_not_name_a_path(self, app, monkeypatch, tmp_path):  # noqa: F811
        from server import visibility
        from server.api import profiles as route
        monkeypatch.setattr(route.visibility, "current_caller",
                            lambda: visibility.Caller(session="s", principal="client:me"))
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": "C5D36699-A47F-4A03-8D1C-01503E10DD2F",
                "dsym_path": str(tmp_path)})
            assert r.status_code == 403 and "owner key" in r.json()["detail"]

    async def test_a_client_may_not_name_a_path_on_its_own_profile(
            self, app, state, mode, monkeypatch, tmp_path):  # noqa: F811
        from server import visibility
        from server.api import profiles as route
        mode(HANGS)
        m = app.state.profiles
        _wired(m, runner(), tmp_path)
        profile, _ = await _start(m, principal="client:me")
        await _finished(profile)
        params = {"what": "show", "track": "t", "calltree": "Profile",
                  "dsym_path": str(dsym(tmp_path))}
        monkeypatch.setattr(route.visibility, "current_caller",
                            lambda: visibility.Caller(session="s", principal="client:me"))
        async with _client(app) as http:
            q = await http.get(f"/api/v1/profiles/{profile.id}/query", params=params)
            assert q.status_code == 403 and "owner key" in q.json()["detail"]
            del params["dsym_path"]
            assert (await http.get(f"/api/v1/profiles/{profile.id}/query",
                                   params=params)).status_code == 200
        monkeypatch.setattr(route.visibility, "current_caller",
                            lambda: visibility.Caller(session="s", principal="owner"))
        async with _client(app) as http:
            params["dsym_path"] = str(tmp_path / "QuernProbeScene.dSYM")
            q = await http.get(f"/api/v1/profiles/{profile.id}/query", params=params)
            assert q.status_code == 200, q.text
            assert q.json()["symbols"]["named"] == 3

    async def test_the_owner_may(self, app, state, mode, tmp_path):  # noqa: F811
        mode(HANGS)
        app.state.profiles.symbol_finder = SymbolFinder(records_root=tmp_path, run=runner())
        app.state.profiles.symbol_run = runner()
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": "C5D36699-A47F-4A03-8D1C-01503E10DD2F",
                "dsym_path": str(dsym(tmp_path))})
            assert r.status_code == 200, r.text
            done = await _finished(app.state.profiles.get(r.json()["id"]))
            got = (await http.get(f"/api/v1/profiles/{done.id}")).json()
            assert got["summary"]["symbols"]["named"] == 38

    async def test_dsym_path_goes_with_show_or_leak_stacks(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.get("/api/v1/profiles/prof_000000000000/query",
                               params={"what": "toc", "dsym_path": "/x"})
            assert r.status_code == 422 and "show or leak_stacks" in r.text
