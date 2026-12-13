"""Tests for `quern doctor` — what it reports when it cannot reach the server.

The point of these: only the device-tool section needs a running server, so
everything else must still be reported when there isn't one. A doctor that goes
silent when the patient is sick is no use.
"""

from __future__ import annotations

import argparse
from unittest.mock import patch

import pytest

from server.cli.doctor import _cmd_doctor, _report_media_engine, _report_screen_mirror

#: Imported before any fixture stubs them, for the sections' own tests.
REAL_SCREEN_MIRROR = _report_screen_mirror
REAL_MEDIA_ENGINE = _report_media_engine


@pytest.fixture(autouse=True)
def _no_slow_sections(monkeypatch):
    """The sections that do real machine work, stubbed for every test here.

    Autouse, because the exit-contract tests do not take `stub_sections` and
    CI caught the consequence: on a runner with no app and no wrapper,
    `_report_menubar(fix=True)` ran the real repair, which failed, and flipped
    doctor's exit code. A unit test must not do real machine work, and
    `doctor` gains sections over time.
    """
    # Asks the running server for its sessions: every doctor test, not only
    # the ones that print sections, or the rest read the developer's real
    # state and call their real server (CodeRabbit).
    monkeypatch.setattr("server.cli.doctor._report_held_sessions", lambda: None)
    # Asks the running server for its disk report (#581), likewise.
    monkeypatch.setattr("server.cli.doctor._report_disk", lambda: None)
    monkeypatch.setattr("server.cli.doctor._report_bind", lambda: None)
    # Connects to every iPhone on USB, and --fix mounts disk images (#706).
    monkeypatch.setattr("server.cli.doctor._report_phones", lambda fix=False: (True, None))
    monkeypatch.setattr("server.cli.doctor._report_node", lambda: True)
    monkeypatch.setattr("server.cli.doctor._report_mcp_registrations", lambda: True)
    monkeypatch.setattr("server.cli.doctor._report_menubar", lambda fix=False: (True, None))
    # Reads the screen-mirror bundle and `ps`, and --fix compiles and quits
    # windows: real machine work.
    monkeypatch.setattr("server.cli.doctor._report_screen_mirror", lambda fix=False: (True, None))
    # Hashes the QuernMedia sources, and --fix runs `swift build`.
    monkeypatch.setattr("server.cli.doctor._report_media_engine", lambda fix=False: (True, None))


@pytest.fixture
def stub_sections(monkeypatch):
    """Stand in for the three server-independent sections, which shell out."""
    monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: print("PYDEPS"))
    monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: print("EXTERNAL"))
    monkeypatch.setattr("server.cli.doctor._report_held_sessions", lambda: print("SESSIONS"))
    # True = both probes completed, which is what the real one returns when it
    # could look. Sections signal "could not check", not "found nothing wrong".
    def services(fix):
        print("SERVICES")
        return True

    monkeypatch.setattr("server.cli.doctor._report_service_health", services)


def _run(args_fix: bool = False) -> int:
    with pytest.raises(SystemExit) as exc:
        _cmd_doctor(argparse.Namespace(fix=args_fix))
    return exc.value.code


class TestDoctorWithoutAServer:
    def test_reports_everything_else_when_no_server_is_running(self, stub_sections, capsys):
        with patch("server.cli.doctor.read_state", return_value=None):
            code = _run()
        out = capsys.readouterr().out
        assert "not checked" in out
        assert "no server running" in out
        for section in ("PYDEPS", "EXTERNAL", "SERVICES"):
            assert section in out, f"{section} was withheld for want of a server"
        assert code != 0, "a check that never ran must not read as a pass"

    def test_an_unhealthy_server_is_reported_differently_from_a_missing_one(
        self, stub_sections, capsys
    ):
        with (
            patch("server.cli.doctor.read_state", return_value={"server_port": 9100}),
            patch("server.cli.doctor.is_server_healthy", return_value=False),
        ):
            code = _run()
        out = capsys.readouterr().out
        assert "not responding on /health" in out
        assert "no server running" not in out
        assert "PYDEPS" in out
        assert code != 0

    def test_a_server_that_will_not_answer_tools_is_its_own_reason(self, stub_sections, capsys):
        with (
            patch("server.cli.doctor.read_state", return_value={"server_port": 9100}),
            patch("server.cli.doctor.is_server_healthy", return_value=True),
            patch("server.cli.doctor.fetch_tools", return_value=None),
        ):
            code = _run()
        out = capsys.readouterr().out
        assert "did not answer /tools" in out
        assert "PYDEPS" in out
        assert code != 0


