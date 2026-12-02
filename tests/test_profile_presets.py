"""The presets read with `xctrace show` (#616): swiftui, concurrency, signposts,
files, coredata and power.

Measured on Xcode 27.2 with the probe app's Diag buttons (Run tasks, Signpost,
Write files, Core Data). The simulator recorded all but two: it saved a SwiftUI
trace with no SwiftUI data (the template's Hitches is refused there too) and
refused Power Profiler outright, so those are physical devices only, measured
on an iPhone 11. Each summary is what `show` prints, as query_profile reads it,
rather than a parser per template; the fixtures are those outputs.
"""

from pathlib import Path

import pytest

from server.profiling import xctrace as xt
from server.profiling.manager import ProfileError
from tests.test_profiles import PHONE, SIM, _client, _finished, _manager, _start
from tests.test_profiles import app as app  # noqa: F401 -- the route fixture
from tests.test_profiles import state as state  # noqa: F401 -- the manager fixture

FIXTURES = Path(__file__).parent / "fixtures" / "profiles"
SHOWN = ("swiftui", "concurrency", "signposts", "files", "coredata", "power")


def _shown(name: str) -> str:
    return (FIXTURES / f"{name}.out").read_text()


@pytest.fixture
def mode(monkeypatch):
    def set_mode(toc: str, *extra: str) -> None:
        monkeypatch.setenv("FAKE_XCTRACE_MODE", ",".join((f"toc={toc}", *extra)))
    return set_mode


class TestThePresets:
    @pytest.mark.parametrize("name, template", [
        ("swiftui", "SwiftUI"), ("concurrency", "Swift Concurrency"), ("signposts", "Logging"),
        ("files", "File Activity"), ("coredata", "Data Persistence"),
        ("power", "Power Profiler")])
    def test_each_is_its_template(self, name, template):
        assert xt.PRESETS[name].template == template and xt.PRESETS[name].details

    def test_the_simulator_refusers_are_device_only(self):
        assert [n for n in SHOWN if not xt.PRESETS[n].on_simulator] == ["swiftui", "power"]

    def test_swiftui_is_capped_at_a_minute(self):
        assert xt.PRESETS["swiftui"].max_time_limit_s == 60

    async def test_a_simulator_is_refused_swiftui_before_anything_runs(self, state):
        m = _manager()
        with pytest.raises(ProfileError, match="does not run on simulators") as e:
            await _start(m, preset="swiftui")
        assert e.value.status == 400 and m.list() == []

    async def test_a_long_swiftui_profile_is_refused_saying_why(self, state):
        m = _manager()
        with pytest.raises(ProfileError, match=r"1 to 60 .*207 MB in 35 s") as e:
            await _start(m, udid=PHONE, platform="device", preset="swiftui", limit=61)
        assert e.value.status == 400


    async def test_swiftui_refuses_a_window_saying_what_was_measured(self, state):
        m = _manager()
        with pytest.raises(ProfileError, match=r"does not shorten a SwiftUI .*kept all 32 s") as e:
            await _start(m, udid=PHONE, platform="device", preset="swiftui", limit=60,
                         window_s=10)
        assert e.value.status == 400 and m.list() == []

    @pytest.mark.parametrize("name", ["concurrency", "signposts", "files", "coredata", "power"])
    def test_the_others_take_a_window(self, name):
        # Measured: a 5 s window kept 10 s of 30 for the four on a simulator,
        # and a 10 s window 20 s of Power Profiler's on an iPhone 11.
        assert xt.PRESETS[name].windowable


class TestReadingASummary:
    def test_a_tree_is_kept_to_its_depth_with_its_columns(self):
        rows = xt.parse_summary_tree(_shown("show-concurrency-task_states"), depth=1)
        assert [r["depth"] for r in rows][:2] == [0, 1] and max(r["depth"] for r in rows) == 1
        states = [r["Task State / Swift Task"] for r in rows[1:]]
        assert "Creating" in states and len(states) == len(set(states))
        assert rows[0]["Count"] == "6,280" and rows[0]["Duration"] == "2.63 s"

    def test_a_label_with_spaces_stays_whole(self):
        rows = xt.parse_summary_tree(_shown("show-concurrency-actors"), depth=2)
        assert rows[1]["Swift Actor Class / Swift Actor"] == "QuernProbeHosted.ProbeCounter"
        assert rows[2]["Swift Actor Class / Swift Actor"].startswith("<SwiftActorClass # 61>")
        assert rows[2]["Max Duration"] == "67.31 ms"

    def test_the_focus_list_after_the_table_is_not_a_row(self):
        rows = xt.parse_summary_tree(_shown("show-files-suggestions"), depth=9)
        assert all(isinstance(r["depth"], int) for r in rows)
        assert any("failed performing unlink" in r.get(
            "Significance / Type / Process / Description", "") for r in rows)

    def test_no_header_is_an_error_not_an_empty_answer(self):
        with pytest.raises(ValueError, match="no header"):
            xt.parse_summary_tree("ID only, no columns\n", depth=1)


