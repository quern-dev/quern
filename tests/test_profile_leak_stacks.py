"""query_profile's leak_stacks: where each leak in a memory profile was allocated (#616).

The Leaks detail gives a leak's address and, for a Swift object, the allocator
as its responsible frame (`swift_slowAlloc`). Allocations List records every
live allocation with its backtrace, so a leak's address finds its stack there.
Measured on a simulator (Xcode 27.2): 804 of 804 leaks found, the app's own
frames naming DiagViewController.leak(). That export is 206 MB for 40 s
recorded, and took 62 s, so it is read on request, parsed as it streams, and
kept. `MallocStackLogging` is not needed: the stacks were there without it.

The Allocations List fixture holds the real stacks of one leak of each type,
given to every address the Leaks fixture lists but two.
"""

import asyncio
import json
import os
import signal
from pathlib import Path

import pytest

from server.profiling import manager as manager_mod
from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture

FIXTURES = Path(__file__).parent / "fixtures" / "profiles"
UNMATCHED = 2           # addresses the fixture's Allocations List leaves out


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


@pytest.fixture
def memory_mode(monkeypatch):
    def mode(*extra: str) -> None:
        monkeypatch.setenv("FAKE_XCTRACE_MODE", ",".join(("toc=sim-memory-toc", *extra)))
    mode()
    return mode


async def _memory_profile(m):
    return await _finished((await _start(m, preset="memory", limit=60))[0])


def _exports(profile) -> list[str]:
    path = profile.dir / "exports"
    return path.read_text().splitlines() if path.exists() else []


class TestTheParser:
    def test_pieces_read_as_the_whole_does(self):
        leaks = xt.leak_addresses(_read("sim-memory-leaks.xml"))
        whole = xt.AllocationBacktraces(set(leaks))
        whole.feed(_read("sim-memory-allocations-list.xml").encode())
        whole.close()
        pieces = xt.AllocationBacktraces(set(leaks))
        data = _read("sim-memory-allocations-list.xml").encode()
        for i in range(0, len(data), 997):       # cuts through tags and attributes
            pieces.feed(data[i:i + 997])
        pieces.close()
        assert pieces.stacks == whole.stacks and len(whole.stacks) == len(leaks) - UNMATCHED
        assert whole.saw_node and whole.rows == len(leaks) - UNMATCHED + 2

    def test_only_the_addresses_asked_for_are_kept(self):
        parser = xt.AllocationBacktraces({"0x2000"})
        parser.feed(_read("sim-memory-allocations-list.xml").encode())
        parser.close()
        assert list(parser.stacks) == ["0x2000"]
        # Its frames were all first written by rows before it, by id: each
        # ref is resolved to a name and a binary, none left "?".
        assert all(name != "?" for name, _ in parser.stacks["0x2000"])
        assert ("DiagViewController.leak()", "QuernProbeScene") in parser.stacks["0x2000"]

    def test_an_export_with_no_detail_says_so(self):
        parser = xt.AllocationBacktraces({"0x1"})
        parser.feed(b'<?xml version="1.0"?><trace-query-result></trace-query-result>')
        parser.close()
        assert not parser.saw_node