class TestDoctorWithAServer:
    def test_lists_the_tools_and_exits_clean(self, stub_sections, capsys):
        with (
            patch("server.cli.doctor.read_state", return_value={"server_port": 9100}),
            patch("server.cli.doctor.is_server_healthy", return_value=True),
            patch("server.cli.doctor.fetch_tools",
                  return_value={"tools": {"adb": True, "idb": False}}),
        ):
            code = _run()
        out = capsys.readouterr().out
        assert "✓ adb" in out
        assert "✗ idb" in out
        assert "not checked" not in out
        assert code == 0

    def test_no_tools_reported_is_not_the_same_as_not_checked(self, stub_sections, capsys):
        """`{}` means the server answered and has no device controller. `None`
        means nobody could be asked. Reporting the first as the second would
        blame a missing server for a present one's empty answer."""
        with (
            patch("server.cli.doctor.read_state", return_value={"server_port": 9100}),
            patch("server.cli.doctor.is_server_healthy", return_value=True),
            patch("server.cli.doctor.fetch_tools", return_value={"tools": {}}),
        ):
            code = _run()
        out = capsys.readouterr().out
        assert "none reported" in out
        assert "not checked" not in out
        assert code == 0, "the server answered; that is not a skipped check"

    def test_service_health_is_reported_even_with_no_device_controller(
        self, stub_sections, capsys
    ):
        """It probes tunneld and the system extension, neither of which is the
        quern server, so an empty tool list is no reason to skip it."""
        with (
            patch("server.cli.doctor.read_state", return_value={"server_port": 9100}),
            patch("server.cli.doctor.is_server_healthy", return_value=True),
            patch("server.cli.doctor.fetch_tools", return_value={"tools": {}}),
        ):
            _run()
        assert "SERVICES" in capsys.readouterr().out