class TestReadingAList:
    def test_the_apps_signposts_without_apples(self):
        read = xt.PRESETS["signposts"].details[0]
        got = xt.read_detail(read, _shown("show-signposts-intervals"))
        assert got["rows_count"] == 2 > 0
        assert {r["Subsystem"] for r in got["rows"]} == {"com.quern.probe"}
        assert got["rows"][0]["Name"] == "probe work"
        assert set(got["rows"][0]) == set(read.columns)

    def test_longest_first_whatever_the_unit(self):
        read = xt.PRESETS["swiftui"].details[0]
        got = xt.read_detail(read, _shown("show-swiftui-long_updates"))
        durations = [xt.seconds(r["Duration"]) for r in got["rows"]]
        assert durations == sorted(durations, reverse=True) and durations[0] == 0.01862
        assert got["rows"][0]["View Name"] == "HostedScreen"
        assert len(got["rows"]) == xt.DETAIL_ROWS < got["rows_count"]
        assert all(len(v) <= xt.DETAIL_VALUE_CHARS for r in got["rows"] for v in r.values())

    def test_a_long_value_is_cut(self):
        # A SwiftUI update's description or view hierarchy runs to thousands
        # of characters (measured): one row must not crowd out the rest.
        read = xt.DetailRead("x", "T", "list", "L", "about", columns=("Name",))
        got = xt.read_detail(read, "|Name|Other|\n|---|---|\n|" + "a" * 5000 + "|b|\n")
        assert len(got["rows"][0]["Name"]) == xt.DETAIL_VALUE_CHARS
        assert got["rows"][0]["Name"].endswith("…")
        tree = xt.parse_summary_tree("ID     Name  Count\n1:0    " + "b" * 900 + "  3\n", depth=1)
        assert len(tree[0]["Name"]) == xt.DETAIL_VALUE_CHARS and tree[0]["Count"] == "3"

    def test_a_list_with_no_rows_is_empty(self):
        read = xt.PRESETS["coredata"].details[2]
        got = xt.read_detail(read, _shown("show-coredata-faults"))
        assert got["rows"] == [] and got["rows_count"] == 0

    def test_a_pipe_in_a_cell_is_counted_not_misread(self):
        # xctrace does not escape it: `load a|b` would put the thread under
        # Start Message (review).
        read = xt.PRESETS["signposts"].details[0]
        text = _shown("show-signposts-intervals")
        row = next(line for line in text.splitlines() if "probe work" in line)
        got = xt.read_detail(read, text + row.replace("probe work", "load a|b") + "\n")
        assert got["rows_count"] == 2 and got["rows_unreadable"] == 1
        assert "'|'" in got["unreadable_why"]
        assert "rows_unreadable" not in xt.read_detail(read, text)

    def test_nothing_printed_is_an_error_not_no_rows(self):
        read = xt.PRESETS["coredata"].details[2]
        with pytest.raises(ValueError, match="printed nothing"):
            xt.read_detail(read, "  \n")

    def test_a_column_the_list_does_not_have_is_an_error(self):
        # A misnamed sort column would leave xctrace's order and look sorted.
        read = xt.DetailRead("x", "T", "list", "L", "about", sort_by="Fault Duration")
        with pytest.raises(ValueError, match="no Fault Duration column; it has Name, Took"):
            xt.read_detail(read, "|Name|Took|\n|---|---|\n|a|1 ms|\n")
        with pytest.raises(ValueError, match="no Fault Duration column"):
            xt.read_detail(read, "|Name|Took|\n|---|---|\n")       # no rows either
        assert xt.read_detail(read, "No Data\n")["rows"] == []

    def test_text_that_is_not_a_table_is_an_error(self):
        with pytest.raises(ValueError, match="not a table"):
            xt.parse_markdown_rows("something else entirely\n")

    @pytest.mark.parametrize("text, value", [
        ("4.97 ms", 0.00497), ("83 ns", 83e-9), ("1.2 s", 1.2), ("2 min", 120.0),
        ("418.31 µs", 0.00041831), ("1,204.5 ms", 1.2045), ("n/a", None), ("", None)])
    def test_durations(self, text, value):
        assert xt.seconds(text) == pytest.approx(value) if value else xt.seconds(text) is None

    def test_each_section_says_how_to_ask_for_all_of_it(self):
        read = xt.PRESETS["coredata"].details[0]
        got = xt.read_detail(read, _shown("show-coredata-fetches"))
        assert got["query"] == {"what": "show", "track": "Data Fetches", "list": "Fetches"}
        assert got["rows"][0]["Fetch count"] == "100"      # 1.14 ms, the slower of two


