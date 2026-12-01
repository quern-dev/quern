"""query_profile: an agent's own questions of a finished iOS profile's trace,
asked of xctrace where the trace is kept (#616).

xctrace is faked as a real subprocess (fixtures/profiles/fake_xctrace_query.py)
that records the arguments it was given and prints what the test chooses, so
each test checks both what quern asked and what it did with the answer.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server.config import ServerConfig
from server.main import create_app
from server.profiling import manager as manager_mod
from server.profiling import xctrace as xt
from server.profiling.manager import Profile, ProfileError, ProfileManager

FIXTURES = Path(__file__).parent / "fixtures" / "profiles"
FAKE = (sys.executable, str(FIXTURES / "fake_xctrace_query.py"))
CALLTREE = FIXTURES / "device-busy-calltree.md"
PID = "prof_00000000616a"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_mod.config_mod, "CONFIG_DIR", tmp_path)
    return tmp_path


def _profile(m: ProfileManager, *, state="finished", platform="simulator",
             principal="owner") -> Profile:
    p = Profile(id=PID, udid="U", device="U", platform=platform, bundle_id="com.x",
                preset="hangs", time_limit_s=30, started_at="2026-11-30", state=state,
                principal=principal)
    p.trace.mkdir(parents=True)
    m._profiles[p.id] = p
    return p


def _asked(profile: Profile) -> list[list[str]]:
    log = profile.trace.parent / "argv.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _out(tmp_path: Path, text: str, monkeypatch) -> None:
    f = tmp_path / "xctrace-out.txt"
    f.write_text(text)
    monkeypatch.setenv("FAKE_QUERY_OUT", str(f))


# -- what quern asks xctrace --------------------------------------------------

class TestCommands:
    async def test_toc_asks_for_markdown_from_the_profiles_own_trace(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, "# Instrument Tracks\n\n## Hangs\n- [list] Hangs\n", monkeypatch)
        answer = await m.query(p, what="toc", max_chars=20_000)
        assert _asked(p) == [["toc", "--input", str(p.trace), "--format", "markdown"]]
        assert answer["output"].startswith("# Instrument Tracks")
        assert answer["truncated"] is False and answer["total_chars"] == answer["chars"]

    async def test_tracks_names_the_dynamic_type(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, "QuernProbe/Main Thread\n", monkeypatch)
        await m.query(p, what="tracks", track_type="Process/Thread", max_chars=20_000)
        assert _asked(p) == [["list", "tracks", "--input", str(p.trace),
                              "--type", "Process/Thread"]]

    def test_a_summary_is_asked_as_text_since_xctrace_refuses_it_as_markdown(self):
        # Measured: `show --summary ... --format markdown` exits 60.
        cmd = xt.show_command(("x",), Path("/t"), track="Hangs", detail="summary",
                              name="Summary: Hangs")
        assert cmd[cmd.index("--format") + 1] == "text"
        cmd = xt.show_command(("x",), Path("/t"), track="Hangs", detail="list", name="Hangs")
        assert cmd[cmd.index("--format") + 1] == "markdown"

    def test_a_window_from_zero_is_asked_from_one_ns(self):
        cmd = xt.show_command(("x",), Path("/t"), track="T", detail="calltree", name="Profile",
                              time_start_ns=0, duration_ns=5)
        assert cmd[cmd.index("--time-start") + 1] == "1ns"
        assert cmd[cmd.index("--duration") + 1] == "5ns"

    def test_no_window_asks_for_none(self):
        cmd = xt.show_command(("x",), Path("/t"), track="T", detail="calltree", name="Profile")
        assert "--time-start" not in cmd and "--duration" not in cmd

    def test_every_narrowing_option_is_passed_through(self):
        cmd = xt.show_command(("x",), Path("/t"), track="T", detail="list", name="L",
                              functions=["hide-system-libraries"], filters=["Thread=Main"],
                              sort="Duration", ascending=True, minimum_values=["Duration=10ms"],
                              focus="12:1", title="Updates")
        joined = " ".join(cmd)
        for part in ("--function hide-system-libraries", "--filter Thread=Main",
                     "--sort Duration --ascending", "--minimum-value Duration=10ms",
                     "--focus 12:1", "--title Updates"):
            assert part in joined, part


# -- cutting a call tree -------------------------------------------------------

class TestCut:
    def test_rows_with_an_empty_first_column_keep_their_columns(self):
        """A row that is not on the heaviest stack starts `||`. Stripping every
        pipe shifted its columns left, so its level was read from the ID
        column and nearly nothing was cut: 53 of 17,226 rows, measured."""
        md = CALLTREE.read_text()
        assert md.count("\n||") > 1000                      # the fixture has such rows
        out, dropped, ignored = xt.cut_calltree(md, max_depth=5)
        assert ignored == []
        levels = [int(xt._cells(line)[1]) for line in out.splitlines()[2:]]
        assert levels and max(levels) == 5
        assert dropped == sum(1 for line in md.splitlines()[2:]
                              if int(xt._cells(line)[1]) > 5)

    def test_min_weight_drops_the_light_rows_only(self):
        md = CALLTREE.read_text()
        out, dropped, _ = xt.cut_calltree(md, min_weight_percent=5)
        assert dropped > 0
        for line in out.splitlines()[2:]:
            assert float(xt._WEIGHT.search(xt._cells(line)[4]).group(1)) >= 5

    def test_a_table_without_the_columns_is_left_alone_and_says_so(self):
        md = "|Name|Size|\n|---|---|\n|a|1 MB|\n"
        assert xt.cut_calltree(md, max_depth=1, min_weight_percent=5) == (
            md, 0, ["max_depth", "min_weight_percent"])

    def test_no_cut_asked_changes_nothing(self):
        md = CALLTREE.read_text()
        assert xt.cut_calltree(md) == (md, 0, [])

    def test_a_system_calls_tree_is_cut_by_depth_and_by_its_duration(self):
        """It has `tree level` and Duration, no Weight. One try around both
        lookups made a missing Weight cancel the depth cut too (review)."""
        md = (FIXTURES / "sim-syscall-calltree.md").read_text()
        assert "|Weight|" not in md
        out, dropped, ignored = xt.cut_calltree(md, max_depth=3)
        assert ignored == [] and dropped > 0
        assert max(int(xt._cells(line)[1]) for line in out.splitlines()[2:]) == 3
        out, dropped, ignored = xt.cut_calltree(md, min_weight_percent=50)
        assert ignored == [] and dropped > 0
        for line in out.splitlines()[2:]:
            assert float(xt._WEIGHT.search(xt._cells(line)[4]).group(1)) >= 50

    def test_a_cap_ends_at_a_line(self):
        assert xt.cap("aa\nbbbb\ncc\n", 6) == ("aa\n", True)
        assert xt.cap("short\n", 100) == ("short\n", False)


# -- the manager's answer ----------------------------------------------------

class TestAnswer:
    async def test_a_calltree_is_cut_then_capped_and_says_so(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, CALLTREE.read_text(), monkeypatch)
        answer = await m.query(p, what="show", max_chars=2_000, track="Time Profiler",
                               detail="calltree", name="Profile", max_depth=30)
        assert answer["rows_dropped"] > 0
        assert answer["truncated"] is True and answer["chars"] <= 2_000
        assert answer["total_chars"] > answer["chars"]
        assert "max_depth" in answer["note"] and "time window" in answer["note"]

    async def test_rows_left_out_are_said_even_when_the_rest_fits(self, state, monkeypatch):
        """rows_dropped without truncated: the note still says what went (review)."""
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, CALLTREE.read_text(), monkeypatch)
        answer = await m.query(p, what="show", max_chars=200_000, track="Time Profiler",
                               detail="calltree", name="Profile", max_depth=5)
        assert answer["truncated"] is False and answer["rows_dropped"] > 0
        assert "left out by max_depth" in answer["note"]
        assert "Cut at" not in answer["note"]

    async def test_a_cut_the_tree_has_no_column_for_is_ignored_aloud(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, "|tree level|Name|\n|---|---|\n|1|a|\n|2|b|\n", monkeypatch)
        answer = await m.query(p, what="show", max_chars=20_000, track="T",
                               detail="calltree", name="P", max_depth=1, min_weight_percent=5)
        assert answer["ignored"] == ["min_weight_percent"] and answer["rows_dropped"] == 1
        assert "min_weight_percent could not be applied" in answer["note"]

    async def test_a_query_xctrace_never_answers_is_a_504_that_says_how_to_narrow(
            self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        monkeypatch.setattr(manager_mod, "EXPORT_TIMEOUT_S", 0.5)
        monkeypatch.setenv("FAKE_QUERY_SLEEP_S", "5")
        with pytest.raises(ProfileError) as e:
            await m.query(p, what="show", max_chars=20_000, track="Time Profiler",
                          detail="calltree", name="Profile")
        assert e.value.status == 504
        why = str(e.value)
        assert "did not answer within" in why and "time_start_s" in why
        # The row cuts run after xctrace returns, so they are not offered as the way out.
        assert "would not make it faster" in why and "Narrow it:" not in why
        assert p.readers == 0

    async def test_the_cut_applies_to_a_calltree_only(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        _out(state, CALLTREE.read_text(), monkeypatch)
        answer = await m.query(p, what="show", max_chars=200_000, track="Hangs",
                               detail="list", name="Hangs", max_depth=2)
        assert "rows_dropped" not in answer and answer["total_chars"] == len(CALLTREE.read_text())

    async def test_xctraces_refusal_is_the_callers_error_in_its_words(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        monkeypatch.setenv("FAKE_QUERY_RC", "1")
        monkeypatch.setenv("FAKE_QUERY_ERR", 'No top-level track matched track with title '
                           '"Time Profiler".\nTracks available at this level: Activity Monitor')
        with pytest.raises(ProfileError) as e:
            await m.query(p, what="show", max_chars=20_000, track="Time Profiler",
                          detail="calltree", name="Profile")
        assert e.value.status == 422
        assert "Tracks available at this level: Activity Monitor" in str(e.value)
        assert p.readers == 0                               # released on the failure too

    async def test_the_trace_is_held_while_xctrace_reads_it(self, state, monkeypatch):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        seen = []
        real = m._run_xctrace

        async def watched(cmd, refused_status=500):
            seen.append(p.readers)
            return await real(cmd, refused_status)
        monkeypatch.setattr(m, "_run_xctrace", watched)
        await m.query(p, what="toc", max_chars=20_000)
        assert seen == [1] and p.readers == 0

    @pytest.mark.parametrize("profile_state", ["recording", "finalizing", "failed"])
    async def test_an_unfinished_trace_is_not_queried(self, state, profile_state):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m, state=profile_state)
        with pytest.raises(ProfileError) as e:
            await m.query(p, what="toc", max_chars=20_000)
        assert e.value.status == 409 and _asked(p) == []

    async def test_an_android_profile_is_pointed_elsewhere(self, state):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m, platform="android")
        with pytest.raises(ProfileError) as e:
            await m.query(p, what="toc", max_chars=20_000)
        assert e.value.status == 422 and "perfetto" in str(e.value) and _asked(p) == []

    async def test_a_removed_profile_is_gone(self, state):
        m = ProfileManager(xctrace=FAKE)
        p = _profile(m)
        del m._profiles[p.id]
        with pytest.raises(ProfileError) as e:
            await m.query(p, what="toc", max_chars=20_000)
        assert e.value.status == 404


# -- the route -----------------------------------------------------------------

@pytest.fixture
def app(state):
    app = create_app(config=ServerConfig(api_key="test-key-12345"),
                     enable_oslog=False, enable_crash=False, enable_proxy=False)
    app.state.profiles = ProfileManager(xctrace=FAKE)
    return app


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": "Bearer test-key-12345"})


class TestRoute:
    async def test_lists_are_repeated_query_keys(self, app, state, monkeypatch):
        p = _profile(app.state.profiles)
        _out(state, "|is heaviest|tree level|ID|Weight|\n|---|---|---|---|\n", monkeypatch)
        async with _client(app) as http:
            r = await http.get(f"/api/v1/profiles/{PID}/query", params=[
                ("what", "show"), ("track", "Time Profiler"), ("calltree", "Profile"),
                ("functions", "hide-system-libraries"), ("functions", "invert-calltree")])
        assert r.status_code == 200, r.text
        cmd = _asked(p)[0]
        assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--function"] == [
            "hide-system-libraries", "invert-calltree"]

    async def test_show_turns_seconds_into_xctraces_window(self, app, state, monkeypatch):
        p = _profile(app.state.profiles)
        _out(state, "|Duration|\n|---|\n|1 s|\n", monkeypatch)
        async with _client(app) as http:
            r = await http.get(f"/api/v1/profiles/{PID}/query", params={
                "what": "show", "track": "Hangs", "list": "Hangs",
                "time_start_s": 1.5, "duration_s": 0.25})
        assert r.status_code == 200, r.text
        cmd = _asked(p)[0]
        assert cmd[cmd.index("--list") + 1] == "Hangs"
        assert cmd[cmd.index("--time-start") + 1] == "1500000000ns"
        assert cmd[cmd.index("--duration") + 1] == "250000000ns"
        assert r.json()["output"] == "|Duration|\n|---|\n|1 s|\n"

    @pytest.mark.parametrize("body, said", [
        ({"what": "show", "list": "Hangs"}, "needs track"),
        ({"what": "show", "track": "Hangs"}, "exactly one of"),
        ({"what": "show", "track": "T", "list": "L", "summary": "S"}, "exactly one of"),
        ({"what": "tracks"}, "needs type"),
        ({"track": "Hangs"}, 'go with what="show"'),
        ({"what": "show", "track": "T", "list": "L", "max_depth": 3}, "give calltree"),
        ({"what": "show", "track": "--output", "list": "L"}, "may not start with '-'"),
        ({"what": "show", "track": "T", "calltree": "P", "functions": ["--x"]}, "functions"),
        # Overflowed to inf in the conversion to ns, a bare 500 (review).
        ({"what": "show", "track": "T", "list": "L", "time_start_s": "1e300"},
         "less than or equal"),
        ({"what": "show", "track": "T", "list": "L", "duration_s": "inf"}, "finite"),
    ])
    async def test_a_malformed_question_never_reaches_xctrace(self, app, body, said):
        p = _profile(app.state.profiles)
        async with _client(app) as http:
            r = await http.get(f"/api/v1/profiles/{PID}/query", params=body)
        messages = " ".join(d["msg"] for d in r.json()["detail"])
        assert r.status_code == 422 and said in messages, r.text
        assert _asked(p) == []

    async def test_a_client_key_cannot_query_anothers_profile(self, app, monkeypatch):
        from server import visibility
        from server.api import profiles as route

        p = _profile(app.state.profiles)                   # the owner's
        monkeypatch.setattr(route.visibility, "current_caller",
                            lambda: visibility.Caller(session="s", principal="client:me"))
        async with _client(app) as http:
            r = await http.get(f"/api/v1/profiles/{PID}/query")
        assert r.status_code == 404 and _asked(p) == []