class TestDoctorExitContract:
    """Two contracts, because `--fix` is an action and plain doctor is a report."""

    def _server(self, monkeypatch, tools=None):
        monkeypatch.setattr("server.cli.doctor.read_state", lambda: {"server_port": 9100})
        monkeypatch.setattr("server.cli.doctor.is_server_healthy", lambda port: True)
        monkeypatch.setattr(
            "server.cli.doctor.fetch_tools",
            lambda port: {"tools": tools if tools is not None else {}},
        )

    def test_a_check_that_ran_and_found_a_problem_still_exits_clean(
        self, stub_sections, monkeypatch, capsys
    ):
        """A stale venv is doctor working, not doctor failing. The finding is in
        the output; the status says whether doctor could look."""
        self._server(monkeypatch, {"adb": False})
        assert _run() == 0

    def test_a_service_probe_that_threw_reaches_the_exit_code(self, monkeypatch, capsys):
        """The counterpart: "could not be checked" is doctor failing to look,
        and it must not read the same as a clean pass."""
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: False)
        self._server(monkeypatch, {"adb": True})
        assert _run() != 0

    def test_fix_reports_the_repair_not_the_diagnostics(self, monkeypatch, capsys):
        """`quern doctor --fix && quern start` is the sequence this exists for,
        and it is run precisely when the server is down — so an unreachable
        device-tool section must not veto a repair that worked."""
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor.read_state", lambda: None)
        assert _run(args_fix=True) == 0

    def test_a_section_that_could_not_look_reaches_the_plain_exit_code(
        self, monkeypatch, capsys,
    ):
        """Both new sections feed it, and neither term was covered: deleting
        either from the exit expression passed the whole suite."""
        self._server(monkeypatch, {"adb": True})
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)

        monkeypatch.setattr("server.cli.doctor._report_node", lambda: False)
        assert _run() != 0, "a node probe that could not look must not read as clean"

        monkeypatch.setattr("server.cli.doctor._report_node", lambda: True)
        monkeypatch.setattr("server.cli.doctor._report_menubar", lambda fix=False: (False, None))
        assert _run() != 0, "an app that could not be checked must not read as clean"

        monkeypatch.setattr("server.cli.doctor._report_menubar", lambda fix=False: (True, None))
        monkeypatch.setattr("server.cli.doctor._report_mcp_registrations", lambda: False)
        assert _run() != 0, "an MCP config that could not be read must not read as clean"

    def test_a_diagnostic_that_could_not_look_does_not_veto_a_repair(
        self, monkeypatch, capsys,
    ):
        """`quern doctor --fix && quern start` is the sequence this exists for.
        Folding "could not check the app" into the --fix exit broke it."""
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor.read_state", lambda: None)
        monkeypatch.setattr("server.cli.doctor._report_menubar", lambda fix=False: (False, None))
        assert _run(args_fix=True) == 0

    def test_the_screen_mirror_section_reaches_both_exit_codes(self, monkeypatch, capsys):
        """Could not look: plain doctor fails. Could not repair: --fix fails.
        Each is a term in its expression, and nothing else would catch either
        being dropped."""
        self._server(monkeypatch, {"adb": True})
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)

        monkeypatch.setattr("server.cli.doctor._report_screen_mirror",
                            lambda fix=False: (False, None))
        assert _run() != 0, "a mirror app that could not be checked must not read as clean"

        monkeypatch.setattr("server.cli.doctor._report_screen_mirror",
                            lambda fix=False: (True, False))
        assert _run(args_fix=True) != 0, "a failed mirror repair must fail --fix"

    def test_the_media_engine_section_reaches_both_exit_codes(self, monkeypatch, capsys):
        self._server(monkeypatch, {"adb": True})
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        assert _run() == 0, "the baseline must pass, or the two below prove nothing"

        monkeypatch.setattr("server.cli.doctor._report_media_engine",
                            lambda fix=False: (False, None))
        assert _run() != 0, "quern-media that could not be checked must not read as clean"

        monkeypatch.setattr("server.cli.doctor._report_media_engine",
                            lambda fix=False: (True, False))
        assert _run(args_fix=True) != 0, "a failed quern-media rebuild must fail --fix"

    def test_the_iphones_section_reaches_both_exit_codes(self, monkeypatch, capsys):
        """#706: a phone that could not be checked is not clean, and a disk
        image that could not be mounted fails --fix (CodeRabbit on #710)."""
        self._server(monkeypatch, {"adb": True})
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        assert _run() == 0, "the baseline must pass, or the two below prove nothing"

        monkeypatch.setattr("server.cli.doctor._report_phones", lambda fix=False: (False, None))
        assert _run() != 0, "a phone that could not be checked must not read as clean"

        monkeypatch.setattr("server.cli.doctor._report_phones", lambda fix=False: (True, False))
        assert _run(args_fix=True) != 0, "a failed disk-image mount must fail --fix"

    def test_a_failed_repair_does_fail_fix(self, monkeypatch, capsys):
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        monkeypatch.setattr("server.cli.doctor.read_state", lambda: None)
        monkeypatch.setattr("server.cli.doctor._report_menubar", lambda fix=False: (True, False))
        assert _run(args_fix=True) != 0

    def test_fix_fails_when_the_repair_fails(self, monkeypatch, capsys):
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: False)
        monkeypatch.setattr("server.cli.doctor._report_external_tools", lambda fix: None)
        monkeypatch.setattr("server.cli.doctor._report_service_health", lambda fix: True)
        self._server(monkeypatch, {"adb": True})
        assert _run(args_fix=True) != 0

    def test_a_failed_repair_still_reports_the_other_sections(self, monkeypatch, capsys):
        """It used to sys.exit(1) inside the deps section, so the run where most
        had gone wrong printed the least."""
        monkeypatch.setattr("server.cli.doctor._report_python_deps", lambda fix: False)
        monkeypatch.setattr("server.cli.doctor._report_external_tools",
                            lambda fix: print("EXTERNAL"))
        monkeypatch.setattr("server.cli.doctor._report_held_sessions", lambda: print("SESSIONS"))
        def services(fix):
            print("SERVICES")
            return True

        monkeypatch.setattr("server.cli.doctor._report_service_health", services)
        self._server(monkeypatch, {"adb": True})
        _run(args_fix=True)
        out = capsys.readouterr().out
        assert "EXTERNAL" in out and "SERVICES" in out

    def test_a_null_tool_list_is_not_reported_as_an_unreachable_server(
        self, stub_sections, monkeypatch, capsys
    ):
        """`.get(k, {})` defaults only on a missing key, so an explicit null
        produced a dangling "not checked — " with no reason at all."""
        monkeypatch.setattr("server.cli.doctor.read_state", lambda: {"server_port": 9100})
        monkeypatch.setattr("server.cli.doctor.is_server_healthy", lambda port: True)
        monkeypatch.setattr("server.cli.doctor.fetch_tools", lambda port: {"tools": None})
        code = _run()
        out = capsys.readouterr().out
        assert "without a tool list" in out
        assert "not checked — \n" not in out
        assert code != 0


