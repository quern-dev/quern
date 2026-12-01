"""A memory profile: the Leaks template, which records Allocations too (#616).

Measured on a simulator (Xcode 27.2) with the probe app's Diag tab, over the
same 60 s: the template as shipped wrote 1.2 GB, mostly retains and releases;
without reference counts, 144 MB, with the same leaks found and the same bytes
persisting. `--window` kept 1.3 GB. `xctrace show` cannot read either
instrument's details, and export reads them by their place in the table of
contents. The fixtures are those exports.
"""

import json
from pathlib import Path

import pytest

from server.profiling import manager as manager_mod
from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture

FIXTURES = Path(__file__).parent / "fixtures" / "profiles"
HEAD = '<?xml version="1.0"?><trace-query-result>'
MEMORY = xt.PRESETS["memory"]


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


@pytest.fixture
def memory_mode(monkeypatch):
    def mode(*extra: str) -> None:
        monkeypatch.setenv("FAKE_XCTRACE_MODE", ",".join(("toc=sim-memory-toc", *extra)))
    mode()
    return mode


class TestThePreset:
    def test_it_is_the_leaks_template_without_reference_counts(self):
        assert MEMORY.template == "Leaks" and MEMORY.on_simulator
        assert MEMORY.options == {"Allocations": {"recordReferenceCounts": False}}
        assert (MEMORY.max_time_limit_s, MEMORY.windowable) == (120, False)

    def test_the_options_go_to_record(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", MEMORY, 60, Path("/p/profile.trace"),
                                "com.x", options=Path("/p/recording-options.json"))
        i = cmd.index("--recording-options")
        assert cmd[i + 1] == "/p/recording-options.json" and i < cmd.index("--launch")

    def test_no_options_none_passed(self):
        cmd = xt.record_command(("xcrun", "xctrace"), "S", xt.PRESETS["hangs"], 30,
                                Path("/p/profile.trace"), "com.x")
        assert "--recording-options" not in cmd

    def test_the_options_are_read_from_the_template_without_a_device(self):
        cmd = xt.options_command(("xcrun", "xctrace"), MEMORY)
        assert cmd == ["xcrun", "xctrace", "record", "--template", "Leaks",
                       "--show-recording-options"]


class TestPatchOptions:
    def test_the_section_is_written_whole_with_the_change(self):
        shown = _read("leaks-recording-options.json")
        patched = json.loads(xt.patch_options(shown, MEMORY.options))
        whole = json.loads(shown)["Allocations"]
        # xctrace refuses a section with a key left out (measured).
        assert patched["Allocations"] == {**whole, "recordReferenceCounts": False}
        assert whole["recordReferenceCounts"] is True          # the template's own
        assert set(patched) == {"Allocations"}                 # the rest stay the template's

    @pytest.mark.parametrize("changes,says", [
        ({"Zombies": {"x": 1}}, "has no recording options"),
        ({"Allocations": {"recordRefCounts": False}}, "has no recordRefCounts option"),
    ])
    def test_an_option_this_xcode_lacks_is_an_error(self, changes, says):
        with pytest.raises(ValueError, match=says):
            xt.patch_options(_read("leaks-recording-options.json"), changes)


class TestParseLeaks:
    def test_by_type_largest_first(self):
        leaks = xt.parse_leaks(_read("sim-memory-leaks.xml"), 20)
        assert (leaks["count"], leaks["types_count"]) == (829, 3)
        assert [t["type"] for t in leaks["types"]] == [
            "_ContiguousArrayStorage<UInt8>", "ProbeLeakNode", "Malloc 32 Bytes"]
        node = leaks["types"][1]
        # The probe's two taps leak 400; Leaks found 398 of them (measured).
        assert (node["count"], node["bytes"]) == (398, 398 * 32)
        assert node["responsible_library"] == "libswiftCore.dylib"
        assert leaks["bytes"] == sum(t["bytes"] for t in leaks["types"])

    def test_the_limit_cuts_the_list_not_the_totals(self):
        leaks = xt.parse_leaks(_read("sim-memory-leaks.xml"), 1)
        assert len(leaks["types"]) == 1 and leaks["types_count"] == 3 and leaks["count"] == 829

    def test_none_found_is_an_empty_list(self):
        text = HEAD + '<node xpath="x"></node></trace-query-result>'
        assert xt.parse_leaks(text, 20) == {"count": 0, "bytes": 0, "types_count": 0, "types": []}

    def test_an_export_that_matched_nothing_is_not_none_found(self):
        with pytest.raises(ValueError, match="no detail"):
            xt.parse_leaks(HEAD + "</trace-query-result>", 20)


class TestParseStatistics:
    def test_what_persists_and_what_churns(self):
        stats = xt.parse_allocation_stats(_read("sim-memory-statistics.xml"), 15)
        assert stats["persistent_bytes"] == 49786736 and stats["transient_bytes"] == 182182688
        # The probe's 10 MB "Grow memory", kept, and the leaked payloads.
        assert stats["persistent"][0] == {"category": "_ContiguousArrayStorage<UInt8>",
                                          "bytes": 15565168, "count": 415}
        assert stats["churn"][0]["category"] == "CFString (immutable)"
        named = {c["category"] for c in stats["persistent"] + stats["churn"]}
        assert not named & set(xt._TOTAL_ROWS)                # totals are not categories
        assert len(stats["persistent"]) == 15
        assert all(a["bytes"] >= b["bytes"] for a, b in zip(stats["churn"], stats["churn"][1:]))

    def test_no_totals_row_is_an_error(self):
        text = (HEAD + '<node xpath="x">'
                '<row category="Malloc 32 Bytes" persistent-bytes="1"/>'
                '</node></trace-query-result>')
        with pytest.raises(ValueError, match="All Heap"):
            xt.parse_allocation_stats(text, 15)