class TestWhatIsShown:
    APP = "App"

    def test_a_stack_starts_at_the_apps_first_frame(self):
        stacks = {"0xa": [("swift_slowAlloc", "libswiftCore.dylib"), ("Node.init()", "App"),
                          ("leak()", "App"), ("main", "App")]}
        result = xt.leak_stacks({"0xa": "Node"}, stacks, self.APP)
        (stack,) = result["types"][0]["stacks"]
        assert stack["in_app"] is True
        assert [f["function"] for f in stack["frames"]] == ["Node.init()", "leak()", "main"]

    def test_one_with_no_app_frame_is_shown_from_the_top_and_says_so(self):
        stacks = {"0xa": [("calloc", "libsystem_malloc.dylib"), ("dlopen", "dyld")]}
        result = xt.leak_stacks({"0xa": "Malloc 32 Bytes"}, stacks, self.APP)
        (stack,) = result["types"][0]["stacks"]
        assert stack["in_app"] is False and stack["frames"][0]["function"] == "calloc"
        assert "no frame in the app's binary" in xt.render_leak_stacks(result)

    def test_an_unknown_app_binary_shows_every_stack_from_the_top(self):
        stacks = {"0xa": [("swift_slowAlloc", "libswiftCore.dylib"), ("leak()", "App")]}
        (stack,) = xt.leak_stacks({"0xa": "Node"}, stacks, None)["types"][0]["stacks"]
        assert stack["in_app"] is False and stack["frames"][0]["function"] == "swift_slowAlloc"

    def test_types_and_stacks_go_commonest_first_and_are_capped(self):
        leaks, stacks = {}, {}
        for i in range(10):              # Node: 10 leaks over 5 stacks, 6 of them one stack
            a = f"0x{i}"
            leaks[a] = "Node"
            stacks[a] = [(f"site{max(i - 5, 0)}()", "App")]
        leaks["0xff"] = "Other"
        stacks["0xff"] = [("other()", "App")]
        leaks["0xee"] = "Node"           # no allocation found: counted, not shown
        result = xt.leak_stacks(leaks, stacks, "App")
        assert [t["type"] for t in result["types"]] == ["Node", "Other"]
        node = result["types"][0]
        assert node["count"] == 10 and node["stacks_count"] == 5
        assert len(node["stacks"]) == xt.LEAK_STACKS_PER_TYPE
        assert node["stacks"][0]["count"] == 6
        assert (result["leaks"], result["matched"], result["unmatched"]) == (12, 11, 1)

    def test_a_debug_dylib_is_the_apps_own(self):
        # Xcode 16+ Debug builds keep the app's code in <App>.debug.dylib
        # beside a stub executable (review on #840).
        stacks = {"0xa": [("swift_slowAlloc", "libswiftCore.dylib"),
                          ("Node.init()", "App.debug.dylib"), ("main", "App")]}
        (stack,) = xt.leak_stacks({"0xa": "Node"}, stacks, "App")["types"][0]["stacks"]
        assert stack["in_app"] is True and stack["frames"][0]["function"] == "Node.init()"

    def test_a_stack_is_cut_to_its_frames(self):
        frames = [(f"f{i}", "App") for i in range(40)]
        (stack,) = xt.leak_stacks({"0xa": "Node"}, {"0xa": frames}, "App")["types"][0]["stacks"]
        assert len(stack["frames"]) == xt.LEAK_STACK_FRAMES