class TestTheScreenMirrorSection:
    """Which build of the menu bar's Screen Mirror app is installed, and
    whether these sources make it (stale preview app)."""

    def _section(self, monkeypatch, tmp_path, *, stamp, expected="b" * 64, windows=(),
                 refreshed=None):
        from server.device.media import preview

        bundle = tmp_path / "Quern Preview.app"
        binary = bundle / "Contents" / "MacOS" / "ios-preview"
        binary.parent.mkdir(parents=True)
        binary.write_text("compiled")
        monkeypatch.setattr("platform.system", lambda: "Darwin")
        monkeypatch.setattr(preview, "bundle_paths", lambda: (bundle, binary))
        monkeypatch.setattr(preview, "read_stamp", lambda b: stamp)
        monkeypatch.setattr(preview, "expected_digest", lambda: expected)
        monkeypatch.setattr(preview, "stale_mirror_pids", lambda b: list(windows))
        monkeypatch.setattr("server.get_version", lambda: "0.26.0-beta.4")
        calls = []

        def refresh():
            calls.append(True)
            if isinstance(refreshed, Exception):
                raise refreshed
            return refreshed

        monkeypatch.setattr(preview, "refresh_preview_app", refresh)
        # The real section: the autouse fixture above stubs the module's.
        return REAL_SCREEN_MIRROR, calls

    def test_a_current_build_says_its_version_and_build(self, monkeypatch, tmp_path, capsys):
        from server.device.media.preview import BundleStamp

        report, _ = self._section(monkeypatch, tmp_path,
                                  stamp=BundleStamp("0.26.0-beta.4", "b" * 64))

        assert report(False) == (True, None)
        assert "0.26.0-beta.4 (bbbbbbbb), current" in capsys.readouterr().out

    def test_an_unstamped_build_is_out_of_date(self, monkeypatch, tmp_path, capsys):
        """This Mac's, before the fix: built Sep 11, before stamps."""
        from server.device.media.preview import BundleStamp

        report, calls = self._section(monkeypatch, tmp_path, stamp=BundleStamp(None, None))

        assert report(False) == (True, None)
        out = capsys.readouterr().out
        assert "before versions were stamped: out of date" in out
        assert calls == [], "plain doctor must not rebuild"

    def test_an_old_window_is_named(self, monkeypatch, tmp_path, capsys):
        from server.device.media.preview import BundleStamp

        report, _ = self._section(monkeypatch, tmp_path,
                                  stamp=BundleStamp("0.26.0-beta.4", "b" * 64), windows=[63800])

        report(False)
        assert "running an older build: pid 63800" in capsys.readouterr().out

    def test_fix_brings_it_up_to_date(self, monkeypatch, tmp_path, capsys):
        from server.device.media.preview import BundleStamp, PreviewRefresh

        report, calls = self._section(
            monkeypatch, tmp_path, stamp=BundleStamp(None, None),
            refreshed=PreviewRefresh(rebuilt=True, relaunched=[63800], reopened=True))

        assert report(True) == (True, True)
        assert calls == [True]
        assert "up to date -- reopened" in capsys.readouterr().out

    def test_fix_that_quit_a_window_it_could_not_reopen_says_so(
        self, monkeypatch, tmp_path, capsys,
    ):
        from server.device.media.preview import BundleStamp, PreviewRefresh

        report, _ = self._section(
            monkeypatch, tmp_path, stamp=BundleStamp(None, None),
            refreshed=PreviewRefresh(rebuilt=True, relaunched=[63800], reopened=False))

        assert report(True) == (True, True)
        assert "could not reopen it" in capsys.readouterr().out

    def test_a_ps_that_could_not_look_is_not_a_clean_check(self, monkeypatch, tmp_path, capsys):
        """"No old windows" and "could not look" must not read alike."""
        from server.device.media.preview import BundleStamp

        report, _ = self._section(monkeypatch, tmp_path,
                                  stamp=BundleStamp("0.26.0-beta.4", "b" * 64))
        from server.device.media import preview
        monkeypatch.setattr(preview, "stale_mirror_pids", lambda b: None)

        assert report(False) == (False, None)
        assert "could not look for windows" in capsys.readouterr().out

    def test_fix_that_cannot_build_is_a_failed_repair(self, monkeypatch, tmp_path, capsys):
        from server.device.media.preview import BundleStamp

        report, _ = self._section(monkeypatch, tmp_path, stamp=BundleStamp(None, None),
                                  refreshed=RuntimeError("swiftc not found"))

        assert report(True) == (True, False)
        assert "could not: swiftc not found" in capsys.readouterr().out

    def test_fix_whose_old_window_would_not_quit_is_a_failed_repair(
        self, monkeypatch, tmp_path, capsys,
    ):
        """Built, but the person still sees the old app: not repaired."""
        from server.device.media.preview import BundleStamp, PreviewRefresh

        report, _ = self._section(
            monkeypatch, tmp_path, stamp=BundleStamp("0.26.0-beta.4", "b" * 64),
            windows=[63800], refreshed=PreviewRefresh(rebuilt=False, left_running=[63800]))

        assert report(True) == (True, False)

    def test_a_current_build_with_an_old_version_is_not_out_of_date(
        self, monkeypatch, tmp_path, capsys,
    ):
        from server.device.media.preview import BundleStamp

        report, calls = self._section(monkeypatch, tmp_path,
                                      stamp=BundleStamp("0.26.0-beta.3", "b" * 64))

        assert report(True) == (True, None)
        assert calls == []
        assert "the build is current" in capsys.readouterr().out

    def test_a_current_signed_build_is_current_whatever_its_version(
        self, monkeypatch, tmp_path, capsys,
    ):
        """A signed release copy keeps the version it was built with (#662):
        not out of date, and nothing to rewrite."""
        from server.device.media import preview
        from server.device.media.preview import BundleStamp

        report, calls = self._section(monkeypatch, tmp_path,
                                      stamp=BundleStamp("0.26.0", "b" * 64))
        monkeypatch.setattr(preview, "is_sealed", lambda b: True)

        assert report(True) == (True, None)
        assert calls == []
        assert "a signed build keeps its own version" in capsys.readouterr().out