class TestTheSummary:
    async def test_a_logging_profile_has_its_sections_and_no_empty_ones(self, state, mode):
        mode("sim-signposts-toc")
        done = await _finished((await _start(_manager(), preset="signposts"))[0])
        assert done.state == "finished", done.error
        summary = done.summary()
        assert summary["intervals"]["rows"][0]["Subsystem"] == "com.quern.probe"
        # Logging records no hangs, hitches or CPU: not three "not recorded".
        for key in ("hangs", "hitches", "time_profile"):
            assert key not in summary and key not in summary["unavailable"]
        assert summary["unavailable"] == {}
        assert "query_profile" in summary["details_note"]

    async def test_concurrency_keeps_the_hangs_and_cpu_it_records(self, state, mode):
        mode("sim-concurrency-toc")
        done = await _finished((await _start(_manager(), preset="concurrency"))[0])
        summary = done.summary()
        assert summary["task_states"]["rows"][1]["Task State / Swift Task"]
        assert summary["actors"]["rows"][1]["Swift Actor Class / Swift Actor"] == (
            "QuernProbeHosted.ProbeCounter")
        assert "hangs" in summary and "time_profile" in summary
        assert "hitches" not in summary          # Swift Concurrency records no Hitches table
        shows = (done.dir / "shows").read_text().splitlines()
        assert shows == ["Summary: Task States", "Summary: Actor Lifetime"]

    async def test_a_section_it_records_but_this_trace_lacks_is_said(self, state, mode):
        # Swift Concurrency was measured to record hangs and CPU: a trace
        # without them says so instead of the keys vanishing (review).
        mode("sim-signposts-toc")
        done = await _finished((await _start(_manager(), preset="concurrency"))[0])
        summary = done.summary()
        assert summary["hangs"] is None and "not recorded" in summary["unavailable"]["hangs"]
        assert "not recorded" in summary["unavailable"]["time_profile"]
        assert "hitches" not in summary and "hitches" not in summary["unavailable"]

    @pytest.mark.parametrize("name, records", [
        ("swiftui", {"hangs", "hitches", "time_profile"}),
        ("concurrency", {"hangs", "time_profile"}),
        ("power", {"time_profile"}), ("signposts", set()), ("files", set()), ("coredata", set())])
    def test_what_each_template_was_measured_to_record(self, name, records):
        assert set(xt.PRESETS[name].records) == records

    async def test_one_detail_that_cannot_be_read_does_not_sink_the_others(self, state, mode):
        mode("sim-concurrency-toc", "show-fail=Summary: Task States")
        done = await _finished((await _start(_manager(), preset="concurrency"))[0])
        summary = done.summary()
        assert done.state == "finished"
        assert summary["task_states"] is None
        assert "no track" in summary["unavailable"]["task_states"]     # xctrace's own words
        assert summary["actors"]["rows"]

    async def test_output_that_is_not_a_summary_is_unavailable_not_empty(self, state, mode):
        mode("sim-concurrency-toc", "show-garbled=Summary: Actor Lifetime")
        done = await _finished((await _start(_manager(), preset="concurrency"))[0])
        summary = done.summary()
        assert summary["actors"] is None and "no header" in summary["unavailable"]["actors"]

    async def test_a_power_profile_on_a_phone(self, state, mode):
        mode("sim-signposts-toc")
        done = await _finished((await _start(_manager(), udid=PHONE, platform="device",
                                             preset="power"))[0])
        summary = done.summary()
        assert summary["power"]["rows"][1]["Avg CPU Impact"] == "0.8"
        assert summary["thermal"]["rows"][0]["Narrative"] == "Nominal thermal state"

    async def test_the_older_presets_read_no_details(self, state, mode):
        mode("sim-hangs-toc")
        done = await _finished((await _start(_manager()))[0])
        assert "details_note" not in done.summary()
        assert not (done.dir / "shows").exists() or "Summary" not in (
            done.dir / "shows").read_text()


class TestTheRoute:
    @pytest.mark.parametrize("preset", ["concurrency", "signposts", "files", "coredata"])
    async def test_each_starts_on_a_simulator(self, app, mode, preset):  # noqa: F811
        mode("sim-signposts-toc")
        async with _client(app) as http:
            r = await http.post("/api/v1/profiles", json={"bundle_id": "com.x", "udid": SIM,
                                                          "preset": preset})
            assert r.status_code == 200, r.text
            assert r.json()["template"] == xt.PRESETS[preset].template
            assert r.json()["purpose"] == xt.PRESETS[preset].purpose
            done = await _finished(app.state.profiles.get(r.json()["id"]))
            got = (await http.get(f"/api/v1/profiles/{done.id}")).json()
            for read in xt.PRESETS[preset].details:
                assert read.section in got["summary"]