class TestTheQuery:
    async def test_each_leak_names_the_apps_code(self, state, memory_mode):
        m = _manager()
        done = await _memory_profile(m)
        answer = await m.query(done, what="leak_stacks", max_chars=20_000)
        assert answer["app_binary"] == "QuernProbeScene"
        assert (answer["leaks"], answer["unmatched"]) == (829, UNMATCHED)
        lines = answer["output"].splitlines()
        node = lines.index(next(line for line in lines if line.startswith("ProbeLeakNode:")))
        # Not swift_slowAlloc, which the Leaks detail names: the app's frame.
        assert lines[node + 2].strip() == "ProbeLeakNode.__allocating_init()  [QuernProbeScene]"
        assert "DiagViewController.leak()" in lines[node + 3]
        assert f"{UNMATCHED} of 829 leaks had no allocation" in answer["note"]
        assert not answer["truncated"]

    async def test_it_is_read_once_and_kept(self, state, memory_mode):
        m = _manager()
        done = await _memory_profile(m)
        before = _exports(done).count("Allocations List")
        first = await m.query(done, what="leak_stacks", max_chars=20_000)
        second = await m.query(done, what="leak_stacks", max_chars=20_000)
        assert first["output"] == second["output"]
        assert _exports(done).count("Allocations List") == before + 1
        assert (done.dir / manager_mod.LEAK_STACKS_FILE).is_file()

    async def test_two_at_once_export_once(self, state, memory_mode):
        m = _manager()
        done = await _memory_profile(m)
        before = _exports(done).count("Allocations List")
        a, b = await asyncio.gather(m.query(done, what="leak_stacks", max_chars=20_000),
                                    m.query(done, what="leak_stacks", max_chars=20_000))
        assert a["output"] == b["output"]
        assert _exports(done).count("Allocations List") == before + 1

    @pytest.mark.parametrize("kept", ["not json", "[]", '{"leaks": 3}'])
    async def test_a_kept_answer_that_is_not_whole_is_read_again(self, state, memory_mode,
                                                                 kept):
        m = _manager()
        done = await _memory_profile(m)
        (done.dir / manager_mod.LEAK_STACKS_FILE).write_text(kept)
        answer = await m.query(done, what="leak_stacks", max_chars=20_000)
        assert answer["leaks"] == 829
        assert json.loads((done.dir / manager_mod.LEAK_STACKS_FILE).read_text())["leaks"] == 829

    async def test_the_answer_is_capped(self, state, memory_mode):
        m = _manager()
        done = await _memory_profile(m)
        answer = await m.query(done, what="leak_stacks", max_chars=500)
        assert answer["truncated"] and answer["chars"] <= 500 < answer["total_chars"]
        assert "raise max_chars" in answer["note"]

    async def test_a_profile_without_leaks_is_refused(self, state, monkeypatch):
        monkeypatch.setenv("FAKE_XCTRACE_MODE", "toc=sim-hangs-toc")
        m = _manager()
        done = await _finished((await _start(m))[0])
        with pytest.raises(ProfileError, match="memory preset") as e:
            await m.query(done, what="leak_stacks", max_chars=20_000)
        assert e.value.status == 422
        assert not (done.dir / manager_mod.LEAK_STACKS_FILE).exists()

    @pytest.mark.parametrize("mode, words", [
        ("detail-fail=Allocations List", "is damaged"),
        ("detail-empty=Allocations List", "returned no detail"),
        ("detail-cut=Allocations List", "not XML"),
        ("detail-bad=Allocations List", "not XML"),         # mid-stream, not at close
        ("detail-fail=Leaks", "Leaks detail could not be read"),
        ("detail-empty=Leaks", "Leaks detail could not be read"),
    ])
    async def test_a_detail_that_cannot_be_read_is_a_502_and_nothing_is_kept(
            self, state, memory_mode, mode, words):
        m = _manager()
        done = await _memory_profile(m)
        memory_mode(mode)
        with pytest.raises(ProfileError, match=words) as e:
            await m.query(done, what="leak_stacks", max_chars=20_000)
        assert e.value.status == 502
        assert not (done.dir / manager_mod.LEAK_STACKS_FILE).exists()
        assert done.readers == 0
        # Asked again once it can be read, it is: no failure was kept.
        memory_mode()
        assert (await m.query(done, what="leak_stacks", max_chars=20_000))["leaks"] == 829

    async def test_an_export_that_never_ends_is_a_504_and_is_ended(self, state, memory_mode,
                                                                    monkeypatch):
        m = _manager()
        done = await _memory_profile(m)
        memory_mode("detail-slow=Allocations List")
        monkeypatch.setattr(manager_mod, "LEAK_STACKS_TIMEOUT_S", 1.0)
        started = asyncio.get_running_loop().time()
        with pytest.raises(ProfileError, match="did not finish within 1 s") as e:
            await m.query(done, what="leak_stacks", max_chars=20_000)
        assert e.value.status == 504 and asyncio.get_running_loop().time() - started < 10
        assert not (done.dir / manager_mod.LEAK_STACKS_FILE).exists() and done.readers == 0
        pid = int((done.dir / "export-pid").read_text())
        for _ in range(50):              # ended, not left sleeping (review on #840)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            pytest.fail("the export was left running")

    async def test_no_leaks_reads_no_allocations(self, state, memory_mode, monkeypatch):
        m = _manager()
        done = await _memory_profile(m)
        monkeypatch.setattr(xt, "leak_addresses", lambda text: {})
        before = _exports(done).count("Allocations List")
        answer = await m.query(done, what="leak_stacks", max_chars=20_000)
        assert answer["output"] == "No leaks were found." and answer["leaks"] == 0
        assert _exports(done).count("Allocations List") == before


class TestTheRoute:
    async def test_it_is_asked_by_what(self, app, memory_mode):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "preset": "memory", "time_limit_s": 60})
            assert r.status_code == 200, r.text
            pid = r.json()["id"]
            await _finished(app.state.profiles.get(pid))
            r = await http.get(f"/api/v1/profiles/{pid}/query", params={"what": "leak_stacks"})
            assert r.status_code == 200, r.text
            assert "ProbeLeakNode.__allocating_init()" in r.json()["output"]

    @pytest.mark.parametrize("extra", [{"time_start_s": 1}, {"track": "Leaks"},
                                       {"list": "Leaks"}, {"filters": "a=b"}, {"type": "x"}])
    async def test_it_takes_only_max_chars(self, app, extra):  # noqa: F811
        async with _client(app) as http:
            r = await http.get("/api/v1/profiles/prof_000000000000/query",
                               params={"what": "leak_stacks", **extra})
        assert r.status_code == 422, r.text