class TestTheMediaEngineSection:
    """Whether the installed quern-media is the build these sources make."""

    def _section(self, monkeypatch, tmp_path, *, installed, expected="b" * 64, built=True,
                 rebuild=None, xcode=True, owns=True):
        from server.device.media import media_engine, preview

        binary = tmp_path / "quern-media"
        if built:
            binary.write_text("compiled")
        monkeypatch.setattr("platform.system", lambda: "Darwin")
        monkeypatch.setattr(media_engine, "binary_path", lambda: binary)
        state = {"installed": installed}
        monkeypatch.setattr(media_engine, "installed_digest", lambda: state["installed"])
        monkeypatch.setattr(media_engine, "expected_digest", lambda: expected)
        monkeypatch.setattr("server.device.ios._xcode.xcode_available", lambda: xcode)
        monkeypatch.setattr(preview, "_owns_the_bin_dir", lambda: owns)
        calls = []

        def build(force=False):
            calls.append(force)
            if isinstance(rebuild, Exception):
                raise rebuild
            if rebuild != "kept the old one":
                state["installed"] = expected
            return binary

        monkeypatch.setattr(media_engine, "build_media_engine_sync", build)
        return REAL_MEDIA_ENGINE, calls

    def test_a_current_build_says_so(self, monkeypatch, tmp_path, capsys):
        report, calls = self._section(monkeypatch, tmp_path, installed="b" * 64)

        assert report(True) == (True, None)
        assert calls == [], "a current build is not rebuilt, even by --fix"
        assert "bbbbbbbb, current" in capsys.readouterr().out

    def test_an_unstamped_build_is_out_of_date(self, monkeypatch, tmp_path, capsys):
        """Every build before this change: no stamp beside it."""
        report, calls = self._section(monkeypatch, tmp_path, installed=None)

        assert report(False) == (True, None)
        assert calls == [], "plain doctor must not rebuild"
        out = capsys.readouterr().out
        assert "a build with no stamp for it: out of date, these sources build bbbbbbbb" in out

    def test_another_build_is_out_of_date(self, monkeypatch, tmp_path, capsys):
        report, _ = self._section(monkeypatch, tmp_path, installed="a" * 64)

        report(False)
        assert "aaaaaaaa: out of date" in capsys.readouterr().out

    def test_fix_rebuilds_it(self, monkeypatch, tmp_path, capsys):
        report, calls = self._section(monkeypatch, tmp_path, installed=None)

        assert report(True) == (True, True)
        assert calls == [False]
        assert "up to date" in capsys.readouterr().out

    def test_fix_that_cannot_build_is_a_failed_repair(self, monkeypatch, tmp_path, capsys):
        report, _ = self._section(monkeypatch, tmp_path, installed=None,
                                  rebuild=RuntimeError("swift not found"))

        assert report(True) == (True, False)
        assert "could not: swift not found" in capsys.readouterr().out

    def test_not_built_is_not_a_failure(self, monkeypatch, tmp_path, capsys):
        report, calls = self._section(monkeypatch, tmp_path, installed=None, built=False)

        assert report(True) == (True, None)
        assert calls == []
        assert "not built" in capsys.readouterr().out

    def test_sources_that_cannot_be_read_are_not_a_clean_check(
        self, monkeypatch, tmp_path, capsys,
    ):
        from server.device.media import media_engine

        report, _ = self._section(monkeypatch, tmp_path, installed=None)

        def unreadable():
            raise PermissionError("Package.swift")

        monkeypatch.setattr(media_engine, "expected_digest", unreadable)
        assert report(False) == (False, None)
        assert "could not be checked" in capsys.readouterr().out

    def test_fix_that_kept_the_old_build_is_a_failed_repair(self, monkeypatch, tmp_path, capsys):
        """Without a toolchain the build uses the installed binary rather than
        fail, so "it returned" is not "it rebuilt"."""
        report, _ = self._section(monkeypatch, tmp_path, installed=None,
                                  rebuild="kept the old one")

        assert report(True) == (True, False)
        assert "still the old build" in capsys.readouterr().out

    @pytest.mark.parametrize(("xcode", "owns", "hint"), [
        (True, True, "rebuilt when the server next starts"),
        (False, True, "needs the developer tools"),
        (True, False, "from the checkout this Mac's quern runs"),
    ])
    def test_the_hint_is_what_will_actually_happen(
        self, monkeypatch, tmp_path, capsys, xcode, owns, hint,
    ):
        """The server's start-up check skips a Mac without the tools and a
        checkout that does not own the bin dir: "rebuilt at the next start"
        was false for both (review)."""
        report, _ = self._section(monkeypatch, tmp_path, installed=None, xcode=xcode, owns=owns)

        report(False)
        out = capsys.readouterr().out
        assert hint in out
        if hint != "rebuilt when the server next starts":
            assert "rebuilt when the server next starts" not in out