class TestTheToc:
    def test_details_by_track(self):
        toc = xt.parse_toc(_read("sim-memory-toc.xml"))
        assert toc["details"] == {"Allocations": ["Allocations List", "Statistics"],
                                  "Leaks": ["Leaks"]}
        assert toc["template"] == "Leaks"


class TestTheManager:
    async def test_a_memory_profile_says_what_leaked_and_what_persists(self, state, memory_mode):
        m = _manager()
        profile, _ = await _start(m, preset="memory", limit=60)
        done = await _finished(profile)
        assert (done.state, done.error) == ("finished", None)
        argv = (done.dir / "record-argv").read_text().split("\n")
        options = Path(argv[argv.index("--recording-options") + 1])
        assert options == done.dir / manager_mod.OPTIONS_FILE
        given = json.loads((done.dir / "record-options").read_text())
        assert given["Allocations"]["recordReferenceCounts"] is False
        summary = done.summary()
        assert summary["unavailable"] == {}
        assert [t["type"] for t in summary["leaks"]["types"]][1] == "ProbeLeakNode"
        assert summary["allocations"]["persistent"][0]["bytes"] == 15565168
        assert "swift_slowAlloc" in summary["leaks"]["note"]
        assert "persistent" in summary["allocations"]["note"]
        # A Leaks template records no CPU, hangs or hitches: not three nulls.
        assert not {"hangs", "hitches", "time_profile"} & set(summary)

    async def test_other_presets_record_the_template_as_it_is(self, state):
        m = _manager()
        profile, _ = await _start(m, limit=10)
        done = await _finished(profile)
        assert "--recording-options" not in (done.dir / "record-argv").read_text()
        assert not (done.dir / manager_mod.OPTIONS_FILE).exists()
        assert "hangs" in done.summary() and "leaks" not in done.summary()

    async def test_options_that_cannot_be_read_refuse_the_start(self, state, memory_mode):
        # Not recorded without them: the template as shipped wrote 1.2 GB a minute.
        memory_mode("options-fail")
        m = _manager()
        with pytest.raises(ProfileError, match="recording options could not be set") as e:
            await _start(m, preset="memory", limit=60)
        assert e.value.status == 502 and m.list() == [] and SIM not in m._active
        assert not any((state / "profiles").glob("prof_*"))

    async def test_options_that_take_too_long_refuse_the_start_too(self, state, memory_mode,
                                                                   monkeypatch):
        # A timeout is not a ProfileError: uncaught, it was a bare 500 (review).
        monkeypatch.setattr(manager_mod, "EXPORT_TIMEOUT_S", 0.001)
        m = _manager()
        with pytest.raises(ProfileError, match="did not answer within") as e:
            await _start(m, preset="memory", limit=60)
        assert e.value.status == 502 and m.list() == [] and SIM not in m._active
        assert not any((state / "profiles").glob("prof_*"))

    async def test_one_detail_that_fails_leaves_the_other(self, state, memory_mode):
        memory_mode("detail-fail=Leaks")
        done = await _finished((await _start(_manager(), preset="memory", limit=60))[0])
        summary = done.summary()
        assert summary["leaks"] is None and "Leaks Leaks could not be read" in (
            summary["unavailable"]["leaks"])
        assert summary["allocations"]["persistent_bytes"] == 49786736

    async def test_an_export_that_matched_nothing_is_not_none(self, state, memory_mode):
        memory_mode("detail-empty=Statistics")
        done = await _finished((await _start(_manager(), preset="memory", limit=60))[0])
        summary = done.summary()
        assert summary["allocations"] is None and "no detail" in summary["unavailable"][
            "allocations"]
        assert summary["leaks"]["count"] == 829

    async def test_a_trace_without_the_tracks_says_so(self, state, monkeypatch):
        monkeypatch.setenv("FAKE_XCTRACE_MODE", "toc=sim-hangs-toc")
        done = await _finished((await _start(_manager(), preset="memory", limit=60))[0])
        summary = done.summary()
        assert summary["leaks"] is None and summary["allocations"] is None
        assert "no Leaks Leaks" in summary["unavailable"]["leaks"]
        assert "no Allocations Statistics" in summary["unavailable"]["allocations"]

    @pytest.mark.parametrize("limit,window,says", [
        (121, None, "1 to 120 for the memory preset"),
        (60, 10, "does not go with the memory preset"),
    ])
    async def test_limits(self, state, limit, window, says):
        m = _manager()
        with pytest.raises(ProfileError, match=says) as e:
            await _start(m, preset="memory", limit=limit, window_s=window)
        assert e.value.status == 400 and m.list() == [] and SIM not in m._active


class TestTheRoute:
    async def test_memory_is_a_preset(self, app, memory_mode):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "preset": "memory", "time_limit_s": 60})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["preset"] == "memory" and body["template"] == "Leaks"
            await _finished(app.state.profiles.get(body["id"]))
            got = (await http.get(f"/api/v1/profiles/{body['id']}")).json()
            assert got["summary"]["leaks"]["types_count"] == 3

    async def test_too_long_is_refused(self, app):  # noqa: F811
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={
                "bundle_id": "com.x", "udid": SIM, "preset": "memory", "time_limit_s": 121})
        assert r.status_code == 400 and "memory preset" in r.text, r.text
