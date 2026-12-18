"""Tests for server/lifecycle/setup.py — environment checks and setup logic."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from server.lifecycle.setup import (
    PYTHON_MAX,
    PYTHON_MIN,
    CheckResult,
    CheckStatus,
    SetupReport,
    _brew_install,
    _diagnose_developer_dir,
    _fix_developer_dir_for_setup,
    _home_is_on_external,
    _is_apple_silicon,
    _read_manifest,
    _record_install,
    _sim_bridge_supported,
    _write_manifest,
    _xcode_major_version,
    check_booted_simulators,
    check_homebrew,
    check_libimobiledevice,
    check_mitmdump,
    check_mitmproxy_cert,
    check_node,
    check_platform,
    check_pymobiledevice3,
    check_python,
    check_venv,
    check_vpn,
    check_xcode_cli_tools,
    create_venv,
    install_cert_simulator,
    run_uninstall,
)

# ── Helpers ──────────────────────────────────────────────────────────────


def _mock_run(stdout: str = "", stderr: str = "", returncode: int = 0):
    """Create a mock subprocess.run result."""
    result = MagicMock()
    result.stdout = stdout
    result.stderr = stderr
    result.returncode = returncode
    return result


def _patch_run(return_value):
    """Patch subprocess.run in the setup module."""
    return patch("server.lifecycle.setup.subprocess.run", return_value=return_value)


def _patch_which(mapping: dict[str, str | None]):
    """Patch shutil.which to return values based on a mapping."""

    def fake_which(name):
        return mapping.get(name)

    return patch("server.lifecycle.setup.shutil.which", side_effect=fake_which)


# ── SetupReport ──────────────────────────────────────────────────────────


class TestSetupReport:
    def test_empty_report(self):
        report = SetupReport()
        assert not report.has_errors
        assert not report.has_warnings

    def test_has_errors(self):
        report = SetupReport()
        report.add(CheckResult("A", CheckStatus.OK, "fine"))
        report.add(CheckResult("B", CheckStatus.MISSING, "gone"))
        assert report.has_errors

    def test_has_warnings(self):
        report = SetupReport()
        report.add(CheckResult("A", CheckStatus.OK, "fine"))
        report.add(CheckResult("B", CheckStatus.WARNING, "hmm"))
        assert report.has_warnings
        assert not report.has_errors

    def test_all_ok(self):
        report = SetupReport()
        report.add(CheckResult("A", CheckStatus.OK, "fine"))
        report.add(CheckResult("B", CheckStatus.OK, "fine"))
        assert not report.has_errors
        assert not report.has_warnings


# ── CheckResult ──────────────────────────────────────────────────────────


class TestCheckResult:
    def test_icons(self):
        assert CheckResult("x", CheckStatus.OK, "").icon == "✓"
        assert CheckResult("x", CheckStatus.WARNING, "").icon == "⚠"
        assert CheckResult("x", CheckStatus.MISSING, "").icon == "✗"
        assert CheckResult("x", CheckStatus.ERROR, "").icon == "✗"
        assert CheckResult("x", CheckStatus.SKIPPED, "").icon == "–"


# ── Platform check ───────────────────────────────────────────────────────


class TestCheckPlatform:
    def test_macos(self):
        with (
            patch("server.lifecycle.setup.platform.system", return_value="Darwin"),
            patch(
                "server.lifecycle.setup.platform.mac_ver", return_value=("15.2", ("", "", ""), "")
            ),
        ):
            result = check_platform()
            assert result.status == CheckStatus.OK
            assert "15.2" in result.message

    def test_linux(self):
        with patch("server.lifecycle.setup.platform.system", return_value="Linux"):
            result = check_platform()
            assert result.status == CheckStatus.WARNING
            assert "Linux" in result.message


# ── Python check ─────────────────────────────────────────────────────────


class TestCheckPython:
    def test_good_version(self):
        with patch.object(sys, "version_info", (3, 12, 1, "final", 0)):
            result = check_python()
            assert result.status == CheckStatus.OK
            assert "3.12.1" in result.message

    def test_minimum_version(self):
        with patch.object(sys, "version_info", (PYTHON_MIN[0], PYTHON_MIN[1], 0, "final", 0)):
            result = check_python()
            assert result.status == CheckStatus.OK

    def test_maximum_version(self):
        with patch.object(sys, "version_info", (PYTHON_MAX[0], PYTHON_MAX[1], 9, "final", 0)):
            result = check_python()
            assert result.status == CheckStatus.OK

    def test_old_version(self):
        with patch.object(sys, "version_info", (3, 10, 5, "final", 0)), \
                patch("server.lifecycle.setup._which", return_value=None):
            result = check_python()
            assert result.status == CheckStatus.ERROR
            assert result.fixable

    def test_old_version_with_a_supported_one_on_path(self):
        """Nothing to install: the venv is built with the supported one. This
        used to offer Homebrew's anyway, default yes (#455 review)."""
        with patch.object(sys, "version_info", (3, 9, 6, "final", 0)), \
                patch("server.lifecycle.setup._which",
                      side_effect=lambda n: "/opt/homebrew/bin/python3.12" if n == "python3.12" else None):
            result = check_python()
            assert result.status == CheckStatus.OK
            assert "python3.12" in result.message

    def test_too_new_version_with_supported_available(self):
        """Above max but a supported python exists — OK with note."""

        def mock_which(name):
            if name == "python3.13":
                return None
            if name == "python3.12":
                return "/usr/bin/python3.12"
            return None

        with patch.object(sys, "version_info", (3, 99, 0, "final", 0)):
            with patch("server.lifecycle.setup._which", side_effect=mock_which):
                result = check_python()
                assert result.status == CheckStatus.OK
                assert "python3.12" in result.message

    def test_too_new_version_no_supported(self):
        """Above max and no supported python — WARNING + fixable."""
        with patch.object(sys, "version_info", (3, 99, 0, "final", 0)):
            with patch("server.lifecycle.setup._which", return_value=None):
                result = check_python()
                assert result.status == CheckStatus.WARNING
                assert result.fixable
                assert "3.11" in result.message


# ── Virtual environment check ───────────────────────────────────────────


class TestCheckVenv:
    def test_in_venv(self):
        with patch("server.lifecycle.setup.sys") as mock_sys:
            mock_sys.prefix = "/some/path/.venv"
            mock_sys.base_prefix = "/usr/local"
            result = check_venv()
            assert result.status == CheckStatus.OK
            assert ".venv" in result.message

    def test_not_in_venv_existing(self, tmp_path):
        # .venv exists but not activated
        venv_dir = tmp_path / ".venv"
        venv_dir.mkdir()
        (tmp_path / "pyproject.toml").write_text("")
        with (
            patch("server.lifecycle.setup.sys") as mock_sys,
            patch("server.lifecycle.setup._find_project_root", return_value=tmp_path),
        ):
            mock_sys.prefix = "/usr/local"
            mock_sys.base_prefix = "/usr/local"
            result = check_venv()
            assert result.status == CheckStatus.WARNING
            assert "Not activated" in result.message
            assert not result.fixable

    def test_not_in_venv_no_existing(self, tmp_path):
        # No .venv at all
        (tmp_path / "pyproject.toml").write_text("")
        with (
            patch("server.lifecycle.setup.sys") as mock_sys,
            patch("server.lifecycle.setup._find_project_root", return_value=tmp_path),
        ):
            mock_sys.prefix = "/usr/local"
            mock_sys.base_prefix = "/usr/local"
            result = check_venv()
            assert result.status == CheckStatus.WARNING
            assert result.fixable

    def test_not_in_venv_no_project_root(self):
        with (
            patch("server.lifecycle.setup.sys") as mock_sys,
            patch("server.lifecycle.setup._find_project_root", return_value=None),
        ):
            mock_sys.prefix = "/usr/local"
            mock_sys.base_prefix = "/usr/local"
            result = check_venv()
            assert result.status == CheckStatus.WARNING
            assert result.fixable


class _FakePip:
    """Stands in for `subprocess.Popen` running pip.

    `waits` is how many heartbeat intervals pass before pip exits; past that,
    `wait` returns. Records the command and writes `output` to the log file pip
    was given, as pip would.
    """

    def __init__(self, returncode=0, waits=0, output="pip says hello\n", never_exits=False):
        self.returncode_to_be = returncode
        self.waits = waits
        self.output = output
        self.never_exits = never_exits
        self.cmd = None
        self.killed = False

    def __call__(self, cmd, stdout=None, **kwargs):
        self.cmd = cmd
        if stdout is not None and self.output:
            stdout.write(self.output)
            stdout.flush()
        self.returncode = None
        return self

    def wait(self, timeout=None):
        if self.killed:
            self.returncode = -9
            return self.returncode
        if self.never_exits or self.waits > 0:
            self.waits -= 1
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        self.returncode = self.returncode_to_be
        return self.returncode

    def kill(self):
        self.killed = True


def _venv_ok(cmd, **kwargs):
    # `python -m venv <path>`: make the directory, so the log has somewhere to go.
    Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
    return _mock_run()


class TestCreateVenv:
    def _create(self, tmp_path, pip, python=None, venv=_venv_ok, pins=None):
        pins = pins if pins is not None else []
        with (
            patch("server.lifecycle.setup.subprocess.run", side_effect=venv),
            patch("server.lifecycle.setup.subprocess.Popen", pip),
            patch("server.lifecycle.setup._find_best_python", return_value="/usr/bin/python3"),
            patch("server.lifecycle.security_pins.apply",
                  side_effect=lambda p, cwd=None: pins.append(p)),
        ):
            return create_venv(tmp_path, python=python)

    def test_the_security_overrides_follow_the_install(self, tmp_path):
        """mitmproxy's cap puts Brotli 1.2.0 in; 1.2.1 goes on after it."""
        pins = []
        assert self._create(tmp_path, _FakePip(), pins=pins) is True
        assert pins == [str(tmp_path / ".venv" / "bin" / "pip")]

    def test_no_override_after_a_failed_install(self, tmp_path):
        pins = []
        assert self._create(tmp_path, _FakePip(returncode=1), pins=pins) is False
        assert pins == []

    def test_success(self, tmp_path):
        pip = _FakePip()
        assert self._create(tmp_path, pip) is True
        assert pip.cmd[1:3] == ["install", "-e"]

    def test_venv_creation_fails(self, tmp_path):
        pip = _FakePip()
        assert self._create(
            tmp_path, pip, venv=lambda *a, **k: _mock_run(stderr="error", returncode=1),
        ) is False
        assert pip.cmd is None, "pip ran against a venv that was never created"

    def test_pip_install_fails(self, tmp_path, capsys):
        pip = _FakePip(returncode=1, output="Collecting x\nERROR: no matching distribution\n")
        assert self._create(tmp_path, pip) is False
        out = capsys.readouterr().out
        assert "no matching distribution" in out, "the error pip gave was not shown"
        assert "pip-install.log" in out, "the user was not told where the full output is"

    def test_pip_output_goes_to_the_log_not_the_terminal(self, tmp_path, capsys):
        """#456: a first install is hundreds of lines; they belong in a file."""
        pip = _FakePip(output="Collecting fastapi\nDownloading fastapi\n")
        assert self._create(tmp_path, pip) is True
        out = capsys.readouterr().out
        assert "Collecting fastapi" not in out
        assert "Collecting fastapi" in (tmp_path / ".venv" / "pip-install.log").read_text()

    def test_a_long_install_says_it_is_still_going(self, tmp_path, capsys):
        pip = _FakePip(waits=2)
        assert self._create(tmp_path, pip) is True
        assert capsys.readouterr().out.count("still installing") == 2

    def test_an_install_that_never_finishes_is_killed_and_reported(self, tmp_path, monkeypatch, capsys):
        from server.lifecycle import setup
        monkeypatch.setattr(setup, "PIP_INSTALL_TIMEOUT", 3 * setup.PIP_HEARTBEAT)
        pip = _FakePip(never_exits=True)
        assert self._create(tmp_path, pip) is False
        assert pip.killed, "a timed-out pip was left running"
        assert "pip install failed" in capsys.readouterr().out

    def test_a_tarball_install_gets_no_dev_extras(self, tmp_path):
        """#456: pytest and ruff are no use to someone who installed quern."""
        pip = _FakePip()
        self._create(tmp_path, pip)
        assert pip.cmd[-1] == str(tmp_path)

    def test_a_git_worktree_gets_the_dev_extras(self, tmp_path):
        """In a worktree `.git` is a file, not a directory."""
        (tmp_path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        pip = _FakePip()
        self._create(tmp_path, pip)
        assert pip.cmd[-1] == f"{tmp_path}[dev]"

    def test_ctrl_c_stops_pip_too(self, tmp_path):
        """pip runs in its own session, so Ctrl-C reaches setup alone; left
        running, it would go on installing into a venv nobody will use."""
        class Interrupted(_FakePip):
            def wait(self, timeout=None):
                if self.killed:
                    return -9
                raise KeyboardInterrupt
        pip = Interrupted()
        with pytest.raises(KeyboardInterrupt):
            self._create(tmp_path, pip)
        assert pip.killed

    def test_a_git_clone_gets_the_dev_extras(self, tmp_path):
        (tmp_path / ".git").mkdir()
        pip = _FakePip()
        self._create(tmp_path, pip)
        assert pip.cmd[-1] == f"{tmp_path}[dev]"

    def test_it_builds_with_the_interpreter_it_is_given(self, tmp_path):
        """#455: setup passes the Python it just installed, by path."""
        seen = []

        def venv(cmd, **kwargs):
            seen.append(cmd[0])
            return _venv_ok(cmd, **kwargs)

        self._create(tmp_path, _FakePip(), python="/opt/homebrew/opt/python@3.13/bin/python3.13",
                     venv=venv)
        assert seen == ["/opt/homebrew/opt/python@3.13/bin/python3.13"]


# ── Homebrew check ───────────────────────────────────────────────────────


class TestCheckHomebrew:
    def test_installed(self):
        with (
            _patch_which({"brew": "/opt/homebrew/bin/brew"}),
            _patch_run(_mock_run(stdout="Homebrew 4.2.0")),
        ):
            result = check_homebrew()
            assert result.status == CheckStatus.OK
            assert "Homebrew" in result.message

    def test_not_installed(self):
        with _patch_which({"brew": None}):
            result = check_homebrew()
            assert result.status == CheckStatus.MISSING
            assert "brew.sh" in result.detail


# ── libimobiledevice check ───────────────────────────────────────────────


class TestCheckLibimobiledevice:
    def test_installed(self):
        with (
            _patch_which({"idevicesyslog": "/opt/homebrew/bin/idevicesyslog"}),
            _patch_run(_mock_run(stdout="idevicesyslog 1.3.0")),
        ):
            result = check_libimobiledevice()
            assert result.status == CheckStatus.OK

    def test_not_installed(self):
        with _patch_which({"idevicesyslog": None}):
            result = check_libimobiledevice()
            assert result.status == CheckStatus.MISSING
            assert result.fixable


# ── Xcode CLI Tools check ───────────────────────────────────────────────


class TestXcodeMajorVersion:
    def test_parses_xcode_26(self):
        out = "Xcode 26.0\nBuild version 17A1234\n"
        with _patch_run(_mock_run(stdout=out, returncode=0)):
            assert _xcode_major_version() == 26

    def test_parses_older_xcode(self):
        out = "Xcode 15.4\nBuild version 15F31d\n"
        with _patch_run(_mock_run(stdout=out, returncode=0)):
            assert _xcode_major_version() == 15

    def test_missing_xcodebuild_returns_none(self):
        with _patch_run(_mock_run(stdout="", returncode=127)):
            assert _xcode_major_version() is None

    def test_unrecognized_output_returns_none(self):
        with _patch_run(_mock_run(stdout="something else\n", returncode=0)):
            assert _xcode_major_version() is None


class TestSimBridgeSupported:
    def test_xcode_26_apple_silicon(self):
        with patch("server.lifecycle.setup._is_apple_silicon", return_value=True):
            with patch(
                "server.lifecycle.setup._xcode_major_version", return_value=26
            ):
                assert _sim_bridge_supported() is True

    def test_xcode_25_apple_silicon(self):
        with patch("server.lifecycle.setup._is_apple_silicon", return_value=True):
            with patch(
                "server.lifecycle.setup._xcode_major_version", return_value=25
            ):
                assert _sim_bridge_supported() is False

    def test_intel_mac_with_xcode_26(self):
        """Measured on an Intel MacBook Pro with Xcode 26.3 (#748): sim-bridge
        builds, reads and taps there, so idb is not required."""
        with patch("server.lifecycle.setup._is_apple_silicon", return_value=False):
            with patch(
                "server.lifecycle.setup._xcode_major_version", return_value=26
            ):
                assert _sim_bridge_supported() is True

    def test_intel_mac_with_xcode_25(self):
        """The Xcode bound still applies on Intel."""
        with patch("server.lifecycle.setup._is_apple_silicon", return_value=False):
            with patch(
                "server.lifecycle.setup._xcode_major_version", return_value=25
            ):
                assert _sim_bridge_supported() is False

    def test_xcodebuild_missing(self):
        with patch("server.lifecycle.setup._is_apple_silicon", return_value=True):
            with patch(
                "server.lifecycle.setup._xcode_major_version", return_value=None
            ):
                assert _sim_bridge_supported() is False

    def test_real_platform_machine_call_does_not_crash(self):
        # Sanity check on the actual host — we just want this not to raise.
        assert isinstance(_is_apple_silicon(), bool)


class TestCheckXcodeCliTools:
    def test_installed_with_simctl(self):
        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            _patch_run(_mock_run(stdout="usage: simctl...")),
        ):
            result = check_xcode_cli_tools()
            assert result.status == CheckStatus.OK
            assert "simctl" in result.message

    def test_not_installed(self):
        with (
            _patch_which({"xcrun": None}),
            patch("server.lifecycle.setup._is_apple_silicon", return_value=True),
        ):
            result = check_xcode_cli_tools()
            assert result.status == CheckStatus.SKIPPED
            assert "xcode-select" in result.detail

    def test_on_an_intel_mac_they_are_still_required(self):
        """Homebrew needs them to install bottles there (CodeRabbit on #711)."""
        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            patch("server.lifecycle.setup.xcode_available", return_value=False),
            patch("server.lifecycle.setup._is_apple_silicon", return_value=False),
        ):
            result = check_xcode_cli_tools()
        assert result.status == CheckStatus.MISSING and "Intel" in result.detail

    def test_no_developer_directory_is_not_a_failure(self):
        """#664 phase 5: measured on a Mac with no developer tools, Homebrew
        installed everything from bottles and an iPhone was set up in full;
        the check alone failed setup."""
        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            patch("server.lifecycle.setup.xcode_available", return_value=False),
            patch("server.lifecycle.setup._is_apple_silicon", return_value=True),
        ):
            result = check_xcode_cli_tools()
        assert result.status == CheckStatus.SKIPPED
        assert "iOS 27" in result.detail and "xcode-select --install" in result.detail

    def test_xcrun_without_simctl(self):
        def side_effect(cmd, **kwargs):
            return _mock_run(stdout="", returncode=1)

        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch("server.lifecycle.setup._diagnose_developer_dir", return_value=None),
        ):
            result = check_xcode_cli_tools()
            assert result.status == CheckStatus.WARNING

    def test_xcrun_stale_developer_dir(self):
        """When Xcode is renamed, simctl fails and we diagnose the stale path."""
        def side_effect(cmd, **kwargs):
            return _mock_run(stdout="", returncode=1)

        diagnosis = (
            "xcode-select points to '/Applications/Xcode.app/Contents/Developer' "
            "which does not exist. Found Xcode at '/Applications/Xcode 26.3.app'. "
            "Fix with: sudo xcode-select -s '/Applications/Xcode 26.3.app/Contents/Developer'"
        )
        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch("server.lifecycle.setup._diagnose_developer_dir", return_value=diagnosis),
        ):
            result = check_xcode_cli_tools()
            assert result.status == CheckStatus.ERROR
            assert "developer dir mismatch" in result.message
            assert "xcode-select -s" in result.detail


class TestDiagnoseDeveloperDir:
    def test_valid_developer_dir(self, tmp_path):
        """When developer dir exists, returns None."""
        dev_dir = tmp_path / "Xcode.app" / "Contents" / "Developer"
        dev_dir.mkdir(parents=True)

        def side_effect(cmd, **kwargs):
            return _mock_run(stdout=str(dev_dir))

        with patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect):
            assert _diagnose_developer_dir() is None

    def test_stale_developer_dir_with_renamed_xcode(self, tmp_path):
        """When Xcode is renamed, suggests xcode-select -s with correct path."""
        stale_dir = str(tmp_path / "Xcode.app" / "Contents" / "Developer")
        # Create the renamed Xcode with valid Contents/Developer
        renamed_xcode = tmp_path / "Xcode 26.3.app"
        (renamed_xcode / "Contents" / "Developer").mkdir(parents=True)

        def side_effect(cmd, **kwargs):
            if cmd == ["xcode-select", "-p"]:
                return _mock_run(stdout=stale_dir)
            return _mock_run(returncode=1)

        # Patch /Applications glob to return our tmp_path renamed xcode
        with (
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch("server.lifecycle.setup.Path.glob",
                  return_value=sorted([renamed_xcode])),
        ):
            result = _diagnose_developer_dir()
            assert result is not None
            assert "does not exist" in result
            assert "xcode-select -s" in result
            assert "Xcode 26.3.app" in result

    def test_xcode_select_fails(self):
        """When xcode-select -p fails, returns None."""
        def side_effect(cmd, **kwargs):
            return _mock_run(returncode=1)

        with patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect):
            assert _diagnose_developer_dir() is None

    def test_commandlinetools_with_xcode_available(self, tmp_path):
        """When pointing to CommandLineTools, suggests the found Xcode."""
        clt_dir = "/Library/Developer/CommandLineTools"

        renamed_xcode = tmp_path / "Xcode 26.3.app"
        (renamed_xcode / "Contents" / "Developer").mkdir(parents=True)

        def side_effect(cmd, **kwargs):
            if cmd == ["xcode-select", "-p"]:
                return _mock_run(stdout=clt_dir)
            return _mock_run(returncode=1)

        with (
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch("server.lifecycle.setup.Path.glob",
                  return_value=sorted([renamed_xcode])),
        ):
            result = _diagnose_developer_dir()
            assert result is not None
            assert "Command Line Tools" in result
            assert "xcode-select -s" in result


class TestFixDeveloperDirForSetup:
    def test_simctl_already_works(self):
        """Returns None when simctl works fine."""
        def side_effect(cmd, **kwargs):
            return _mock_run(stdout="usage: simctl...")

        with (
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch.dict(os.environ, {}, clear=False),
        ):
            # Ensure DEVELOPER_DIR is not set
            os.environ.pop("DEVELOPER_DIR", None)
            assert _fix_developer_dir_for_setup() is None

    def test_fixes_renamed_xcode(self, tmp_path):
        """Sets DEVELOPER_DIR and returns message when Xcode is renamed."""
        renamed_xcode = tmp_path / "Xcode 26.3.app"
        candidate = renamed_xcode / "Contents" / "Developer"
        candidate.mkdir(parents=True)

        call_count = 0

        def side_effect(cmd, **kwargs):
            nonlocal call_count
            call_count += 1
            if cmd[:3] == ["xcrun", "simctl", "help"]:
                # First call: fails (before fix). Second call: succeeds (after fix).
                if call_count <= 1:
                    return _mock_run(returncode=1)
                return _mock_run(stdout="usage: simctl...")
            if cmd == ["xcode-select", "-p"]:
                return _mock_run(stdout="/Applications/Xcode.app/Contents/Developer")
            return _mock_run(returncode=1)

        with (
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
            patch("server.lifecycle.setup.Path.glob",
                  return_value=sorted([renamed_xcode])),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("DEVELOPER_DIR", None)
            result = _fix_developer_dir_for_setup()
            assert result is not None
            assert "Xcode 26.3.app" in result
            assert "xcode-select -s" in result
            assert os.environ.get("DEVELOPER_DIR") == str(candidate)
            # Clean up
            del os.environ["DEVELOPER_DIR"]


# ── mitmdump check ───────────────────────────────────────────────────────


class TestCheckMitmdump:
    def test_installed(self):
        with (
            _patch_which({"mitmdump": "/usr/local/bin/mitmdump"}),
            _patch_run(_mock_run(stdout="Mitmproxy: 10.2.4")),
        ):
            result = check_mitmdump()
            assert result.status == CheckStatus.OK

    def test_not_installed(self):
        with _patch_which({"mitmdump": None}):
            result = check_mitmdump()
            assert result.status == CheckStatus.MISSING
            assert "mitmproxy" in result.detail


# ── Node.js check ────────────────────────────────────────────────────────


def _sites(**status_by_place):
    """Four NodeSites, OK unless named: `_sites(gui=("missing", None))`."""
    from server.lifecycle import node_env

    keys = {"here": "this command", "login": "login shell",
            "script": "non-interactive shell", "gui": "GUI apps",
            "app": "the Quern app"}
    out = []
    for key, place in keys.items():
        status, version = status_by_place.get(key, (node_env.OK, "v22.23.4"))
        path = None if status == node_env.MISSING else f"/x/{key}/node"
        out.append(node_env.NodeSite(place, "someone", status, path, version))
    return out


class TestCheckNode:
    """#214: the version and the other three places now count, and nothing
    here can make setup fail for an install that has been working."""

    def test_installed_everywhere(self):
        result = check_node(_sites())
        assert result.status == CheckStatus.OK
        assert "v22" in result.message

    def test_a_node_without_the_brotli_fix_is_a_warning_with_its_command(self):
        """CVE-2026-111497: a node that runs the wrapper but lacks the fix is
        said, with the upgrade, and never fails setup -- an update must not
        refuse over it."""
        result = check_node(_sites(gui=("ok", "v22.22.2")))
        assert result.status == CheckStatus.WARNING
        assert "CVE-2026-111497" in result.message and "GUI apps" in result.message
        assert "this command" not in result.message.split("CVE-2026-111497")[1]
        assert "22.23.4" in result.detail and "Run: " in result.detail

    def test_an_end_of_life_line_is_a_warning_too(self):
        result = check_node(_sites(here=("ok", "v23.11.0")))
        assert result.status == CheckStatus.WARNING
        assert "end of life" in result.detail

    def test_an_unfixed_node_that_runs_never_blocks_setup(self):
        """Below the security floor but at or above the wrapper's: it starts the
        wrapper, so it stays a warning -- never mcp_cannot_start's error --
        whether or not this is an update."""
        from server.lifecycle import node_env
        from server.lifecycle.setup import _node_severity, mcp_cannot_start

        sites = [node_env.NodeSite(s.place, s.used_by, node_env.OK, s.path, "v22.22.2")
                 for s in _sites()]
        assert mcp_cannot_start(sites) is False
        result = check_node(sites)
        assert result.status == CheckStatus.WARNING
        for after_update in (False, True):
            assert _node_severity(result, mcp_cannot_start(sites),
                                  after_update=after_update).status == CheckStatus.WARNING

    def test_a_place_that_could_not_tell_gets_no_security_finding(self):
        """#518: a timed-out version check is UNKNOWN, not broken or old, and
        so not unfixed either."""
        from server.lifecycle import node_env

        sites = _sites()
        sites[1] = node_env.NodeSite("login shell", "someone", node_env.UNKNOWN,
                                     "/x/login/node", None, detail="timed out")
        result = check_node(sites)
        assert "CVE-2026-111497" not in result.message
        assert "CVE-2026-111497" not in (result.detail or "")

    def test_a_node_only_elsewhere_still_gets_its_security_note(self):
        """No node here returns early; the one found elsewhere may lack the
        fix, and that was skipped (CodeRabbit, #547)."""
        result = check_node(_sites(here=("missing", None), login=("ok", "v22.22.2")))
        assert result.status == CheckStatus.MISSING
        assert "CVE-2026-111497" in result.detail and "login shell" in result.detail

    def test_a_fixed_node_on_every_line_is_ok(self):
        for version in ("v22.23.4", "v24.22.1", "v26.12.1", "v27.0.0"):
            assert check_node(_sites(here=("ok", version))).status == CheckStatus.OK, version

    def test_not_installed_anywhere_is_offered_a_fix(self):
        """Genuinely absent: installing one is the right offer."""
        result = check_node(_sites(
            here=("missing", None), login=("missing", None),
            script=("missing", None), gui=("missing", None), app=("missing", None),
        ))
        assert result.status == CheckStatus.MISSING
        assert result.fixable
        assert "Not installed" in result.message

    def test_missing_here_but_present_in_a_shell_says_so_instead(self):
        """#339. The user's machine had Node 22 in every shell and none for a
        GUI launch, and setup reported "Not installed" — so the report named
        the wrong problem, and offering to install a second one would not have
        fixed the first being invisible."""
        result = check_node(_sites(here=("missing", None)))

        assert result.status == CheckStatus.MISSING
        assert not result.fixable, "installing another node does not make this one reachable"
        assert "not reachable" in result.message
        assert "Not installed" not in result.message
        assert "terminal" in result.detail.lower(), "says where it will work"
        assert "/x/login/node" in result.detail, "names where it did find one"

    def test_it_does_not_send_you_to_a_terminal_that_has_no_node_either(self):
        """`probe` reports GUI apps and the Quern app as well as the shells. If
        one of those is the only place with a node, a terminal has none — and
        advice naming the wrong place is worse than none, because it sends
        someone to a shell that fails the same way."""
        from server.lifecycle import node_env

        sites = _sites(here=("missing", None))
        sites[1] = node_env.NodeSite("login shell", "someone", node_env.MISSING, None, None)
        sites[2] = node_env.NodeSite("non-interactive shell", "someone",
                                     node_env.MISSING, None, None)
        # Only GUI apps can see one, e.g. via `launchctl config user path`.
        sites[3] = node_env.NodeSite("GUI apps", "someone", node_env.OK,
                                     "/opt/node/bin/node", "v22.21.0")

        result = check_node(sites)

        assert "not reachable" in result.message
        assert "Run this from a terminal" not in result.detail, result.detail
        assert "will not help" in result.detail, result.detail
        assert "gui apps" in result.detail.lower(), "names where it is visible"

    def test_a_login_shell_node_still_says_to_use_a_terminal(self):
        """The ordinary #339 case keeps the advice that works."""
        result = check_node(_sites(here=("missing", None)))

        assert "Run this from a terminal" in result.detail, result.detail

    def test_a_node_elsewhere_that_is_too_old_is_not_called_reachable(self):
        """A Node 18 in the login shell is a different problem with different
        advice, and setup *could* fix it by putting a reachable 22 on the
        search path — so claiming "installed, just not reachable" suppresses
        the one thing that would have worked."""
        from server.lifecycle import node_env

        sites = _sites(here=("missing", None))
        sites[1] = node_env.NodeSite("login shell", "someone", node_env.TOO_OLD,
                                     "/Users/u/.nvm/versions/node/v18.20.4/bin/node", "v18.20.4")
        sites[2] = node_env.NodeSite("non-interactive shell", "someone", node_env.TOO_OLD,
                                     "/Users/u/.nvm/versions/node/v18.20.4/bin/node", "v18.20.4")
        sites[3] = node_env.NodeSite("GUI apps", "someone", node_env.MISSING, None, None)
        sites[4] = node_env.NodeSite("the Quern app", "someone", node_env.MISSING, None, None)

        result = check_node(sites)

        assert "not reachable" not in result.message, result.message
        assert result.fixable, "an install is genuinely the fix here"

    def test_a_broken_node_elsewhere_is_not_called_reachable(self):
        """An asdf shim with no version selected exits non-zero, so it is
        UNUSABLE with a path. It is broken everywhere, not invisible here."""
        from server.lifecycle import node_env

        sites = _sites(here=("missing", None))
        for i in (1, 2, 3, 4):
            sites[i] = node_env.NodeSite(sites[i].place, "someone", node_env.UNUSABLE,
                                         "/Users/u/.asdf/shims/node", None)

        result = check_node(sites)

        assert "not reachable" not in result.message, result.message

    def test_it_names_the_manager_when_it_can(self):
        """Which tool put it there is the difference between a user recognising
        their own setup and reading a generic complaint."""
        from server.lifecycle import node_env

        sites = _sites(here=("missing", None))
        sites[1] = node_env.NodeSite(
            "login shell", "someone", node_env.OK,
            "/Users/u/.local/state/fnm_multishells/800_1789/bin/node", "v22.21.0",
        )
        result = check_node(sites)

        assert "fnm" in result.message, result.message

    def test_node_20_is_a_warning_not_a_pass(self):
        """The old test asserted v20 was OK; the MCP wrapper refuses it."""
        result = check_node(_sites(here=("too_old", "v20.10.0")))
        assert result.status == CheckStatus.WARNING
        assert "22" in result.message

    def test_a_gui_with_no_node_is_named(self):
        result = check_node(_sites(gui=("missing", None)))
        assert result.status == CheckStatus.WARNING
        assert "GUI apps" in result.message
        assert "absolute path" in result.detail

    def test_the_quern_apps_own_row_is_named_separately(self):
        """Two PATHs, two rows: a Homebrew node is invisible to a Dock-launched
        client and visible to the app."""
        result = check_node(_sites(app=("missing", None)))
        assert result.status == CheckStatus.WARNING
        assert "the Quern app" in result.message
        assert "brew install node" in result.detail

    def test_an_unsupported_shell_alone_is_not_a_warning(self):
        result = check_node(_sites(login=("skipped", None), script=("skipped", None)))
        assert result.status == CheckStatus.OK

    def test_the_wrapper_still_builds_on_a_warning(self):
        """Node 20 builds `mcp/dist`. Gating the build on OK would leave it
        stale on exactly the machines the warning is about."""
        from server.lifecycle.setup import _node_can_build

        assert _node_can_build(check_node(_sites(here=("too_old", "v20.10.0"))))
        assert _node_can_build(check_node(_sites(gui=("missing", None))))
        assert not _node_can_build(check_node(_sites(here=("missing", None))))


# ── VPN detection ────────────────────────────────────────────────────────


# ── fb-idb is installed on demand, not a hard dependency ───────────────


class TestFbIdbOnDemand:
    """fb-idb supplies the `idb` CLI, which only Macs with Xcode before 26 use
    (sim-bridge serves 26+). It is not in pyproject.toml; setup installs it
    where idb is the backend."""

    def test_not_a_hard_dependency(self):
        import tomllib

        root = Path(__file__).resolve().parent.parent
        deps = tomllib.loads((root / "pyproject.toml").read_text())["project"]["dependencies"]
        assert not [d for d in deps if d.split(">")[0].split("=")[0].strip().lower() == "fb-idb"]

    def test_installs_the_pinned_requirement_and_records_it(self, tmp_path):
        from server.lifecycle import setup

        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        ok = CheckResult(name="idb (fb-idb)", status=CheckStatus.OK, message="installed")
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup._which", return_value=None),
            patch("server.lifecycle.setup.subprocess.run", return_value=_mock_run(returncode=0)) as run,
            patch("server.lifecycle.setup.check_idb", return_value=ok),
        ):
            assert setup._pip_install_fb_idb() is ok
            assert "fb-idb" in _read_manifest()["pip"]
        cmd = run.call_args.args[0]
        assert cmd[1:] == ["install", setup.FB_IDB_REQUIREMENT]

    def test_a_failed_pip_install_is_an_error_naming_the_requirement(self, tmp_path):
        from server.lifecycle import setup

        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup._which", return_value=None),
            patch("server.lifecycle.setup.subprocess.run", return_value=_mock_run(returncode=1)),
        ):
            result = setup._pip_install_fb_idb()
        assert result.status == CheckStatus.ERROR
        assert setup.FB_IDB_REQUIREMENT in result.detail

    def test_pip_that_cannot_be_executed_is_an_error_not_a_crash(self, tmp_path):
        from server.lifecycle import setup

        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup._which", return_value=None),
            patch("server.lifecycle.setup.subprocess.run", side_effect=PermissionError("pip")),
        ):
            assert setup._pip_install_fb_idb().status == CheckStatus.ERROR


class TestCheckVpn:
    def test_no_vpn(self):
        scutil_out = '* (Disconnected)  "Work VPN"  [com.apple.something]\n'
        route_out = (
            "   route to: default\n"
            "destination: default\n"
            "    gateway: 192.168.1.1\n"
            "  interface: en0\n"
        )
        call_count = 0

        def side_effect(cmd, **kwargs):
            nonlocal call_count
            call_count += 1
            if "scutil" in cmd:
                return _mock_run(stdout=scutil_out)
            if "route" in cmd:
                return _mock_run(stdout=route_out)
            return _mock_run()

        with (
            patch("server.lifecycle.setup.platform.system", return_value="Darwin"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
        ):
            result = check_vpn()
            assert result.status == CheckStatus.OK

    def test_vpn_connected(self):
        scutil_out = '* (Connected)     "Corp VPN"  [com.apple.something]\n'
        route_out = "  interface: en0\n"

        def side_effect(cmd, **kwargs):
            if "scutil" in cmd:
                return _mock_run(stdout=scutil_out)
            if "route" in cmd:
                return _mock_run(stdout=route_out)
            return _mock_run()

        with (
            patch("server.lifecycle.setup.platform.system", return_value="Darwin"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
        ):
            result = check_vpn()
            assert result.status == CheckStatus.WARNING
            assert "Corp VPN" in result.message

    def test_tunnel_interface(self):
        scutil_out = '* (Disconnected)  "VPN"  [com.apple.something]\n'
        route_out = "  interface: utun3\n"

        def side_effect(cmd, **kwargs):
            if "scutil" in cmd:
                return _mock_run(stdout=scutil_out)
            if "route" in cmd:
                return _mock_run(stdout=route_out)
            return _mock_run()

        with (
            patch("server.lifecycle.setup.platform.system", return_value="Darwin"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=side_effect),
        ):
            result = check_vpn()
            assert result.status == CheckStatus.WARNING
            assert "tunnel" in result.message.lower()

    def test_non_macos_skipped(self):
        with patch("server.lifecycle.setup.platform.system", return_value="Linux"):
            result = check_vpn()
            assert result.status == CheckStatus.SKIPPED


# ── mitmproxy cert check ────────────────────────────────────────────────


class TestCheckMitmproxyCert:
    def test_cert_exists(self, tmp_path):
        cert = tmp_path / "mitmproxy-ca-cert.pem"
        cert.write_text("fake cert")
        with patch("server.lifecycle.setup.Path.home", return_value=tmp_path / "fake_home"):
            # Override the cert path construction
            with patch("server.lifecycle.setup.Path.__truediv__", side_effect=Path.__truediv__):
                pass
        # Simpler: just patch the path directly
        fake_cert = tmp_path / ".mitmproxy" / "mitmproxy-ca-cert.pem"
        fake_cert.parent.mkdir(parents=True)
        fake_cert.write_text("fake cert")
        with patch("server.lifecycle.setup.Path.home", return_value=tmp_path):
            result = check_mitmproxy_cert()
            assert result.status == CheckStatus.OK

    def test_cert_missing(self, tmp_path):
        with patch("server.lifecycle.setup.Path.home", return_value=tmp_path):
            result = check_mitmproxy_cert()
            assert result.status == CheckStatus.WARNING


# ── Booted simulators ───────────────────────────────────────────────────


class TestCheckBootedSimulators:
    def test_finds_booted(self):
        json_output = '{"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-17-2": [{"name": "iPhone 15", "udid": "AAAA-BBBB", "state": "Booted"}, {"name": "iPhone 14", "udid": "CCCC-DDDD", "state": "Shutdown"}]}}'  # noqa: E501
        with _patch_run(_mock_run(stdout=json_output)):
            booted = check_booted_simulators()
            assert len(booted) == 1
            assert booted[0]["name"] == "iPhone 15"

    def test_none_booted(self):
        json_output = '{"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-17-2": [{"name": "iPhone 15", "udid": "AAAA-BBBB", "state": "Shutdown"}]}}'  # noqa: E501
        with _patch_run(_mock_run(stdout=json_output)):
            booted = check_booted_simulators()
            assert booted == []

    def test_command_fails(self):
        with _patch_run(_mock_run(returncode=1)):
            assert check_booted_simulators() == []


# ── Home-on-external detection + pymobiledevice3 location check ─────────


class TestHomeOnExternal:
    def test_standard_home_is_not_external(self):
        with patch(
            "server.lifecycle.setup.Path.home",
            return_value=Path("/Users/alice"),
        ):
            assert _home_is_on_external() is False

    def test_volumes_home_is_external(self):
        # The motivating case: macOS user with home moved to an external drive.
        fake_home = MagicMock()
        fake_home.resolve.return_value = Path("/Volumes/Home/jham")
        with patch("server.lifecycle.setup.Path.home", return_value=fake_home):
            assert _home_is_on_external() is True


class TestCheckPymobiledevice3:
    def test_not_installed_returns_warning(self):
        with patch(
            "server.device.ios.tunneld.find_pymobiledevice3_binary",
            return_value=None,
        ):
            result = check_pymobiledevice3()
            assert result.status == CheckStatus.WARNING
            assert "Not installed" in result.message

    def test_installed_under_normal_home_is_ok(self):
        with (
            patch(
                "server.device.ios.tunneld.find_pymobiledevice3_binary",
                return_value=Path(
                    "/Users/alice/.local/pipx/venvs/pymobiledevice3/bin/pymobiledevice3",
                ),
            ),
            patch("server.lifecycle.setup._run", return_value=(0, "9.15.1\n", "")),
            patch(
                "server.lifecycle.setup._home_is_on_external",
                return_value=False,
            ),
        ):
            result = check_pymobiledevice3()
            assert result.status == CheckStatus.OK

    def test_installed_under_external_home_is_flagged(self):
        # Regression: a binary on /Volumes/... is unreachable pre-login,
        # so the tunneld LaunchDaemon can't reach it at boot. Setup needs
        # to surface this so it can offer `sudo pipx install --global`.
        with (
            patch(
                "server.device.ios.tunneld.find_pymobiledevice3_binary",
                return_value=Path(
                    "/Volumes/Home/jham/.local/pipx/venvs/pymobiledevice3/bin/pymobiledevice3",
                ),
            ),
            patch("server.lifecycle.setup._run", return_value=(0, "9.15.1\n", "")),
            patch(
                "server.lifecycle.setup._home_is_on_external",
                return_value=True,
            ),
        ):
            result = check_pymobiledevice3()
            assert result.status == CheckStatus.WARNING
            assert "external home" in result.message
            assert "--global" in (result.detail or "")

    def test_installed_under_usr_local_is_ok_even_with_external_home(self):
        # `sudo pipx install --global` lands at /usr/local — always on the
        # internal disk. That's the resolution we want users to land on,
        # so the check must not flag it.
        with (
            patch(
                "server.device.ios.tunneld.find_pymobiledevice3_binary",
                return_value=Path("/usr/local/bin/pymobiledevice3"),
            ),
            patch("server.lifecycle.setup._run", return_value=(0, "9.15.1\n", "")),
            patch(
                "server.lifecycle.setup._home_is_on_external",
                return_value=True,
            ),
        ):
            result = check_pymobiledevice3()
            assert result.status == CheckStatus.OK


# ── Simulator cert install ───────────────────────────────────────────────


class TestInstallCertSimulator:
    def test_success(self, tmp_path):
        cert = tmp_path / ".mitmproxy" / "mitmproxy-ca-cert.pem"
        cert.parent.mkdir(parents=True)
        cert.write_text("fake cert")

        async def mock_is_installed(ctrl, udid):
            return False

        async def mock_install(ctrl, udid, force=False):
            return True

        with (
            patch("server.lifecycle.setup.Path.home", return_value=tmp_path),
            patch("server.proxy.cert_manager.is_cert_installed", side_effect=mock_is_installed),
            patch("server.proxy.cert_manager.install_cert", side_effect=mock_install),
        ):
            result = install_cert_simulator("AAAA-BBBB", "iPhone 15")
            assert result.status == CheckStatus.OK

    def test_already_installed(self, tmp_path):
        cert = tmp_path / ".mitmproxy" / "mitmproxy-ca-cert.pem"
        cert.parent.mkdir(parents=True)
        cert.write_text("fake cert")

        async def mock_is_installed(ctrl, udid):
            return True

        with (
            patch("server.lifecycle.setup.Path.home", return_value=tmp_path),
            patch("server.proxy.cert_manager.is_cert_installed", side_effect=mock_is_installed),
        ):
            result = install_cert_simulator("AAAA-BBBB", "iPhone 15")
            assert result.status == CheckStatus.OK
            assert "already" in result.message.lower()

    def test_no_cert(self, tmp_path):
        with patch("server.lifecycle.setup.Path.home", return_value=tmp_path):
            result = install_cert_simulator("AAAA-BBBB", "iPhone 15")
            assert result.status == CheckStatus.SKIPPED

    def test_install_fails(self, tmp_path):
        cert = tmp_path / ".mitmproxy" / "mitmproxy-ca-cert.pem"
        cert.parent.mkdir(parents=True)
        cert.write_text("fake cert")

        async def mock_is_installed(ctrl, udid):
            raise RuntimeError("simctl failed")

        with (
            patch("server.lifecycle.setup.Path.home", return_value=tmp_path),
            patch("server.proxy.cert_manager.is_cert_installed", side_effect=mock_is_installed),
        ):
            result = install_cert_simulator("AAAA-BBBB", "iPhone 15")
            assert result.status == CheckStatus.ERROR


# ── Install manifest ───────────────────────────────────────────────────


class TestInstallManifest:
    def test_read_missing_manifest(self, tmp_path):
        with patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "nope.json"):
            data = _read_manifest()
            assert data == {"brew": [], "pip": [], "pipx": [], "pipx_global": []}

    def test_write_and_read(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        with patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path):
            _write_manifest({"brew": ["node"], "pip": [], "pipx": []})
            data = _read_manifest()
            assert data["brew"] == ["node"]

    def test_record_install_deduplicates(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        with patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path):
            _record_install("brew", "node")
            _record_install("brew", "node")
            data = _read_manifest()
            assert data["brew"] == ["node"]

    def test_record_install_multiple(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        with patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path):
            _record_install("brew", "node")
            _record_install("brew", "pipx")
            _record_install("pipx", "pymobiledevice3")
            data = _read_manifest()
            assert data["brew"] == ["node", "pipx"]
            assert data["pipx"] == ["pymobiledevice3"]


# ── brew_install records to manifest ───────────────────────────────────


class TestBrewInstallTracking:
    def test_successful_install_recorded(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        run, _ = TestBrewInstallLongBuilds._runner(install_rc=0, listed="libimobiledevice 1.4.0_3")
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
        ):
            from server.lifecycle.setup import _brew_install

            assert _brew_install("libimobiledevice") is True
            data = _read_manifest()
            assert "libimobiledevice" in data["brew"]

    def test_failed_install_not_recorded(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup.subprocess.run", return_value=_mock_run(returncode=1)),
        ):
            from server.lifecycle.setup import _brew_install

            assert _brew_install("node") is False
            data = _read_manifest()
            assert "node" not in data.get("brew", [])


class TestBrewInstallLongBuilds:
    """#757: source builds outlast any fixed timer, and a non-zero exit is not
    the last word on whether the formula got installed."""

    @staticmethod
    def _runner(install_rc: int, listed: str, before: str | int = ""):
        """`listed` is what `brew list --versions` says after the install,
        `before` what it says before: a version string, "" for absent, or an
        exit code other than 0 and 1 for "brew could not be asked"."""
        calls: list[tuple[list[str], dict]] = []
        state = {"installed": False}

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[:2] == ["brew", "install"]:
                state["installed"] = True
                return _mock_run(returncode=install_rc)
            if cmd[:3] == ["brew", "list", "--versions"]:
                answer = listed if state["installed"] else before
                if isinstance(answer, int):
                    return _mock_run(returncode=answer)
                return _mock_run(stdout=answer, returncode=0 if answer else 1)
            raise AssertionError(f"unexpected command {cmd}")

        return run, calls

    def test_install_has_no_timeout(self, tmp_path):
        """Measured: a 22-minute libimobiledevice build was killed at five."""
        run, calls = self._runner(install_rc=0, listed="")
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
        ):
            assert _brew_install("libimobiledevice") is True
        install = [kw for cmd, kw in calls if cmd[:2] == ["brew", "install"]]
        assert install and "timeout" not in install[0]

    def test_nonzero_exit_but_installed_is_success(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        run, _ = self._runner(install_rc=1, listed="libimobiledevice 1.4.0_3")
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
        ):
            assert _brew_install("libimobiledevice") is True
            assert "libimobiledevice" in _read_manifest()["brew"]

    def test_a_formula_already_present_is_not_recorded_as_setups(self, tmp_path):
        """`quern uninstall` removes what the manifest names, so a formula the
        user had before must never be written there (CodeRabbit on #758)."""
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        for install_rc in (0, 1):   # an upgrade that succeeded, and one that failed
            run, _ = self._runner(install_rc=install_rc, listed="python@3.13 3.13.9",
                                  before="python@3.13 3.13.1")
            with (
                patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
                patch("server.lifecycle.setup.subprocess.run", side_effect=run),
            ):
                assert _brew_install("python@3.13") is True
                assert "python@3.13" not in _read_manifest().get("brew", []), install_rc

    def test_unknown_presence_before_is_not_ownership(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        run, _ = self._runner(install_rc=0, listed="node 22.19.0", before=2)
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
        ):
            assert _brew_install("node") is True
            assert "node" not in _read_manifest().get("brew", [])

    def test_nonzero_exit_and_not_installed_is_failure(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        run, _ = self._runner(install_rc=1, listed="")
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
        ):
            assert _brew_install("node") is False
            assert "node" not in _read_manifest().get("brew", [])

    def test_brew_that_cannot_be_executed_is_a_failure_not_a_crash(self, tmp_path):
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup.subprocess.run",
                  side_effect=PermissionError("brew lost its exec bit")),
        ):
            assert _brew_install("node") is False

    def test_intel_notice_is_printed_once(self, tmp_path, capsys, monkeypatch):
        run, _ = self._runner(install_rc=0, listed="")
        monkeypatch.setattr("server.lifecycle.setup._source_build_notice_shown", False)
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
            patch("server.lifecycle.setup._is_apple_silicon", return_value=False),
        ):
            _brew_install("libplist")
            _brew_install("node")
        assert capsys.readouterr().out.count("many build from source") == 1

    def test_no_notice_on_apple_silicon(self, tmp_path, capsys, monkeypatch):
        run, _ = self._runner(install_rc=0, listed="")
        monkeypatch.setattr("server.lifecycle.setup._source_build_notice_shown", False)
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", tmp_path / "m.json"),
            patch("server.lifecycle.setup.subprocess.run", side_effect=run),
            patch("server.lifecycle.setup._is_apple_silicon", return_value=True),
        ):
            _brew_install("node")
        assert "from source" not in capsys.readouterr().out


# ── Prompt TTY fallback ───────────────────────────────────────────────


class TestPromptYn:
    def test_no_terminal_declines_and_says_so(self, capsys):
        """`quern update` runs setup, and the menu bar's "Restart to Update"
        runs `quern update` — so setup runs with no controlling terminal, where
        /dev/tty cannot be opened. It used to decline every question silently."""
        from server.lifecycle.setup import _UNASKED, _prompt_yn

        _UNASKED.clear()
        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", side_effect=OSError("no tty")),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install the thing?", default=True) is False

        out = capsys.readouterr().out
        assert "Install the thing?" in out, "the question must be shown, not swallowed"
        assert "no terminal" in out
        assert _UNASKED == ["Install the thing?"], "it must be recallable at the end"

    def test_the_menu_bar_is_told_where_it_can_answer(self, capsys, monkeypatch):
        """The path the menu bar can actually reach today: `quern update` calls
        run_setup, whose prompts are then declined. "No terminal attached" is
        the diagnosis; where to go is the useful part."""
        from server.lifecycle.invocation import INVOKED_BY, MENUBAR
        from server.lifecycle.setup import _UNASKED, run_setup

        monkeypatch.setenv(INVOKED_BY, MENUBAR)
        monkeypatch.setattr("server.lifecycle.setup._can_prompt", lambda: False)
        monkeypatch.setattr("server.lifecycle.setup.check_homebrew", lambda: CheckResult(
            name="Homebrew", status=CheckStatus.MISSING, message="not found"))

        _UNASKED.clear()
        run_setup()

        out = capsys.readouterr().out
        assert "open a terminal" in out.lower(), (
            "a caller that identified itself as the menu bar should be told "
            "where it can answer, not only that it cannot here"
        )

    def test_a_declined_default_is_not_taken_as_a_yes(self, capsys):
        """Several of these install things. Answering the default would have
        setup say yes on the user's behalf, which is worse than doing less."""
        from server.lifecycle.setup import _UNASKED, _prompt_yn

        _UNASKED.clear()
        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", side_effect=OSError("no tty")),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install it?", default=True) is False

class TestAssumeYes:
    """`-y`, the way `apt-get -y` means it: answer with the default rather
    than decline. It exists because an unattended install declined the venv
    and stopped with a tree it could not run."""

    @pytest.fixture(autouse=True)
    def _restore(self):
        import server.lifecycle.setup as setup_mod
        before = setup_mod._ASSUME_YES
        yield
        setup_mod._ASSUME_YES = before

    def test_it_takes_the_default_without_a_terminal(self, capsys, monkeypatch):
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod, "_ASSUME_YES", True)
        # No terminal at all: the case -y is for.
        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", side_effect=OSError("no tty")),
        ):
            mock_stdin.isatty.return_value = False
            assert setup_mod._prompt_yn("Install it?", default=True) is True
            assert setup_mod._prompt_yn("Wipe it?", default=False) is False

        out = capsys.readouterr().out
        assert "Install it?" in out and "(-y)" in out, (
            "an answer given on the user's behalf must still be shown"
        )

    def test_it_does_not_answer_a_deliberate_prompt(self, capsys, monkeypatch):
        """Installing a MITM certificate authority outlives the session that
        wanted it, and the user has to know it happened to undo it. No flag
        answers that one -- which is also why the flag cannot simply be "yes
        to anything that does not need sudo": this needs none."""
        from server.lifecycle import setup as setup_mod

        setup_mod._UNASKED.clear()
        monkeypatch.setattr(setup_mod, "_ASSUME_YES", True)
        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", side_effect=OSError("no tty")),
        ):
            mock_stdin.isatty.return_value = False
            assert setup_mod._prompt_yn("Install the CA?", default=True,
                                        deliberate=True) is False

        assert setup_mod._UNASKED == ["Install the CA?"], (
            "it must still be reported as unasked, not silently skipped"
        )

    # Each entry is a token unique to the action a prompt leads to. The test
    # walks back from it to the `_prompt_yn(` that guards it, so it pins the
    # marking at the call site rather than trusting the flag's unit test --
    # which passes happily while a prompt goes unmarked.
    DELIBERATE_SITES = [
        # A MITM root CA, in a trust store, outliving the capture window.
        ("the capture CA", "Install mitmproxy CA cert into booted simulators?"),
        # A LaunchDaemon running as root at boot, installed with sudo. Larger
        # than the CA on CONTRIBUTING's own test, not smaller -- and `-y`
        # cannot answer the password prompt that follows, so saying yes on the
        # user's behalf buys a hang.
        ("the tunneld daemon", "from server.device.ios.tunneld import install_daemon"),
        # sudo, writing outside $HOME.
        ("a system-wide pipx install", 'pipx_bin, "install", "--global"'),
        # A user-wide macOS setting that `quern uninstall` never reverts.
        ("the crash dialog", '"DialogType", "none"'),
        # Hands off to a macOS dialog somebody has to click, and an unattended
        # run has nobody.
        ("the Xcode CLT installer", "app). Open the installer?"),
    ]

    @pytest.mark.parametrize("name, anchor", DELIBERATE_SITES)
    def test_the_privileged_prompts_are_marked_deliberate(self, name, anchor):
        import inspect

        from server.lifecycle import setup as setup_mod

        src = inspect.getsource(setup_mod)
        assert src.count(anchor) == 1, (
            f"anchor for {name} is not unique ({src.count(anchor)} matches): "
            f"{anchor!r} — an ambiguous one walks back to the wrong call, "
            "and this test then passes against an unmarked prompt"
        )
        at = src.index(anchor)
        opened = src.rfind("_prompt_yn(", 0, at + len(anchor))
        assert opened != -1, f"{name}: no _prompt_yn guarding it"
        # The whole call, by balancing parens: the marking can sit either side
        # of the anchor -- after the prompt text, or before the action it
        # guards -- and a fixed window catches one and misses the other.
        depth, end = 0, len(src)
        for i in range(opened + len("_prompt_yn"), len(src)):
            if src[i] == "(":
                depth += 1
            elif src[i] == ")":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        assert "deliberate" in src[opened:end], (
            f"{name} is answered by -y, which either installs something "
            "persistent and privileged without being asked, or waits forever "
            "on a prompt no flag can answer"
        )

    def test_run_setup_sets_and_clears_nothing_behind_it(self, monkeypatch):
        """The flag is module state, so it must be written by run_setup rather
        than left from whatever ran last."""
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod, "_ASSUME_YES", True)
        monkeypatch.setattr(setup_mod, "_can_prompt", lambda: False)
        monkeypatch.setattr(setup_mod, "check_homebrew", lambda: CheckResult(
            name="Homebrew", status=CheckStatus.MISSING, message="not found"))
        setup_mod.run_setup()
        assert setup_mod._ASSUME_YES is False, (
            "a run without -y must not inherit a previous run's yes"
        )


class TestTheFlagIsActuallyWired:
    """The mutation that disconnected `-y` entirely -- `_ASSUME_YES =
    assume_yes` becoming `= False` -- left the whole suite green, because
    every other test here patches the module variable instead of going
    through `run_setup`. A class named for a flag, passing with the flag
    unplugged, is this repo's signature defect.
    """

    def test_run_setup_carries_the_flag_to_the_prompts(self, monkeypatch, tmp_path):
        from server.lifecycle import setup as setup_mod

        _stub_the_checks_before_the_venv(monkeypatch)
        (tmp_path / "pyproject.toml").write_text("")
        monkeypatch.setattr(setup_mod, "_find_project_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(setup_mod.sys, "prefix", "/usr/local", raising=False)
        monkeypatch.setattr(setup_mod.sys, "base_prefix", "/usr/local", raising=False)

        answers = []

        def asks_then_fails(*a, **k):
            # Asked from inside the run, with no terminal anywhere: without the
            # flag this is False, with it the default.
            with (
                patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
                patch("builtins.open", side_effect=OSError("no tty")),
            ):
                mock_stdin.isatty.return_value = False
                answers.append(setup_mod._prompt_yn("Install the thing?", default=True))
                answers.append(setup_mod._prompt_yn("Wipe it?", default=False))
            return False        # stop the run here

        monkeypatch.setattr(setup_mod, "create_venv", asks_then_fails)
        setup_mod.run_setup(assume_yes=True)

        assert answers == [True, False], (
            "the flag did not reach _prompt_yn — run_setup is not wiring it"
        )

    def test_without_the_flag_the_same_prompts_decline(self, monkeypatch, tmp_path):
        """The other half: the test above passes if `_prompt_yn` simply
        returns the default always."""
        from server.lifecycle import setup as setup_mod

        _stub_the_checks_before_the_venv(monkeypatch)
        (tmp_path / "pyproject.toml").write_text("")
        monkeypatch.setattr(setup_mod, "_find_project_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(setup_mod.sys, "prefix", "/usr/local", raising=False)
        monkeypatch.setattr(setup_mod.sys, "base_prefix", "/usr/local", raising=False)

        answers = []

        def asks_then_fails(*a, **k):
            with (
                patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
                patch("builtins.open", side_effect=OSError("no tty")),
            ):
                mock_stdin.isatty.return_value = False
                answers.append(setup_mod._prompt_yn("Install the thing?", default=True))
            return False

        monkeypatch.setattr(setup_mod, "create_venv", asks_then_fails)
        setup_mod.run_setup()

        assert answers == [False], "a run without -y answered a prompt anyway"

    def test_the_flag_survives_the_venv_re_exec(self, monkeypatch, tmp_path):
        """Almost every prompt is *after* the re-exec, and a fresh install --
        the flag's whole reason for existing -- is precisely the run that has
        no venv and therefore re-execs. A child started without `-y` answered
        one prompt out of a dozen."""
        from server.lifecycle import setup as setup_mod

        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")

        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(setup_mod, "_ASSUME_YES", True)
        setup_mod._reexec_in_venv(venv)

        assert "--yes" in seen["argv"], (
            f"-y was dropped at the re-exec: {seen['argv']}"
        )

    def test_a_run_without_the_flag_does_not_pass_it_on(self, monkeypatch, tmp_path):
        from server.lifecycle import setup as setup_mod

        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")

        seen = {}
        monkeypatch.setattr(setup_mod.subprocess, "run",
                            lambda argv, **k: seen.update(argv=argv)
                            or SimpleNamespace(returncode=0))
        monkeypatch.setattr(setup_mod, "_ASSUME_YES", False)
        setup_mod._reexec_in_venv(venv)

        assert "--yes" not in seen["argv"]

    @pytest.mark.parametrize("after_update", [True, False])
    def test_finishing_an_update_survives_the_re_exec(self, monkeypatch, tmp_path, after_update):
        """The updater passes `after_update=True` as an argument, which the
        child does not get: without the variable it would be an ordinary run,
        and a Node below the floor would fail the update (#506 review)."""
        from server.lifecycle import setup as setup_mod

        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        seen = {}
        monkeypatch.setattr(setup_mod.subprocess, "run",
                            lambda argv, **k: seen.update(env=k["env"])
                            or SimpleNamespace(returncode=0))
        if after_update:
            # Unset, so only the re-exec can have put it there.
            monkeypatch.delenv(setup_mod.AFTER_UPDATE_ENV, raising=False)
        else:
            # A stale "1" from a caller must not survive into an ordinary run.
            monkeypatch.setenv(setup_mod.AFTER_UPDATE_ENV, "1")
        monkeypatch.setattr(setup_mod, "_AFTER_UPDATE", after_update)
        setup_mod._reexec_in_venv(venv)

        assert (seen["env"].get(setup_mod.AFTER_UPDATE_ENV) == "1") is after_update


class TestTheStandingCertAnswer:
    """`auto_install_cert` answers the CA question once. Setup's own prompt
    ignored it, which is the one place CONTRIBUTING says it must not be
    ignored -- so a user who had turned it on was asked anyway, and one who
    had turned it off was asked again."""

    def test_on_installs_without_asking(self):
        from server.lifecycle.setup import _cert_install_decision

        asked = []
        install, note = _cert_install_decision(True, lambda: asked.append(1) or False)
        assert install is True
        assert asked == [], "it asked a question the user had already answered"
        assert "auto_install_cert is on" in note

    def test_off_skips_without_asking(self):
        """The half that matters most: re-asking is how a considered no
        becomes a tired yes."""
        from server.lifecycle.setup import _cert_install_decision

        asked = []
        install, note = _cert_install_decision(False, lambda: asked.append(1) or True)
        assert install is False
        assert asked == [], "it re-asked a question the user had declined"
        assert "not installing" in note
        assert "set-auto-install-cert" in note, "it does not say how to change it"

    def test_unset_asks(self):
        from server.lifecycle.setup import _cert_install_decision

        assert _cert_install_decision(None, lambda: True) == (True, None)
        assert _cert_install_decision(None, lambda: False) == (False, None)

    def test_setup_never_writes_the_setting(self):
        """Saying yes once at a prompt is not choosing a standing policy."""
        import inspect

        from server.lifecycle import setup as setup_mod

        assert "set_auto_install_cert" not in inspect.getsource(setup_mod), (
            "setup writes auto_install_cert, turning one answer into a policy"
        )


class TestTheCertChoiceIsThreeWay:
    def test_unset_is_not_a_no(self, monkeypatch):
        from server import config

        monkeypatch.setattr(config, "read_user_config", lambda: {})
        assert config.auto_install_cert_choice() is None
        assert config.get_auto_install_cert() is False, (
            "the two-way reader must still fold unset into no — silence is "
            "not permission for the callers that install"
        )

    def test_a_literal_boolean_is_the_answer(self, monkeypatch):
        from server import config

        for stored in (True, False):
            monkeypatch.setattr(config, "read_user_config",
                                lambda stored=stored: {"auto_install_cert": stored})
            assert config.auto_install_cert_choice() is stored

    def test_a_typo_reads_as_never_answered(self, monkeypatch):
        """Same rule as the two-way reader: a typo means "ask me", never
        consent — and never a silent no either."""
        from server import config

        for junk in ("yes", "true", 1, None, [], {}):
            monkeypatch.setattr(config, "read_user_config",
                                lambda junk=junk: {"auto_install_cert": junk})
            assert config.auto_install_cert_choice() is None, junk


class TestPromptYnMore:
    def test_tty_stdin(self):
        """Normal TTY stdin reads via input()."""
        from server.lifecycle.setup import _prompt_yn

        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.input", return_value="y"),
        ):
            mock_stdin.isatty.return_value = True
            assert _prompt_yn("Install?") is True

    def test_piped_stdin_opens_tty(self, tmp_path):
        """When stdin is a pipe, _prompt_yn opens /dev/tty."""
        from io import StringIO

        from server.lifecycle.setup import _prompt_yn

        mock_tty = StringIO("y\n")
        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", return_value=mock_tty),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install?") is True

    def test_piped_stdin_default_on_empty_yes(self, tmp_path):
        """Empty answer uses the default=True."""
        from io import StringIO

        from server.lifecycle.setup import _prompt_yn

        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", return_value=StringIO("\n")),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install?", default=True) is True

    def test_piped_stdin_default_on_empty_no(self, tmp_path):
        """Empty answer uses the default=False."""
        from io import StringIO

        from server.lifecycle.setup import _prompt_yn

        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", return_value=StringIO("\n")),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install?", default=False) is False

    def test_piped_stdin_no_tty_returns_false(self):
        """If /dev/tty can't be opened, returns False."""
        from server.lifecycle.setup import _prompt_yn

        with (
            patch("server.lifecycle.setup.sys.stdin") as mock_stdin,
            patch("builtins.open", side_effect=OSError("no tty")),
        ):
            mock_stdin.isatty.return_value = False
            assert _prompt_yn("Install?") is False


# ── Uninstall ──────────────────────────────────────────────────────────


class TestRunUninstall:
    @pytest.fixture(autouse=True)
    def _wrapper_in_a_sandbox(self, tmp_path, monkeypatch):
        """Redirect the wrapper `run_uninstall` removes.

        It was not redirected, so these three tests deleted the developer's own
        `~/.local/bin/quern` on every run -- and on a machine where that is the
        only way `quern` resolves, that is the CLI gone until setup is re-run.
        Patching the module constant rather than `Path.home` keeps the redirect
        in one place and next to the other sandboxing these tests already do.
        """
        wrapper = tmp_path / "sandbox-bin" / "quern"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("#!/bin/sh\n")
        monkeypatch.setattr("server.lifecycle.setup.WRAPPER_PATH", wrapper)
        # Uninstall rewrites other tools' config under the home directory:
        # MCP registrations, and Claude Code's settings since #409.
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return wrapper

    def test_abort_on_decline(self, tmp_path):
        """Declining the confirmation aborts cleanly."""
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup._prompt_yn", return_value=False),
            patch("server.lifecycle.setup._find_project_root", return_value=tmp_path),
        ):
            assert run_uninstall() == 0

    def test_removes_tracked_brew_packages(self, tmp_path):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"
        manifest_path.parent.mkdir(parents=True)
        import json

        manifest_path.write_text(
            json.dumps(
                {
                    "brew": ["libimobiledevice", "idb-companion"],
                    "pip": [],
                    "pipx": [],
                }
            )
        )

        uninstalled = []

        prompt_calls = [0]

        def mock_prompt(q, default=True):
            prompt_calls[0] += 1
            if prompt_calls[0] == 1:
                return True  # main confirmation
            return False  # decline tunneld

        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup._prompt_yn", side_effect=mock_prompt),
            patch("server.lifecycle.setup._find_project_root", return_value=tmp_path),
            patch("server.lifecycle.setup._which", return_value="/opt/homebrew/bin/brew"),
            patch(
                "server.lifecycle.setup._brew_uninstall",
                side_effect=lambda f: (uninstalled.append(f), True)[-1],
            ),
            patch("server.lifecycle.state.read_state", return_value=None),
            patch("server.lifecycle.setup._remove_mcp_registrations", return_value=0),
        ):
            result = run_uninstall()
            assert result == 0
            assert "libimobiledevice" in uninstalled
            assert "idb-companion" in uninstalled

    def test_skips_brew_when_nothing_tracked(self, tmp_path, capsys):
        manifest_path = tmp_path / ".quern" / "installed-by-setup.json"

        prompt_calls = [0]

        def mock_prompt(q, default=True):
            prompt_calls[0] += 1
            if prompt_calls[0] == 1:
                return True
            return False

        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST", manifest_path),
            patch("server.lifecycle.setup._prompt_yn", side_effect=mock_prompt),
            patch("server.lifecycle.setup._find_project_root", return_value=tmp_path),
            patch("server.lifecycle.setup._which", return_value=None),
            patch("server.lifecycle.state.read_state", return_value=None),
            patch("server.lifecycle.setup._remove_mcp_registrations", return_value=0),
        ):
            run_uninstall()
            output = capsys.readouterr().out
            assert "none were installed by setup" in output


class TestUninstallExitStatus:
    """`quern uninstall` said "completed with N warning(s)" and exited 0, so a
    script running it could not tell a partial uninstall from a clean one."""

    @pytest.fixture(autouse=True)
    def sandbox(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr("server.lifecycle.setup.WRAPPER_PATH", tmp_path / "bin" / "quern")
        manifest = tmp_path / ".quern" / "installed-by-setup.json"
        manifest.parent.mkdir()
        manifest.write_text('{"brew": ["libimobiledevice"], "pipx": []}')
        monkeypatch.setattr("server.lifecycle.setup.INSTALL_MANIFEST", manifest)

    def uninstall(self, brew_ok=True, answers=(True, False), project_root=None):
        with (
            patch("server.lifecycle.setup._prompt_yn", side_effect=list(answers)),
            patch("server.lifecycle.setup._find_project_root", return_value=project_root),
            patch("server.lifecycle.setup._which", return_value="/opt/homebrew/bin/brew"),
            patch("server.lifecycle.setup._brew_uninstall", return_value=brew_ok),
            patch("server.lifecycle.state.read_state", return_value=None),
        ):
            return run_uninstall()

    def test_a_clean_uninstall_exits_0(self, capsys):
        assert self.uninstall() == 0
        assert "Uninstall complete." in capsys.readouterr().out

    def test_an_uninstall_with_warnings_exits_1(self, capsys):
        assert self.uninstall(brew_ok=False) == 1
        assert "completed with 1 warning(s)" in capsys.readouterr().out

    # Three failures it used to pass over without a word, so even an exit
    # status would have said "clean".

    def test_an_mcp_config_it_cannot_read_is_a_warning(self, tmp_path, capsys):
        cursor = tmp_path / "home" / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        cursor.write_text('{"mcpServers": {"quern-debug": {')  # cut short
        assert self.uninstall() == 1
        out = capsys.readouterr().out
        assert f"could not check cursor ({cursor}) for quern" in out

    def test_an_mcp_config_that_is_not_an_object_is_a_warning_not_a_crash(
        self, tmp_path, capsys,
    ):
        (tmp_path / "home" / ".claude.json").write_text("[]")
        assert self.uninstall() == 1
        assert "could not check claude-code" in capsys.readouterr().out

    def test_an_mcp_config_that_is_not_utf8_is_a_warning_not_a_crash(
        self, tmp_path, capsys,
    ):
        cursor = tmp_path / "home" / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        cursor.write_bytes(b'{"mcpServers": {"\xff": {}}}')
        assert self.uninstall() == 1
        assert f"could not check cursor ({cursor}) for quern" in capsys.readouterr().out

    def test_a_codex_config_that_is_not_utf8_is_a_warning_not_a_crash(
        self, tmp_path, capsys,
    ):
        codex = tmp_path / "home" / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_bytes(b"[mcp_servers.quern]\ncommand = \"\xff\"\n")
        assert self.uninstall() == 1
        assert f"could not check codex ({codex}) for quern" in capsys.readouterr().out

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")
    def test_an_mcp_config_in_an_unsearchable_directory_is_a_warning(
        self, tmp_path, capsys,
    ):
        cursor_dir = tmp_path / "home" / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "mcp.json").write_text('{"mcpServers": {"quern-debug": {}}}')
        cursor_dir.chmod(0)
        try:
            assert self.uninstall() == 1
        finally:
            cursor_dir.chmod(0o755)
        assert "could not check cursor" in capsys.readouterr().out

    def test_a_tunneld_daemon_it_failed_to_remove_is_a_warning(self, tmp_path, capsys):
        plist = tmp_path / "tunneld.plist"
        plist.write_text("")
        with (
            patch("server.device.ios.tunneld.PLIST_PATH", plist),
            patch("server.device.ios.tunneld.uninstall_daemon", return_value=1),
        ):
            assert self.uninstall(answers=(True, True)) == 1
        assert "the tunneld LaunchDaemon was not fully removed" in capsys.readouterr().out

    def test_a_tunneld_daemon_the_user_keeps_is_not_a_warning(self, tmp_path):
        plist = tmp_path / "tunneld.plist"
        plist.write_text("")
        with (
            patch("server.device.ios.tunneld.PLIST_PATH", plist),
            patch("server.device.ios.tunneld.uninstall_daemon") as remove,
        ):
            assert self.uninstall(answers=(True, False)) == 0
        remove.assert_not_called()

    def test_a_venv_it_could_not_remove_is_a_warning_not_removed(self, tmp_path, capsys):
        project = tmp_path / "project"
        (project / ".venv").mkdir(parents=True)
        with patch("server.lifecycle.setup.shutil.rmtree"):
            assert self.uninstall(project_root=project) == 1
        out = capsys.readouterr().out
        assert "could not remove all of" in out
        assert "    Removed.\n" not in out

    def test_a_venv_it_removed_says_so(self, tmp_path, capsys):
        project = tmp_path / "project"
        (project / ".venv" / "bin").mkdir(parents=True)
        assert self.uninstall(project_root=project) == 0
        assert not (project / ".venv").exists()


class TestUninstallTakesQuernOutOfClaudeSettings:
    """#409: uninstall left the pre-commit checklist hook running in Claude
    Code after quern was gone, and the grant-full-perms rule with it."""

    HOOK = "/Users/x/.quern/bin/agent-precommit-checklist.sh"

    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr("server.lifecycle.setup.WRAPPER_PATH", tmp_path / "bin" / "quern")
        return home

    @pytest.fixture
    def settings(self, home):
        return home / ".claude" / "settings.json"

    def write(self, settings, data):
        import json
        settings.write_text(json.dumps(data, indent=2) + "\n")

    def read(self, settings):
        import json
        return json.loads(settings.read_text())

    def uninstall(self, tmp_path, capsys, exit_status=0):
        """Run it and return its output. A settings file it could not clean
        is a warning, so `exit_status=1` for the tests that make one."""
        with (
            patch("server.lifecycle.setup.INSTALL_MANIFEST",
                  tmp_path / ".quern" / "installed-by-setup.json"),
            patch("server.lifecycle.setup._prompt_yn", side_effect=[True, False, False]),
            patch("server.lifecycle.setup._find_project_root", return_value=None),
            patch("server.lifecycle.setup._which", return_value=None),
            patch("server.lifecycle.state.read_state", return_value=None),
        ):
            assert run_uninstall() == exit_status
        return capsys.readouterr().out

    def test_querns_hook_and_rule_go_and_everything_else_stays(self, settings, tmp_path, capsys):
        mine = {"type": "command", "command": "/usr/local/bin/my-own-check"}
        self.write(settings, {
            "model": "opus",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit", "hooks": [mine]},
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": self.HOOK}]},
                    {"matcher": "Bash", "hooks": [
                        {"type": "command", "command": self.HOOK}, mine]},
                ],
                "Stop": [{"hooks": [mine]}],
            },
            "permissions": {
                "allow": ["Bash(ls:*)", "mcp__quern-debug", "mcp__quern-debug__tap"],
                "deny": ["mcp__quern-debug"],
            },
        })
        out = self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {
            "model": "opus",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit", "hooks": [mine]},
                    {"matcher": "Bash", "hooks": [mine]},
                ],
                "Stop": [{"hooks": [mine]}],
            },
            # Only the rule grant-full-perms wrote: a per-tool rule is the
            # user's own answer to a prompt, and a deny is not quern's to lift.
            "permissions": {
                "allow": ["Bash(ls:*)", "mcp__quern-debug__tap"],
                "deny": ["mcp__quern-debug"],
            },
        }
        assert "Removed the pre-commit checklist hook" in out
        assert "Removed the 'mcp__quern-debug' allow rule" in out
        assert "Uninstall complete." in out

    def test_a_single_entry_shared_with_another_hook_keeps_that_hook(
        self, settings, tmp_path, capsys,
    ):
        # Nothing else in PreToolUse changes length: the filtered entry was
        # computed and then thrown away, and the hook reported removed (review).
        mine = {"type": "command", "command": "/usr/local/bin/my-own-check"}
        self.write(settings, {"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": self.HOOK}, mine]}]}})
        out = self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine]}]}}
        assert "Removed the pre-commit checklist hook" in out

    def test_the_rest_of_the_file_is_left_byte_for_byte(self, settings, tmp_path, capsys):
        # Claude Code's own file mixes escaped and literal non-ASCII; writing
        # it back through json.dumps would change both, and the spacing.
        before = (
            '{\n'
            '    "model":"opus" ,\n'
            '    "hooks": {\n'
            '        "PreToolUse": [\n'
            '            {"matcher": "Edit", "hooks": [{"command": "a \\u2014 b"}]},\n'
            '            {"matcher": "Bash", "hooks": [{"command": "' + self.HOOK + '"}]},\n'
            '            {"matcher": "Bash", "hooks": [\n'
            '                {"command": "' + self.HOOK + '"},\n'
            '                {"command": "mine \u2014 too"}\n'
            '            ]}\n'
            '        ]\n'
            '    },\n'
            '    "permissions": {"allow": ["Bash(ls:*)" , "mcp__quern-debug"],\n'
            '                    "deny": []},\n'
            '    "note": 1.0\n'
            '}'
        )
        settings.write_text(before)
        self.uninstall(tmp_path, capsys)
        assert settings.read_text() == (
            '{\n'
            '    "model":"opus" ,\n'
            '    "hooks": {\n'
            '        "PreToolUse": [\n'
            '            {"matcher": "Edit", "hooks": [{"command": "a \\u2014 b"}]},\n'
            '            {"matcher": "Bash", "hooks": [\n'
            '                {"command": "mine \u2014 too"}\n'
            '            ]}\n'
            '        ]\n'
            '    },\n'
            '    "permissions": {"allow": ["Bash(ls:*)"],\n'
            '                    "deny": []},\n'
            '    "note": 1.0\n'
            '}'
        )

    def test_a_list_it_empties_is_written_empty_and_the_rest_kept(
        self, settings, tmp_path, capsys,
    ):
        settings.write_text(
            '{ "permissions": {\n  "allow": [\n    "mcp__quern-debug"\n  ],\n  "deny": [ ]\n} }\n')
        self.uninstall(tmp_path, capsys)
        assert settings.read_text() == (
            '{ "permissions": {\n  "allow": [],\n  "deny": [ ]\n} }\n')

    def test_a_cut_that_would_change_the_rest_is_refused_not_rewritten(
        self, settings, tmp_path, capsys,
    ):
        # Duplicate keys: cutting the last "hooks" uncovers the first, so the
        # cut text does not read back as intended. Re-serialising would fix
        # the data and rewrite every other byte (review).
        text = ('{"hooks": {"Stop": []},  "hooks": {"PreToolUse": '
                '[{"hooks": [{"command": "' + self.HOOK + '"}]}]}}\n')
        settings.write_text(text)
        out = self.uninstall(tmp_path, capsys, exit_status=1)
        assert settings.read_text() == text
        assert "could not edit" in out and "by hand" in out
        assert "completed with 1 warning(s)" in out

    def test_nesting_too_deep_to_walk_is_refused_not_a_crash(
        self, settings, tmp_path, capsys,
    ):
        text = ('{"d": ' + "[" * 2000 + "]" * 2000
                + ', "permissions": {"allow": ["mcp__quern-debug"]}}')
        settings.write_text(text)
        out = self.uninstall(tmp_path, capsys, exit_status=1)
        assert settings.read_text() == text
        assert "could not edit" in out and "completed with 1 warning(s)" in out

    def test_the_files_mode_is_kept(self, settings, tmp_path, capsys):
        self.write(settings, {"permissions": {"allow": ["mcp__quern-debug"]}})
        settings.chmod(0o644)
        self.uninstall(tmp_path, capsys)
        assert settings.stat().st_mode & 0o7777 == 0o644
        assert self.read(settings) == {"permissions": {"allow": []}}

    def test_a_failed_rename_leaves_no_temp_file(
        self, settings, tmp_path, capsys, monkeypatch,
    ):
        self.write(settings, {"permissions": {"allow": ["mcp__quern-debug"]}})
        before = settings.read_text()

        def fail(*a, **kw):
            raise OSError("disk full")

        monkeypatch.setattr("server.lifecycle.setup.os.replace", fail)
        out = self.uninstall(tmp_path, capsys, exit_status=1)
        assert settings.read_text() == before
        assert "could not write" in out and "disk full" in out
        assert [p.name for p in settings.parent.iterdir()] == ["settings.json"]

    def test_crlf_line_endings_are_kept(self, settings, tmp_path, capsys):
        settings.write_bytes(
            b'{\r\n  "model": "opus",\r\n  "permissions": {\r\n    "allow": [\r\n'
            b'      "Bash(ls:*)",\r\n      "mcp__quern-debug"\r\n    ]\r\n  }\r\n}\r\n')
        self.uninstall(tmp_path, capsys)
        assert settings.read_bytes() == (
            b'{\r\n  "model": "opus",\r\n  "permissions": {\r\n    "allow": [\r\n'
            b'      "Bash(ls:*)"\r\n    ]\r\n  }\r\n}\r\n')

    def test_a_linked_settings_file_is_edited_where_it_lives(
        self, settings, tmp_path, capsys,
    ):
        dotfiles = tmp_path / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "claude-settings.json"
        self.write(target, {"model": "opus", "permissions": {"allow": ["mcp__quern-debug"]}})
        settings.symlink_to(target)
        self.uninstall(tmp_path, capsys)
        assert settings.is_symlink() and settings.resolve() == target.resolve()
        assert self.read(target) == {"model": "opus", "permissions": {"allow": []}}
        assert [p.name for p in dotfiles.iterdir()] == ["claude-settings.json"]

    def test_a_change_saved_while_it_works_is_not_overwritten(
        self, settings, tmp_path, capsys, monkeypatch,
    ):
        import tempfile
        self.write(settings, {"model": "opus", "permissions": {"allow": ["mcp__quern-debug"]}})
        real_mkstemp = tempfile.mkstemp
        saved = []

        def claude_code_saves_first(*a, **kw):
            if not saved:
                saved.append(1)
                self.write(settings, {"model": "sonnet",
                                      "permissions": {"allow": ["mcp__quern-debug"]}})
            return real_mkstemp(*a, **kw)

        monkeypatch.setattr(tempfile, "mkstemp", claude_code_saves_first)
        self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {"model": "sonnet", "permissions": {"allow": []}}
        assert [p.name for p in settings.parent.iterdir()] == ["settings.json"]

    def test_a_hook_that_only_names_the_script_is_not_querns(
        self, settings, tmp_path, capsys,
    ):
        audit = {"type": "command", "command": "echo agent-precommit-checklist.sh >> /tmp/audit"}
        self.write(settings, {"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [audit, {"type": "command", "command": self.HOOK}]}]}})
        self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [audit]}]}}

    def test_querns_hook_under_a_home_with_a_space_is_still_found(
        self, settings, tmp_path, capsys,
    ):
        spaced = "/Users/Jo Smith/.quern/bin/agent-precommit-checklist.sh"
        self.write(settings, {"hooks": {"Stop": [], "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": spaced}]},
            {"matcher": "Bash", "hooks": [{"type": "command", "command": f"'{spaced}' --x"}]}]}})
        self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {"hooks": {"Stop": []}}

    def test_a_hooks_section_that_was_only_querns_goes_with_it(self, settings, tmp_path, capsys):
        self.write(settings, {
            "hooks": {"PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": self.HOOK}]}]},
            "permissions": {"allow": ["mcp__quern-debug"]},
        })
        self.uninstall(tmp_path, capsys)
        assert self.read(settings) == {"permissions": {"allow": []}}

    def test_a_file_with_nothing_of_querns_is_not_rewritten(self, settings, tmp_path, capsys):
        text = '{"model":"opus",  "hooks": {"Stop": []}}\n'
        settings.write_text(text)
        out = self.uninstall(tmp_path, capsys)
        assert settings.read_text() == text
        assert "Nothing of quern's in" in out

    def test_no_settings_file_is_fine(self, settings, tmp_path, capsys):
        out = self.uninstall(tmp_path, capsys)
        assert not settings.exists()
        assert "Uninstall complete." in out

    def test_an_unreadable_file_is_left_alone_and_said(self, settings, tmp_path, capsys):
        text = '{"hooks": {"PreToolUse": [ "' + self.HOOK + '"\n'
        settings.write_text(text)
        out = self.uninstall(tmp_path, capsys, exit_status=1)
        assert settings.read_text() == text
        assert "could not edit" in out and "by hand" in out
        assert "completed with 1 warning(s)" in out

    def test_after_a_failed_cleanup_the_summary_does_not_say_nothing_runs_it(
        self, settings, tmp_path, capsys, monkeypatch,
    ):
        state = tmp_path / "state"
        state.mkdir()
        monkeypatch.setattr("server.lifecycle.setup.CONFIG_DIR", state)
        settings.write_text("{not json")
        out = self.uninstall(tmp_path, capsys, exit_status=1)
        assert "Nothing runs it now" not in out
        assert "Claude Code may still run" in out
        settings.write_text("{}")
        assert "Nothing runs it now" in self.uninstall(tmp_path, capsys)

    def test_a_failed_write_is_a_warning_and_leaves_the_file_whole(
        self, settings, tmp_path, capsys,
    ):
        self.write(settings, {"permissions": {"allow": ["mcp__quern-debug", "Bash(ls:*)"]}})
        before = settings.read_text()
        settings.parent.chmod(0o500)
        try:
            out = self.uninstall(tmp_path, capsys, exit_status=1)
        finally:
            settings.parent.chmod(0o700)
        assert settings.read_text() == before
        assert "could not write" in out and "by hand" in out
        assert "completed with 1 warning(s)" in out
        assert [p.name for p in settings.parent.iterdir()] == ["settings.json"]

    def test_an_unsearchable_claude_directory_is_a_warning_not_a_crash(
        self, settings, tmp_path, capsys,
    ):
        self.write(settings, {"permissions": {"allow": ["mcp__quern-debug"]}})
        settings.parent.chmod(0o000)
        try:
            out = self.uninstall(tmp_path, capsys, exit_status=1)
        finally:
            settings.parent.chmod(0o700)
        assert "could not read" in out and "by hand" in out
        assert "completed with 1 warning(s)" in out
        assert self.read(settings) == {"permissions": {"allow": ["mcp__quern-debug"]}}

    def test_the_state_directory_in_the_removal_command_is_quoted(
        self, settings, tmp_path, capsys, monkeypatch,
    ):
        state = tmp_path / "Quern State"
        state.mkdir()
        monkeypatch.setattr("server.lifecycle.setup.CONFIG_DIR", state)
        out = self.uninstall(tmp_path, capsys)
        import shlex
        assert f"rm -rf {shlex.quote(str(state))}" in out
        assert f"rm -rf {state}\n" not in out

    def test_the_summary_says_where_querns_state_was_kept(
        self, settings, tmp_path, capsys, monkeypatch,
    ):
        state = tmp_path / "state"
        state.mkdir()
        monkeypatch.setattr("server.lifecycle.setup.CONFIG_DIR", state)
        out = self.uninstall(tmp_path, capsys)
        import shlex
        assert f"It keeps quern's state directory ({state})" in out
        assert f"rm -rf {shlex.quote(str(state))}" in out


# ---------------------------------------------------------------------------
# Xcode-availability gate
# ---------------------------------------------------------------------------


class TestXcodeGate:
    """On a no-Xcode Mac, the setup checks short-circuit without invoking
    xcrun — otherwise the macOS install dialog fires during ./quern setup."""

    def test_check_xcode_cli_tools_reports_missing_without_invoking_xcrun(
        self, monkeypatch,
    ):
        import server.lifecycle.setup as setup_mod
        monkeypatch.setattr("server.lifecycle.setup.xcode_available", lambda: False)
        # /usr/bin/xcrun ships on every modern macOS as an install-prompt
        # stub, so `which xcrun` returns a path even on no-CLT machines —
        # let the test see that path, then verify we don't actually run it.
        monkeypatch.setattr(
            "server.lifecycle.setup._which",
            lambda name: "/usr/bin/xcrun" if name == "xcrun" else None,
        )
        monkeypatch.setattr(setup_mod, "_is_apple_silicon", lambda: True)
        with patch.object(setup_mod, "_run") as run_mock:
            result = setup_mod.check_xcode_cli_tools()
        # Skipped, not failed, since #664 phase 5 -- but never run either way.
        assert result.status.name == "SKIPPED"
        assert run_mock.call_count == 0

    def test_check_booted_simulators_returns_empty_without_invoking_xcrun(
        self, monkeypatch,
    ):
        import server.lifecycle.setup as setup_mod
        monkeypatch.setattr("server.lifecycle.setup.xcode_available", lambda: False)
        with patch.object(setup_mod, "_run") as run_mock:
            assert setup_mod.check_booted_simulators() == []
        assert run_mock.call_count == 0

    def test_fix_developer_dir_skips_simctl_probe_when_no_xcode(
        self, monkeypatch,
    ):
        """Without a developer dir, the initial `xcrun simctl help` probe
        would trigger the install dialog. We should jump straight to
        scanning /Applications instead."""
        import server.lifecycle.setup as setup_mod
        monkeypatch.delenv("DEVELOPER_DIR", raising=False)
        monkeypatch.setattr("server.lifecycle.setup.xcode_available", lambda: False)

        # /Applications has no Xcode → function returns None without ever
        # running xcrun.
        monkeypatch.setattr("pathlib.Path.glob", lambda self, pattern: [])

        # _run returns (rc, stdout, stderr); xcode-select -p is called
        # for the diagnostic message — stub it with a non-xcrun result.
        with patch.object(setup_mod, "_run", return_value=(1, "", "")) as run_mock:
            result = setup_mod._fix_developer_dir_for_setup()
        assert result is None
        # No xcrun invocation — the initial probe was gated.
        for call in run_mock.call_args_list:
            args = call.args[0]
            assert args[0] != "xcrun", f"unexpected xcrun call: {args}"


class TestBuildPreviewApp:
    """The screen-mirror app is built during setup, not on first use.

    Lazy building left the menu-bar app's "Screen Mirror…" item hidden on a
    fresh install: the item only appears when the bundle exists, and nothing
    created it until someone had already driven a preview from the API or an
    MCP tool. That is the opposite of who the menu bar is for.
    """

    def test_builds_when_swiftc_is_available(self):
        from server.device.media.preview import PreviewRefresh
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   return_value=PreviewRefresh(rebuilt=True)) as build:
            result = build_preview_app()

        build.assert_called_once()
        assert result.status == CheckStatus.OK
        assert result.message.startswith("Rebuilt")

    def test_a_window_it_reopened_is_said(self):
        from server.device.media.preview import PreviewRefresh
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   return_value=PreviewRefresh(rebuilt=True, relaunched=[42], reopened=True)):
            result = build_preview_app()

        assert result.status == CheckStatus.OK
        assert "reopened" in result.message

    def test_a_window_it_quit_and_could_not_reopen_is_a_warning(self):
        """From ssh there is no window server: the person's window is gone."""
        from server.device.media.preview import PreviewRefresh
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   return_value=PreviewRefresh(rebuilt=True, relaunched=[42], reopened=False)):
            result = build_preview_app()

        assert result.status == CheckStatus.WARNING
        assert "could not reopen" in result.message

    def test_an_old_window_that_would_not_quit_is_a_warning(self):
        """Built, but the window the person is looking at is still the old
        one: saying OK would be the false all-clear."""
        from server.device.media.preview import PreviewRefresh
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   return_value=PreviewRefresh(rebuilt=True, left_running=[42])):
            result = build_preview_app()

        assert result.status == CheckStatus.WARNING
        assert "still running" in result.message

    def test_the_swiftc_stub_alone_does_not_count_as_a_toolchain(self):
        """`which` finds /usr/bin/swiftc on every Mac; building then ran the
        stub, and macOS showed its install dialog unasked (#659)."""
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.lifecycle.setup.xcode_available", return_value=False), \
             patch("server.lifecycle.setup._prompt_yn", return_value=False), \
             patch("server.device.media.preview.refresh_preview_app") as build:
            result = build_preview_app()

        build.assert_not_called()
        assert result.status == CheckStatus.SKIPPED

    def test_the_swift_stub_alone_does_not_build_the_preview_engine(self):
        from server.lifecycle.setup import build_simulator_preview_engine

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swift"), \
             patch("server.lifecycle.setup.xcode_available", return_value=False), \
             patch("server.device.media.media_engine.build_media_engine_sync") as build:
            result = build_simulator_preview_engine()

        build.assert_not_called()
        assert result.status == CheckStatus.SKIPPED

    def test_missing_command_line_tools_is_skipped_not_failed(self):
        """A machine without swiftc has a missing convenience, not a broken
        install -- the same call scrcpy gets for Android preview."""
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value=None), \
             patch("server.lifecycle.setup._prompt_yn", return_value=False):
            result = build_preview_app()

        assert result.status == CheckStatus.SKIPPED
        assert result.fixable is True
        assert "xcode-select --install" in (result.detail or "")

    def test_accepting_the_prompt_opens_the_installer(self):
        """`xcode-select --install` hands off to a macOS dialog rather than
        installing inline, so setup can only open it and say what comes next."""
        from server.lifecycle.setup import build_preview_app

        ran: list[list[str]] = []
        with patch("server.lifecycle.setup._which", return_value=None), \
             patch("server.lifecycle.setup._prompt_yn", return_value=True), \
             patch("server.lifecycle.setup._run",
                   side_effect=lambda cmd, **kw: (ran.append(cmd), (0, "", ""))[1]):
            result = build_preview_app()

        assert ran == [["xcode-select", "--install"]]
        # Still skipped: the dialog is asynchronous, so nothing was built.
        assert result.status == CheckStatus.SKIPPED

    def test_declining_the_prompt_runs_nothing(self):
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value=None), \
             patch("server.lifecycle.setup._prompt_yn", return_value=False), \
             patch("server.lifecycle.setup._run") as run:
            build_preview_app()

        run.assert_not_called()

    def test_a_filesystem_failure_warns_rather_than_stopping_setup(self):
        """The build stats files, makes directories, writes a plist, copies an
        icon and launches a process. An unwritable ~/.quern raises OSError, and
        catching only RuntimeError would end setup over an optional extra."""
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   side_effect=PermissionError("~/.quern is not writable")):
            result = build_preview_app()

        assert result.status == CheckStatus.WARNING
        assert "not writable" in (result.detail or "")

    def test_a_failed_build_warns_rather_than_stopping_setup(self):
        """Setup continues: everything else about the install is still fine."""
        from server.lifecycle.setup import build_preview_app

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swiftc"), \
             patch("server.device.media.preview.refresh_preview_app",
                   side_effect=RuntimeError("swiftc exploded")):
            result = build_preview_app()

        assert result.status == CheckStatus.WARNING
        assert "swiftc exploded" in (result.detail or "")


class TestBuildSimulatorPreviewEngine:
    """quern-media is built during setup too, beside the screen-mirror app (#285).

    Built lazily, the first simulator preview paid a cold SwiftPM build inside
    the request, a broken toolchain surfaced there rather than in setup, and
    the preview app's Devices menu could not preview a simulator on a fresh
    install: without a server it starts the quern-media installed beside it.
    """

    def test_builds_when_swift_is_available(self):
        from server.lifecycle.setup import build_simulator_preview_engine

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swift"), \
             patch("server.device.media.media_engine.build_media_engine_sync") as build:
            result = build_simulator_preview_engine()

        build.assert_called_once_with()
        assert result.status == CheckStatus.OK

    def test_it_says_whether_it_built_or_found_it_current(self, tmp_path):
        """"Built" on every run said nothing; and a binary deleted under its
        stamp rebuilds to the same digest, so it is the file that is compared."""
        from server.device.media import media_engine
        from server.lifecycle.setup import build_simulator_preview_engine

        binary = tmp_path / "quern-media"

        def rebuild():
            binary.unlink(missing_ok=True)
            binary.write_text("new")

        def check(build):
            with patch("server.lifecycle.setup._which", return_value="/usr/bin/swift"), \
                 patch.object(media_engine, "binary_path", return_value=binary), \
                 patch.object(media_engine, "build_media_engine_sync", side_effect=build):
                return build_simulator_preview_engine().message

        assert check(rebuild).startswith("Built"), "not there before: built"
        assert check(lambda: None).startswith("Up to date")
        assert check(rebuild).startswith("Built"), "replaced: built"

    def test_no_swift_is_skipped_and_builds_nothing(self):
        """A missing feature, not a broken install. And no second installer
        prompt: `build_preview_app` has just offered one for the same tools."""
        from server.lifecycle.setup import build_simulator_preview_engine

        with patch("server.lifecycle.setup._which", return_value=None), \
             patch("server.lifecycle.setup._prompt_yn") as prompt, \
             patch("server.device.media.media_engine.build_media_engine_sync") as build:
            result = build_simulator_preview_engine()

        assert result.status == CheckStatus.SKIPPED
        assert result.fixable is True
        assert "xcode-select --install" in (result.detail or "")
        build.assert_not_called()
        prompt.assert_not_called()

    def test_an_install_without_the_sources_is_skipped(self):
        from server.lifecycle.setup import build_simulator_preview_engine

        with patch("server.device.media.media_engine.package_dir", return_value=None), \
             patch("server.lifecycle.setup._which", return_value="/usr/bin/swift"), \
             patch("server.device.media.media_engine.build_media_engine_sync") as build:
            result = build_simulator_preview_engine()

        assert result.status == CheckStatus.SKIPPED
        build.assert_not_called()

    @pytest.mark.parametrize("error", [
        RuntimeError("Failed to build quern-media:\nerror: no such module"),
        PermissionError("~/.quern/bin is not writable"),
    ])
    def test_a_failure_warns_rather_than_stopping_setup(self, error):
        from server.lifecycle.setup import build_simulator_preview_engine

        with patch("server.lifecycle.setup._which", return_value="/usr/bin/swift"), \
             patch("server.device.media.media_engine.build_media_engine_sync",
                   side_effect=error):
            result = build_simulator_preview_engine()

        assert result.status == CheckStatus.WARNING
        assert str(error) in (result.detail or "")


class TestTunneldDriftReporting:
    """The staleness check tests two conditions with different remedies, and
    reported the log path whichever one failed."""

    def test_a_drifted_binary_is_not_reported_as_a_log_path(self, monkeypatch):
        """The symptom that prompted this: a machine reinstalled the daemon,
        the log path became correct, and doctor went on printing the log path
        as the problem -- so the reinstall looked like it had not worked."""
        from pathlib import Path

        from server.device.ios import tunneld

        monkeypatch.setattr(tunneld, "_read_installed_plist", lambda: {"Label": "x"})
        monkeypatch.setattr(tunneld, "installed_plist_log_path", lambda: tunneld.LOG_PATH)
        monkeypatch.setattr(
            tunneld, "installed_plist_arguments",
            lambda: ["/old/pmd3", "remote", "tunneld"],
        )
        monkeypatch.setattr(tunneld, "find_pymobiledevice3_binary", lambda: Path("/new/pmd3"))

        drift = tunneld.installed_plist_drift()
        assert drift is not None
        assert "/old/pmd3" in drift and "/new/pmd3" in drift
        assert "log path" not in drift

    def test_a_stale_log_path_still_says_so(self, monkeypatch):
        from pathlib import Path

        from server.device.ios import tunneld

        monkeypatch.setattr(tunneld, "_read_installed_plist", lambda: {"Label": "x"})
        monkeypatch.setattr(
            tunneld, "installed_plist_log_path", lambda: Path("/Users/x/.quern/tunneld.log")
        )
        drift = tunneld.installed_plist_drift()
        assert drift is not None and "log path" in drift

    @pytest.mark.asyncio
    async def test_a_missing_binary_still_reports_plist_drift(self, monkeypatch, tmp_path):
        """"pymobiledevice3 not found" and "the daemon points at a binary that
        no longer exists" are the same situation from two ends, and only the
        second says the daemon is broken too. Returning early reported the
        first and hid the second."""

        from server.device.ios import tunneld

        plist = tmp_path / "com.quern.tunneld.plist"
        plist.write_text("")
        monkeypatch.setattr(tunneld, "PLIST_PATH", plist)
        monkeypatch.setattr(tunneld, "_read_installed_plist", lambda: {"Label": "x"})
        monkeypatch.setattr(tunneld, "find_pymobiledevice3_binary", lambda: None)
        monkeypatch.setattr(tunneld, "installed_plist_log_path", lambda: tunneld.LOG_PATH)
        monkeypatch.setattr(
            tunneld, "installed_plist_arguments",
            lambda: ["/gone/pmd3", "remote", "tunneld"],
        )

        health = await tunneld.tunneld_health()
        assert health.status == "no_binary"
        assert "/gone/pmd3" in health.detail, "drift was not surfaced"

    def test_wrong_trailing_arguments_are_drift(self, monkeypatch):
        """generate_plist() writes [binary, "remote", "tunneld"]. A plist with
        the right binary and different trailing arguments launches something
        other than the tunnel daemon, and passed a check that read args[0]."""
        from server.device.ios import tunneld

        monkeypatch.setattr(tunneld, "_read_installed_plist", lambda: {"Label": "x"})
        monkeypatch.setattr(tunneld, "installed_plist_log_path", lambda: tunneld.LOG_PATH)
        monkeypatch.setattr(
            tunneld, "installed_plist_arguments",
            lambda: ["/usr/bin/pmd3", "remote", "something-else"],
        )
        drift = tunneld.installed_plist_drift()
        assert drift is not None and "arguments are" in drift

    def test_a_current_plist_reports_no_drift(self, monkeypatch):
        from pathlib import Path

        from server.device.ios import tunneld

        monkeypatch.setattr(tunneld, "_read_installed_plist", lambda: {"Label": "x"})
        monkeypatch.setattr(tunneld, "installed_plist_log_path", lambda: tunneld.LOG_PATH)
        monkeypatch.setattr(
            tunneld, "installed_plist_arguments",
            lambda: ["/same/pmd3", "remote", "tunneld"],
        )
        monkeypatch.setattr(tunneld, "find_pymobiledevice3_binary", lambda: Path("/same/pmd3"))
        assert tunneld.installed_plist_drift() is None


def _forbid_network(monkeypatch):
    """Make any outbound request an immediate failure.

    These tests pass today only because an early return fires first. Reorder
    or remove that return and they would quietly start calling api.github.com
    -- slow, nondeterministic, broken offline, and exactly what CONTRIBUTING
    warns about.
    """
    def _boom(*a, **kw):
        raise AssertionError("test reached the network")

    monkeypatch.setattr("urllib.request.urlopen", _boom)


class TestFetchMenubarApp:
    """v0.15.0 reached existing users without the menu-bar app, and those
    machines cannot repair themselves: `quern update` sees the latest version
    already installed and downloads nothing. Setup is the first code of ours
    that runs on them."""

    def test_a_git_checkout_is_left_alone(self, tmp_path, monkeypatch):
        """A developer builds the app themselves; fetching a release build
        over a working tree would be wrong."""
        from server.lifecycle.setup import fetch_menubar_app

        _forbid_network(monkeypatch)
        (tmp_path / ".git").mkdir()
        assert fetch_menubar_app(tmp_path) is None

    def test_an_install_that_has_the_app_is_left_alone(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import fetch_menubar_app

        _forbid_network(monkeypatch)
        (tmp_path / "Quern.app").mkdir()
        assert fetch_menubar_app(tmp_path) is None

    def test_it_does_nothing_off_macos(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Linux")
        assert setup_mod.fetch_menubar_app(tmp_path) is None

    def test_a_release_without_the_asset_is_skipped_not_failed(self, tmp_path, monkeypatch):
        """Releases cut before the asset existed have nothing to offer, and
        saying so is more useful than a download error."""
        import io as _io
        import json

        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        payload = json.dumps({"assets": []}).encode()

        class _Resp:
            def read(self):
                return payload
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        result = setup_mod.fetch_menubar_app(tmp_path)
        assert result.status == CheckStatus.SKIPPED
        assert _io  # keep the import meaningful for linters

    def test_a_network_failure_warns_rather_than_ending_setup(self, tmp_path, monkeypatch):
        """A missing menu-bar app is a missing convenience; failing setup over
        it would be worse than the gap it fills."""
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *a, **k: (_ for _ in ()).throw(OSError("network is down")),
        )
        result = setup_mod.fetch_menubar_app(tmp_path)
        assert result.status == CheckStatus.WARNING
        assert "network is down" in (result.detail or "")
        assert "releases/tag" in (result.detail or ""), "no manual route offered"

    @pytest.mark.release_download
    def test_extraction_goes_through_macos_tar(self, tmp_path, monkeypatch):
        """Python's tarfile cannot extract this bundle correctly.

        The archive carries AppleDouble metadata. macOS tar applies those as
        extended attributes and removes them; tarfile writes them as literal
        `._Contents` files inside the bundle, which breaks the code signature
        seal and makes Gatekeeper reject the app with "a sealed resource is
        missing or invalid". Measured: 21 entries where a correct bundle has
        10, and the damaged copy still passes `stapler validate`, so nothing
        short of `spctl` notices.

        Asserting on the command is a proxy for a property no unit test can
        check without a signed artifact and a network fetch.
        """
        import json

        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        payload = json.dumps({
            "assets": [{
                "name": "quern-9.9.9.tar.gz",
                "browser_download_url": "https://github.com/quern-dev/quern/releases/download/v9.9.9/q.tar.gz",
            }]
        }).encode()

        class _Resp:
            def __init__(self, body=payload):
                self._body = body
            def read(self, n=None):
                body, self._body = self._body, b""
                return body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        monkeypatch.setattr("server.get_version", lambda: "9.9.9")

        calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "stopped before extraction")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        setup_mod.fetch_menubar_app(tmp_path)

        assert calls, "nothing was executed to extract the archive"
        assert calls[0][0] == "/usr/bin/tar", f"extracted with {calls[0][0]}, not macOS tar"

    def test_a_tampered_bundle_is_refused(self, tmp_path, monkeypatch):
        """This is an executable fetched over the network and then launched,
        so "the release asset said so" is not sufficient provenance."""
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "codesign" and "--verify" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "code object is not signed")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="signature is not valid"):
            setup_mod._verify_menubar_app(tmp_path / "Quern.app", "9.9.9")

    def test_a_bundle_signed_by_someone_else_is_refused(self, tmp_path, monkeypatch):
        """A valid signature says nothing about whose it is."""
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "codesign" and "-dv" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "TeamIdentifier=EVIL123456\n")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="expected 3QUH73KW5Q"):
            setup_mod._verify_menubar_app(tmp_path / "Quern.app", "9.9.9")

    def test_gatekeeper_rejection_is_refused(self, tmp_path, monkeypatch):
        """A bundle can be validly signed by us and still not notarized."""
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "spctl":
                return subprocess.CompletedProcess(cmd, 3, "", "rejected")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="Gatekeeper rejects it"):
            setup_mod._verify_menubar_app(tmp_path / "Quern.app", "9.9.9")

    def test_our_own_signed_bundle_passes(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "codesign" and "-dv" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, "", f"TeamIdentifier={setup_mod.RELEASE_TEAM_ID}\n"
                )
            if "PlistBuddy" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 0, "9.9.9\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        setup_mod._verify_menubar_app(tmp_path / "Quern.app", "9.9.9")  # must not raise

    @staticmethod
    def _endless(monkeypatch, setup_mod, chunk=b"x" * 1024, clock_step=0.0):
        """A server that never stops sending, and a clock `clock_step` apart
        per read. Returns the kwargs urlopen was called with."""
        seen = {}
        now = {"t": 0.0}

        sent = {"chunks": 0}

        class Resp:
            def read(self, _n):
                now["t"] += clock_step
                sent["chunks"] += 1
                if sent["chunks"] > 4096:
                    # The fake has to end. With the clock frozen for the
                    # size-cap test, removing the cap left the loop with no
                    # exit at all: the mutant filled the disk until CI killed
                    # the job, which is not a readable failure.
                    raise AssertionError("the download was never bounded")
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(url, **kw):
            seen.update(kw)
            return Resp()

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        monkeypatch.setattr(setup_mod.time, "monotonic", lambda: now["t"])
        return seen

    @pytest.mark.release_download
    def test_a_stalled_download_has_a_socket_timeout(self, tmp_path, monkeypatch):
        """urlretrieve takes no timeout and defaults to none, so a stalled
        transfer held setup open with no deadline. Run, not read: this used to
        grep the source of a function the download has since moved out of."""
        from server.lifecycle import setup as setup_mod

        seen = self._endless(monkeypatch, setup_mod, clock_step=10.0)
        with pytest.raises(RuntimeError):
            setup_mod.download_release_app("https://github.com/x", "0.18.4", tmp_path)
        assert seen.get("timeout"), "the transfer has no socket timeout"

    @pytest.mark.release_download
    def test_a_download_that_never_ends_hits_the_deadline(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        self._endless(monkeypatch, setup_mod, clock_step=10.0)
        with pytest.raises(RuntimeError, match="180s"):
            setup_mod.download_release_app("https://github.com/x", "0.18.4", tmp_path)

    @pytest.mark.release_download
    def test_a_download_that_never_ends_hits_the_size_cap(self, tmp_path, monkeypatch):
        """With the real 200MB cap this wrote 200MB to disk to prove it."""
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod, "MAX_ASSET_BYTES", 256 * 1024)
        self._endless(monkeypatch, setup_mod, chunk=b"x" * (64 * 1024))
        with pytest.raises(RuntimeError, match="MB"):
            setup_mod.download_release_app("https://github.com/x", "0.18.4", tmp_path)
        written = sum(f.stat().st_size for f in tmp_path.iterdir() if f.is_file())
        assert written < 2 * 1024 * 1024, f"wrote {written} bytes"

    def test_an_older_genuine_build_is_refused(self, tmp_path, monkeypatch):
        """Signature, team and Gatekeeper are all satisfied by any genuine
        Quern app we ever signed, so a replaced asset containing an older real
        build would pass every one of them. That is a downgrade, not a
        forgery, and the asset name alone does not rule it out."""
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "codesign" and "-dv" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, "", f"TeamIdentifier={setup_mod.RELEASE_TEAM_ID}\n"
                )
            if "PlistBuddy" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 0, "0.14.1\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="it is v0.14.1, but v0.15.0 was requested"):
            setup_mod._verify_menubar_app(tmp_path / "Quern.app", "0.15.0")

    def test_the_matching_version_is_accepted(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        def fake_run(cmd, **kw):
            if cmd[0] == "codesign" and "-dv" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, "", f"TeamIdentifier={setup_mod.RELEASE_TEAM_ID}\n"
                )
            if "PlistBuddy" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 0, "0.15.0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
        setup_mod._verify_menubar_app(tmp_path / "Quern.app", "0.15.0")  # must not raise


    @pytest.mark.release_download
    def test_verification_runs_before_the_app_is_installed(self, tmp_path, monkeypatch):
        """Every other test calls _verify_menubar_app directly. Deleting its
        call site left the whole suite green while setup would download,
        install and launch an unverified bundle -- and because urllib writes
        no quarantine attribute, macOS gives it no first-launch assessment
        either. This is the only trust gate in that path."""
        import json

        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        monkeypatch.setattr("server.get_version", lambda: "9.9.9")
        payload = json.dumps({
            "assets": [{
                "name": "quern-9.9.9.tar.gz",
                "browser_download_url": "https://github.com/quern-dev/quern/releases/download/v9.9.9/q.tar.gz",
            }]
        }).encode()

        class _Resp:
            def __init__(self):
                self._body = payload
            def read(self, n=None):
                body, self._body = self._body, b""
                return body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())

        def fake_tar(cmd, **kw):
            # Stand in for a successful extraction.
            if cmd and "tar" in str(cmd[0]):
                member = Path(kw.get("cwd") or cmd[cmd.index("-C") + 1])
                (member / "quern-9.9.9" / "Quern.app").mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(setup_mod.subprocess, "run", fake_tar)

        called: list[str] = []

        def refusing_verify(app, version):
            called.append(str(app))
            raise setup_mod._UntrustedBundle("substituted asset")

        monkeypatch.setattr(setup_mod, "_verify_menubar_app", refusing_verify)

        result = setup_mod.fetch_menubar_app(tmp_path)

        assert called, "the bundle was installed without ever being verified"
        assert not (tmp_path / "Quern.app").exists(), "a rejected bundle was installed"
        assert result.status == CheckStatus.ERROR

    def test_an_asset_url_off_github_is_refused(self, tmp_path, monkeypatch):
        """The URL comes out of the API response. Anything not on github.com
        means the response is not what we think it is, and following it would
        fetch code from somewhere else entirely."""
        import json

        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        monkeypatch.setattr("server.get_version", lambda: "9.9.9")
        payload = json.dumps({
            "assets": [{
                "name": "quern-9.9.9.tar.gz",
                "browser_download_url": "https://evil.example/q.tar.gz",
            }]
        }).encode()

        class _Resp:
            def __init__(self):
                self._body = payload
            def read(self, n=None):
                body, self._body = self._body, b""
                return body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
        result = setup_mod.fetch_menubar_app(tmp_path)
        assert result.status == CheckStatus.ERROR
        assert "not on the release host" in (result.detail or "")


def _boom_oserror(*a, **kw):
    raise OSError("simulated failure")


class TestMenubarInstallLocation:
    """The app was installed into the payload directory under ~/.local, which
    Spotlight excludes, and `open` activated the running old build instead of
    starting the new one — so an update could never deliver a new app to
    anyone already running one."""

    def test_the_app_is_installed_where_a_person_can_find_it(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        root = tmp_path / "install"
        apps = tmp_path / "Applications"
        (root / "Quern.app").mkdir(parents=True)

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod, "_run", lambda cmd, timeout=30: (0, "", ""))

        result = setup_mod.launch_menubar_app(root)

        assert (apps / "Quern.app").exists(), "app was not installed to ~/Applications"
        assert not (root / "Quern.app").exists(), "a second copy was left in the payload dir"
        assert result.status == CheckStatus.OK

    def test_a_running_instance_is_quit_before_the_new_one_opens(self, tmp_path, monkeypatch):
        """`open` activates a running instance rather than starting the new
        binary. Without a quit first, setup reports "Launched" while the old
        build keeps running — true, and describing something that did not
        happen."""
        from server.lifecycle import setup as setup_mod

        root = tmp_path / "install"
        apps = tmp_path / "Applications"
        (root / "Quern.app").mkdir(parents=True)
        calls: list[list[str]] = []
        alive = {"yes": True}

        def record(cmd, timeout=30):
            calls.append(cmd)
            if cmd[0] == "pgrep":
                # Running until the quit, gone after it.
                return (0, "4242", "") if alive["yes"] else (1, "", "")
            if cmd[0] == "osascript":
                alive["yes"] = False
            return (0, "", "")

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod, "_run", record)
        setup_mod.launch_menubar_app(root)

        quit_at = next(i for i, c in enumerate(calls) if c[0] == "osascript")
        open_at = next(i for i, c in enumerate(calls) if c[0] == "open")
        assert quit_at < open_at, "opened the app before asking the old one to quit"
        # The bundle it is replacing, not any Quern: the quit asks by
        # application name, so a generic question stops someone else's copy.
        import re as _re

        pgrep_before_quit = next(c for c in calls if c[0] == "pgrep")
        assert _re.escape(str(apps / "Quern.app")) in pgrep_before_quit[-1], pgrep_before_quit

    def test_an_already_installed_app_is_not_refetched(self, tmp_path, monkeypatch):
        """After the first setup the app lives only in ~/Applications.
        Checking the payload directory alone would download it every run."""
        from server.lifecycle import setup as setup_mod

        root = tmp_path / "install"
        root.mkdir()
        apps = tmp_path / "Applications"
        (apps / "Quern.app").mkdir(parents=True)

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        _forbid_network(monkeypatch)

        assert setup_mod.fetch_menubar_app(root) is None

    def test_nothing_is_left_behind_in_the_payload_directory(self, tmp_path, monkeypatch):
        """The delivered copy is moved, not copied, so an old app cannot sit
        forgotten under ~/.local while a newer one runs from ~/Applications."""
        from server.lifecycle import setup as setup_mod

        root = tmp_path / "install"
        apps = tmp_path / "Applications"
        (root / "Quern.app" / "Contents").mkdir(parents=True)

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod, "_run", lambda cmd, timeout=30: (0, "", ""))
        setup_mod.launch_menubar_app(root)

        assert list(root.iterdir()) == [], "a copy was left in the payload directory"

    def test_a_failed_install_says_where_the_app_actually_is(self, tmp_path, monkeypatch):
        """The move empties the payload directory before the final rename, so
        a failure after that point left the advice pointing at a path that no
        longer existed."""
        from server.lifecycle import setup as setup_mod

        root = tmp_path / "install"
        apps = tmp_path / "Applications"
        (root / "Quern.app" / "Contents").mkdir(parents=True)

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod, "_run", lambda cmd, timeout=30: (0, "", ""))
        monkeypatch.setattr(setup_mod.os, "replace", _boom_oserror)

        result = setup_mod.launch_menubar_app(root)

        assert result.status == CheckStatus.WARNING
        named = result.detail.split("The app is at ")[-1].rstrip(".").strip()
        assert Path(named).exists(), f"pointed at {named}, which does not exist"
        # And it must be back where the next run will find it, not stranded
        # under the temporary staging name -- which exists, so merely checking
        # existence passes while the app is somewhere nobody would look.
        assert Path(named).name == "Quern.app", f"left at {named}"
        assert (root / "Quern.app").exists(), "not restored to the payload directory"

    def test_a_source_only_install_is_left_alone(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", tmp_path / "Applications")
        assert setup_mod.launch_menubar_app(tmp_path / "install") is None


class TestTheMenubarAppIsNotLeftStopped:
    """#215: setup quit the running app and reopened it on every run -- every
    run on a git install, where nothing is ever delivered -- and a failed
    reopen (`-600`) left the machine with no menu bar at all."""

    @staticmethod
    def _machine(monkeypatch, setup_mod, tmp_path, *, running, open_results):
        """`_run` for a machine whose app is (not) running and whose `open`
        answers from `open_results` in turn. Returns the commands seen."""
        apps = tmp_path / "Applications"
        (apps / "Quern.app").mkdir(parents=True)
        monkeypatch.setattr(setup_mod, "MENUBAR_APP_DIR", apps)
        monkeypatch.setattr(setup_mod.time, "sleep", lambda _s: None)
        state = {"running": running}
        answers = list(open_results)
        calls: list[list[str]] = []

        def run(cmd, timeout=30):
            calls.append(cmd)
            if cmd[0] == "pgrep":
                return (0, "4242", "") if state["running"] else (1, "", "")
            if cmd[0] == "osascript":
                state["running"] = False
                return (0, "", "")
            if cmd[0] == "open":
                rc, err = answers.pop(0) if answers else (0, "")
                if rc == 0:
                    state["running"] = True
                return (rc, "", err)
            return (0, "", "")

        monkeypatch.setattr(setup_mod, "_run", run)
        return calls

    def test_a_running_app_with_nothing_new_is_left_alone(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        calls = self._machine(monkeypatch, setup_mod, tmp_path, running=True, open_results=[])
        (tmp_path / "install").mkdir()

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.OK
        assert not [c for c in calls if c[0] in ("osascript", "open")], (
            f"restarted an app that had nothing new to run: {calls}"
        )

    def test_a_stopped_app_with_nothing_new_is_started(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        calls = self._machine(monkeypatch, setup_mod, tmp_path, running=False,
                              open_results=[(0, "")])
        (tmp_path / "install").mkdir()

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.OK
        assert [c[0] for c in calls if c[0] in ("osascript", "open")] == ["open"]

    def test_the_error_a_just_quit_app_gives_is_retried(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        busy = "_LSOpenURLsWithCompletionHandler() failed with error -600."
        calls = self._machine(monkeypatch, setup_mod, tmp_path, running=True,
                              open_results=[(1, busy), (1, busy), (0, "")])
        (tmp_path / "install" / "Quern.app").mkdir(parents=True)

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.OK, result
        assert len([c for c in calls if c[0] == "open"]) == 3

    def test_other_failures_are_not_retried(self, tmp_path, monkeypatch):
        from server.lifecycle import setup as setup_mod

        calls = self._machine(monkeypatch, setup_mod, tmp_path, running=False,
                              open_results=[(1, "The application cannot be opened.")] * 5)
        (tmp_path / "install").mkdir()

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.WARNING
        assert len([c for c in calls if c[0] == "open"]) == 1

    def test_stopping_it_and_failing_to_restart_says_so(self, tmp_path, monkeypatch):
        """The machine has no menu bar because setup stopped it. "Could not
        launch" hides that; the reader needs to know it was running before."""
        from server.lifecycle import setup as setup_mod

        busy = "failed with error -600."
        calls = self._machine(monkeypatch, setup_mod, tmp_path, running=True,
                              open_results=[(1, busy)] * 99)
        (tmp_path / "install" / "Quern.app").mkdir(parents=True)

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.WARNING
        assert "Stopped" in result.message, result.message
        installed = tmp_path / "Applications" / "Quern.app"
        assert f"open {installed}" in result.detail, result.detail
        opens = len([c for c in calls if c[0] == "open"])
        assert opens == setup_mod._OPEN_ATTEMPTS, f"retried {opens} times"

    def test_a_first_install_that_fails_to_launch_does_not_claim_it_stopped_one(
        self, tmp_path, monkeypatch,
    ):
        """Nothing was running, so nothing was stopped. Found in review."""
        from server.lifecycle import setup as setup_mod

        self._machine(monkeypatch, setup_mod, tmp_path, running=False,
                      open_results=[(1, "The application cannot be opened.")])
        (tmp_path / "install" / "Quern.app").mkdir(parents=True)

        result = setup_mod.launch_menubar_app(tmp_path / "install")

        assert result.status == CheckStatus.WARNING
        assert "Stopped" not in result.message, result.message
        assert result.message == "Could not launch Quern.app"


class TestOtherQuernOnPath:
    """A second `quern` on PATH is what makes a stale shell hash possible."""

    def _make(self, directory: Path, executable: bool = True) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "quern"
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755 if executable else 0o644)
        return path

    def test_reports_nothing_when_ours_is_the_only_copy(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import _other_quern_on_path

        ours = self._make(tmp_path / "local" / "bin")
        monkeypatch.setenv("PATH", f"{ours.parent}:{tmp_path / 'empty'}")

        assert _other_quern_on_path(ours) == []

    def test_reports_a_second_copy_in_path_order(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import _other_quern_on_path

        ours = self._make(tmp_path / "local" / "bin")
        clone = self._make(tmp_path / "Dev" / "quern")
        other = self._make(tmp_path / "opt" / "bin")
        monkeypatch.setenv("PATH", f"{ours.parent}:{clone.parent}:{other.parent}")

        assert _other_quern_on_path(ours) == [clone, other]

    def test_ignores_a_non_executable_file(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import _other_quern_on_path

        ours = self._make(tmp_path / "local" / "bin")
        stub = self._make(tmp_path / "Dev" / "quern", executable=False)
        monkeypatch.setenv("PATH", f"{ours.parent}:{stub.parent}")

        assert _other_quern_on_path(ours) == []

    def test_ignores_a_directory_named_quern(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import _other_quern_on_path

        ours = self._make(tmp_path / "local" / "bin")
        (tmp_path / "Dev" / "quern").mkdir(parents=True)
        monkeypatch.setenv("PATH", f"{ours.parent}:{tmp_path / 'Dev'}")

        assert _other_quern_on_path(ours) == []

    def test_survives_an_empty_path_entry(self, tmp_path, monkeypatch):
        from server.lifecycle.setup import _other_quern_on_path

        ours = self._make(tmp_path / "local" / "bin")
        monkeypatch.setenv("PATH", f"{ours.parent}::")

        assert _other_quern_on_path(ours) == []

    def test_setup_warns_rather_than_reporting_a_clean_install(self, tmp_path, monkeypatch):
        """The whole point: a shadowed wrapper must not read as all-clear."""
        from server.lifecycle import setup as setup_mod

        project = tmp_path / "clone"
        (project / ".venv" / "bin").mkdir(parents=True)
        (project / ".venv" / "bin" / "python").write_text("")
        (project / "server").mkdir()

        home = tmp_path / "home"
        clone_copy = self._make(project)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        # WRAPPER_PATH is resolved at import, so patching `Path.home` no longer
        # redirects it -- this test wrote to the developer's real
        # ~/.local/bin/quern until the guard in conftest caught it. The constant
        # exists precisely so the redirect is one line and in one place.
        monkeypatch.setattr(setup_mod, "WRAPPER_PATH", home / ".local" / "bin" / "quern")
        monkeypatch.setattr(setup_mod, "_find_project_root", lambda: project)
        monkeypatch.setenv("PATH", f"{home / '.local' / 'bin'}:{project}")

        result = setup_mod.install_wrapper_script()

        assert result.status is CheckStatus.WARNING
        assert str(clone_copy) in result.detail
        assert "rehash" in result.detail


def _stub_the_checks_before_the_venv(monkeypatch):
    """Get `run_setup` as far as the venv block, on any machine.

    Two things sit in front of it and both bite.

    `check_homebrew` halts the run outright when brew is missing, so on a
    machine without it these tests never reach the code they name -- and every
    assertion about "it stopped" is satisfied by the *Homebrew* stop. That is
    how `TestAFailedVenvRecreateStopsThere` passed with its fix fully reverted.

    `check_python` is worse than a false pass: the venv tests answer yes to
    every prompt, and the Python check offers a Homebrew install. `_brew_install`
    calls `subprocess.run(["brew", "install", ...])` directly rather than through
    the patched `_run`, so nothing in the test or in conftest stops a real
    install. Latent only because the suite runs on a supported interpreter --
    which is exactly what the recreate branch under test assumes is not the case.
    """
    from server.lifecycle import setup
    from server.lifecycle.setup import CheckResult, CheckStatus

    monkeypatch.setattr(
        setup, "check_homebrew",
        lambda *a, **k: CheckResult(
            name="Homebrew", status=CheckStatus.OK, message="stubbed",
        ),
    )
    monkeypatch.setattr(
        setup, "check_python",
        lambda *a, **k: CheckResult(
            name="Python", status=CheckStatus.OK, message="stubbed",
        ),
    )
    monkeypatch.setattr(
        setup, "_brew_install",
        lambda *a, **k: pytest.fail("a test shelled out to a real `brew install`"),
    )


class TestTheVenvIsNotAQuestion:
    """A venv inside the install directory *is* the install, the way
    node_modules is `npm install`, so setup creates one rather than asking.

    It used to ask, and with no terminal `_prompt_yn` declines rather than
    hanging -- so an unattended install (the `curl | bash` one-liner in a
    provisioning script, or the menu bar's update) stopped with a tree it
    could not run. There was never a second answer either: every check past
    this point needs the venv.

    What must survive from the old behaviour is the *stop*. Falling through
    reaches a block commented "we're inside the venv" that reports the check
    OK, and the run then died at the first third-party import with
    `ModuleNotFoundError: No module named 'httpx'` -- several hundred lines
    from the cause, naming a dependency the user never mentioned.
    """

    def _no_venv(self, monkeypatch, tmp_path):
        from server.lifecycle import setup

        _stub_the_checks_before_the_venv(monkeypatch)
        (tmp_path / "pyproject.toml").write_text("")
        monkeypatch.setattr(setup, "_find_project_root", lambda *a, **k: tmp_path)
        # Not in a venv.
        monkeypatch.setattr(setup.sys, "prefix", "/usr/local", raising=False)
        monkeypatch.setattr(setup.sys, "base_prefix", "/usr/local", raising=False)
        return setup

    def test_it_is_created_without_being_asked_about(self, monkeypatch, tmp_path):
        """The regression guard for the change itself: no prompt, and a venv."""
        setup = self._no_venv(monkeypatch, tmp_path)
        asked, created = [], []
        monkeypatch.setattr(setup, "_prompt_yn",
                            lambda q, *a, **k: asked.append(q) or False)
        monkeypatch.setattr(setup, "create_venv",
                            lambda *a, **k: created.append(True) or True)
        monkeypatch.setattr(setup, "_reexec_in_venv", lambda *a, **k: 0)

        setup.run_setup()

        assert created == [True], "no venv was created"
        assert not any("virtual environment" in q.lower() for q in asked), (
            "setup asked whether to create the venv, which an unattended run "
            "answers no to, leaving a tree it cannot run"
        )

    def test_a_failure_to_create_one_stops_there(self, monkeypatch, tmp_path, capsys):
        setup = self._no_venv(monkeypatch, tmp_path)
        monkeypatch.setattr(setup, "create_venv", lambda *a, **k: False)

        # The load-bearing assertion. `run_setup` returns 1 for plenty of
        # reasons in a sandbox, so an exit code alone does not show it stopped
        # *here* -- with the return removed it falls through, every later check
        # runs against an interpreter with no dependencies, and the run still
        # ends in 1. Pinning the first check past the venv block is what
        # distinguishes "stopped" from "carried on and failed anyway".
        reached = []
        monkeypatch.setattr(setup, "check_mitmdump",
                            lambda *a, **k: reached.append(True))

        rc = setup.run_setup()

        assert reached == [], (
            "setup carried on without the venv it failed to create, which is "
            "how this surfaced as ModuleNotFoundError several hundred lines "
            "later"
        )
        assert rc == 1, "a failed venv was reported as success"
        out = capsys.readouterr().out
        assert "Failed to create virtual environment" in out, (
            "the summary does not say why it stopped"
        )
        assert "httpx" not in out, (
            "the failure surfaced as a missing dependency rather than the "
            "step that caused it"
        )

    def test_a_failure_still_reports_what_was_never_asked(
        self, monkeypatch, tmp_path, capsys
    ):
        """The early return skips the block that names unanswered questions and
        says to run setup in a terminal. Other prompts run before this one, so
        a machine with no terminal still needs that report."""
        setup_mod = self._no_venv(monkeypatch, tmp_path)

        # Stands in for an earlier prompt that went unanswered, recorded at the
        # point the real no-terminal path would have recorded it. It cannot be
        # pre-seeded -- `run_setup` clears `_UNASKED` on entry -- and it cannot
        # be the venv question any more, which is the point of this change.
        def fails_after_something_went_unasked(*a, **k):
            setup_mod._UNASKED.append("Node.js not found. Install via Homebrew?")
            return False

        monkeypatch.setattr(setup_mod, "create_venv",
                            fails_after_something_went_unasked)

        setup_mod.run_setup()

        out = capsys.readouterr().out
        assert "declined without asking" in out
        assert "quern setup" in out, "it does not say how to answer the question"


class TestAFailedVenvRecreateStopsThere:
    """One branch above the declined-venv fix, the same shape.

    "Recreate venv with X?" accepted -> the old venv is deleted -> `create_venv`
    fails -> execution fell through to the branch that prints "Virtual
    environment found but not activated" about a directory that no longer
    exists, then re-execs into it. That returns -1, so `quern setup` exits 255
    with no summary, no CheckResult and no guidance, having just destroyed the
    user's environment.
    """

    def test_it_reports_instead_of_re_execing_into_nothing(
        self, monkeypatch, tmp_path, capsys
    ):
        from server.lifecycle import setup

        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        (tmp_path / "pyproject.toml").write_text("")

        reexeced = []
        _stub_the_checks_before_the_venv(monkeypatch)
        monkeypatch.setattr(setup, "_find_project_root", lambda *a, **k: tmp_path)
        monkeypatch.setattr(setup, "_prompt_yn", lambda *a, **k: True)
        # Healthy but built on a too-new Python: the branch under test. The
        # placeholder `bin/python` would otherwise fail the health check and be
        # rebuilt before this branch is reached.
        monkeypatch.setattr(setup, "_venv_is_usable", lambda *a, **k: True)
        monkeypatch.setattr(setup, "create_venv", lambda *a, **k: False)
        monkeypatch.setattr(
            setup, "_reexec_in_venv", lambda *a, **k: reexeced.append(True) or -1,
        )

        # The branch only runs for a venv built with an unsupported Python when
        # a better one exists: venv one minor above PYTHON_MAX, best is 3.12.
        # Derived, not spelled: this said 3.14, and silently stopped reaching
        # the branch when 3.14 became supported (#455).
        monkeypatch.setattr(setup, "_find_best_python", lambda *a, **k: "python3.12")
        too_new = f"{setup.PYTHON_MAX[0]}.{setup.PYTHON_MAX[1] + 1}.0"

        def fake_run(cmd, *a, **k):
            if str(cmd[0]).endswith(".venv/bin/python"):
                return 0, f"Python {too_new}", ""
            return 0, "Python 3.12.0", ""

        monkeypatch.setattr(setup, "_run", fake_run)

        # Not inside a venv, so the block is reached at all.
        monkeypatch.setattr(setup.sys, "prefix", "/usr/local", raising=False)
        monkeypatch.setattr(setup.sys, "base_prefix", "/usr/local", raising=False)

        rc = setup.run_setup()

        assert reexeced == [], (
            "it re-execed into a venv it had just deleted, which exits 255 with "
            "no explanation"
        )
        assert rc == 1, "the failure did not reach the exit code"
        out = capsys.readouterr().out
        assert "Could not recreate the venv" in out, (
            "it stopped, but reported nothing -- the bug was exiting 255 with no "
            "summary, no CheckResult and no guidance, and a negative assertion "
            "alone does not pin that"
        )
        assert "found but not activated" not in out, (
            "it described a deleted directory as present"
        )


class TestTheEntryPointsParseTheirArguments:
    """Both dispatchers dropped everything after the subcommand, so a
    mistyped flag did the command's whole job with the flag discarded --
    worse than refusing, because the caller believes they opted in.

    None of this had a test: mutating the `-y` wiring out of *either* entry
    point left the suite green.
    """

    def _run_main(self, monkeypatch, argv):
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", *argv])
        called = {}
        monkeypatch.setattr(
            "server.lifecycle.setup.run_setup",
            lambda assume_yes=False: called.update(assume_yes=assume_yes) or 0,
        )
        with pytest.raises(SystemExit) as exc:
            entry.main()
        return exc.value.code, called

    def test_the_flag_reaches_run_setup(self, monkeypatch):
        for flag in ("-y", "--yes"):
            code, called = self._run_main(monkeypatch, ["setup", flag])
            assert code == 0
            assert called == {"assume_yes": True}, flag

    def test_plain_setup_does_not_assume_yes(self, monkeypatch):
        code, called = self._run_main(monkeypatch, ["setup"])
        assert called == {"assume_yes": False}

    def test_help_prints_usage_instead_of_running_setup(self, monkeypatch, capsys):
        """`quern setup --help` ran a full setup, which is how a review agent
        rewrote its own Claude hook while probing this."""
        code, called = self._run_main(monkeypatch, ["setup", "--help"])
        assert code == 0
        assert called == {}, "--help ran setup instead of printing usage"
        assert "Usage: quern setup" in capsys.readouterr().out

    def test_a_mistyped_flag_is_refused(self, monkeypatch, capsys):
        code, called = self._run_main(monkeypatch, ["setup", "--yse"])
        assert code == 2, "a typo ran setup with the flag silently discarded"
        assert called == {}
        assert "--yse" in capsys.readouterr().err

    @pytest.mark.parametrize("command", [
        "uninstall", "mcp-install", "grant-full-perms", "install-precommit-hook",
        "update",
    ])
    def test_the_siblings_refuse_a_stray_flag(self, monkeypatch, command, capsys):
        """`quern mcp-install --help` rewrote every MCP client config, and
        `quern update --help` ran a real update."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", command, "--badflag"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 2, f"{command} accepted a flag it does not take"
        assert "--badflag" in capsys.readouterr().err

    @pytest.mark.parametrize("command", [
        "uninstall", "mcp-install", "grant-full-perms", "install-precommit-hook",
        "update",
    ])
    def test_the_siblings_answer_help(self, monkeypatch, command, capsys):
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", command, "--help"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 0
        assert f"Usage: quern {command}" in capsys.readouterr().out

    @pytest.mark.parametrize("command", [
        "setup", "uninstall", "mcp-install", "grant-full-perms",
        "install-precommit-hook", "update",
    ])
    def test_a_stray_operand_is_refused(self, monkeypatch, command, capsys):
        """Rejecting unknown *flags* and then discarding leftover words is the
        same silent drop one level down: `quern update typo` ran a real
        update."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", command, "typo"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 2, f"{command} dispatched with a stray operand"
        assert "typo" in capsys.readouterr().err

    @pytest.mark.parametrize("command", [
        "set-channel", "set-auto-install-cert", "set-update-check",
    ])
    def test_a_setting_takes_one_value_and_no_more(self, monkeypatch, command, capsys):
        """Each helper reads only its first argument, so a second word was
        persisted-and-ignored: `quern set-channel stable typo` wrote stable
        and said nothing about the word it did not understand."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", command, "stable", "typo"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 2, f"{command} persisted a value it half-understood"
        assert "typo" in capsys.readouterr().err

    @pytest.mark.parametrize("command", [
        "set-channel", "set-auto-install-cert", "set-update-check",
    ])
    def test_a_setting_still_takes_its_one_value(self, monkeypatch, command):
        """The other half: the guard must not refuse the ordinary call."""
        import server.__main__ as entry

        seen = {}
        monkeypatch.setattr(entry, "_cmd_set_channel",
                            lambda a: seen.update(args=a) or 0)
        monkeypatch.setattr(entry, "_cmd_set_auto_install_cert",
                            lambda a: seen.update(args=a) or 0)
        monkeypatch.setattr(entry, "_cmd_set_update_check",
                            lambda a: seen.update(args=a) or 0)
        monkeypatch.setattr(entry.sys, "argv", ["quern", command, "on"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 0
        assert seen == {"args": ["on"]}, f"{command} did not receive its value"

    @pytest.mark.parametrize("targets", [
        ["codex"], ["cursor", "opencode"], ["all"], [],
    ])
    def test_mcp_install_still_takes_its_targets(self, monkeypatch, targets):
        """The operand guard counted `mcp-install` as taking none, so from
        0.19.0 every target was refused before the command ran. The tests that
        existed called `_cmd_mcp_install` directly and never saw it; this one
        goes through `main`, which is where the refusal happened."""
        import server.__main__ as entry

        seen = {}
        monkeypatch.setattr(entry, "_cmd_mcp_install",
                            lambda: seen.update(argv=entry.sys.argv[2:]) or 0)
        monkeypatch.setattr(entry.sys, "argv", ["quern", "mcp-install", *targets])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 0
        assert seen == {"argv": targets}, "mcp-install never ran with its targets"

    def test_mcp_install_refuses_a_target_mixed_in_with_valid_ones(
        self, monkeypatch, capsys,
    ):
        """Accepting targets must not reopen the silent drop: one bad word
        among good ones installs nothing."""
        import server.__main__ as entry

        called = {}
        monkeypatch.setattr(entry, "_cmd_mcp_install",
                            lambda: called.update(ran=True) or 0)
        monkeypatch.setattr(entry.sys, "argv",
                            ["quern", "mcp-install", "codex", "cdoex"])
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 2
        assert called == {}
        assert "cdoex" in capsys.readouterr().err

    def test_argparse_does_not_swallow_a_stray_flag(self, monkeypatch, capsys):
        """The other entry point. `parse_known_args` kept the leftovers only
        for the no-subcommand case, and discarded them everywhere else."""
        from server.cli import commands as _cli_commands
        from server.cli import commands as cli_commands

        monkeypatch.setattr(cli_commands.sys, "argv", ["quern", "setup", "--yse"])
        with pytest.raises(SystemExit) as exc:
            _cli_commands.cli()
        assert exc.value.code == 2
        assert "--yse" in capsys.readouterr().err


class TestUrlAndEnv:
    """`quern url` and `quern env` exist so a script never writes 9100 down.

    The shipped example did exactly that -- `os.getenv("QUERN_SERVER_URL",
    "http://127.0.0.1:9100")` -- which is the habit CONTRIBUTING forbids in
    the sentence "All consumers discover the server via ~/.quern/state.json.
    Never hardcode ports."
    """

    def _run(self, monkeypatch, argv, state=None, key=None):
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", *argv])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state", lambda: state,
        )
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda port, **kw: True,
        )
        monkeypatch.setattr(
            "server.lifecycle.ports._get_pid_on_port", lambda p: None,
        )
        if key is not None:
            import tempfile
            from pathlib import Path
            tmp = Path(tempfile.mkdtemp()) / "api-key"
            tmp.write_text(key)
            monkeypatch.setattr("server.config.API_KEY_FILE", tmp)
        with pytest.raises(SystemExit) as exc:
            entry.main()
        return exc.value.code

    def test_url_reports_the_port_the_server_actually_took(self, monkeypatch, capsys):
        """Not the default. A server that found 9100 busy is on another port,
        and that is precisely when a hardcoded URL fails."""
        code = self._run(monkeypatch, ["url"], state={"server_port": 9137})
        assert code == 0
        assert capsys.readouterr().out.strip() == "http://127.0.0.1:9137"

    def test_a_stale_state_file_is_not_a_running_server(self, monkeypatch, capsys):
        """A crash or a SIGKILL leaves state.json behind. Without a health
        check `quern url` exits 0 and hands a script a URL that refuses
        connections — worse than the hardcoded 9100 it replaced, because it
        looks authoritative."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", "url"])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state", lambda: {"server_port": 9137},
        )
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda port, **kw: False,
        )
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 1
        out, err = capsys.readouterr()
        assert out == "", "a script would have used this URL"
        assert "quern start" in err

    @pytest.mark.parametrize("port", [True, False, 0, 70000, -1, "9100", None, 3.5])
    def test_an_unusable_port_is_refused(self, monkeypatch, capsys, port):
        """`isinstance(port, int)` was the test, and `True` passes it —
        bool subclasses int — as do 0 and 70000."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", "url"])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state", lambda: {"server_port": port},
        )
        # Would pass the health check if it were ever reached, so a failure
        # here is the validation and nothing else.
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda p, **kw: True,
        )
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 1, f"{port!r} was accepted as a port"
        assert capsys.readouterr().out == ""

    def test_a_different_process_on_the_port_gets_nothing(self, monkeypatch, capsys):
        """Answering /health is not proof of being ours, and `quern env`
        prints the API key. Quern takes whatever port was free, so if it dies
        an untrusted local process can claim the freed one and answer 200."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", "env"])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state",
            lambda: {"server_port": 9137, "pid": 4242},
        )
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda p, **kw: True,
        )
        monkeypatch.setattr(
            "server.lifecycle.ports._get_pid_on_port", lambda p: 9999,
        )
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 1
        out, err = capsys.readouterr()
        assert out == "", "the API key went to a process that is not quern"
        assert "quern start" in err

    def test_our_own_server_is_accepted(self, monkeypatch, capsys):
        """The other half: the check must not refuse the real thing."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", "url"])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state",
            lambda: {"server_port": 9137, "pid": 4242},
        )
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda p, **kw: True,
        )
        monkeypatch.setattr(
            "server.lifecycle.ports._get_pid_on_port", lambda p: 4242,
        )
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 0
        assert capsys.readouterr().out.strip() == "http://127.0.0.1:9137"

    def test_an_unanswerable_owner_check_does_not_invent_a_refusal(
        self, monkeypatch, capsys
    ):
        """`lsof` can fail or be absent. "Could not ask" must not read as
        "an impostor" -- that would break the command on machines where the
        real server is running perfectly well."""
        import server.__main__ as entry

        monkeypatch.setattr(entry.sys, "argv", ["quern", "url"])
        monkeypatch.setattr(
            "server.lifecycle.state.read_state",
            lambda: {"server_port": 9137, "pid": 4242},
        )
        monkeypatch.setattr(
            "server.lifecycle.state.is_server_healthy", lambda p, **kw: True,
        )
        monkeypatch.setattr("server.lifecycle.ports._get_pid_on_port", lambda p: None)
        with pytest.raises(SystemExit) as exc:
            entry.main()
        assert exc.value.code == 0
        assert capsys.readouterr().out.strip() == "http://127.0.0.1:9137"

    def test_url_says_so_when_nothing_is_running(self, monkeypatch, capsys):
        code = self._run(monkeypatch, ["url"], state=None)
        assert code == 1
        out, err = capsys.readouterr()
        assert out == "", "a script would have eval'd or curl'd this"
        assert "quern start" in err

    def test_env_is_evalable(self, monkeypatch, capsys):
        code = self._run(
            monkeypatch, ["env"], state={"server_port": 9137}, key="s3cret",
        )
        assert code == 0
        lines = capsys.readouterr().out.strip().splitlines()
        assert lines == [
            "export QUERN_SERVER_URL=http://127.0.0.1:9137",
            "export QUERN_API_KEY=s3cret",
        ]

    def test_env_quotes_what_it_exports(self, monkeypatch, capsys):
        """An API key is opaque; a shell-special character in one must not
        become shell syntax when the caller evals it."""
        code = self._run(
            monkeypatch, ["env"], state={"server_port": 9137}, key="a b;rm -rf /",
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "export QUERN_API_KEY='a b;rm -rf /'" in out

    def test_env_prints_nothing_when_there_is_no_server(self, monkeypatch, capsys):
        """A partial environment is worse than none: `eval` would set half of
        it and the script would fail later, somewhere unrelated."""
        code = self._run(monkeypatch, ["env"], state=None, key="s3cret")
        assert code == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert "quern start" in err

    def test_env_does_not_emit_the_prototype_name(self, monkeypatch, capsys):
        """QUERN_DEBUG_SERVER_URL is the old name. The wrapper still honours
        it with a deprecation warning; nothing should be teaching it."""
        self._run(monkeypatch, ["env"], state={"server_port": 9137}, key="s3cret")
        assert "QUERN_DEBUG_SERVER_URL" not in capsys.readouterr().out


class TestRestartKeepsThePort:
    """`quern restart` takes no ports, so they arrived as None and the
    defaults were filled in — meaning a server on any other port came back on
    9100.

    Not hypothetical: `quern update` restarts the server for you, so an
    update silently moved it. The rehearsal caught this by starting a server
    on 9190 and watching it return on 9102.
    """

    def _resolved(self, monkeypatch, argv, state):
        """The ports `cli()` would hand to start, without starting anything."""
        from server.cli import commands as _cli_commands
        from server.cli import commands as cli_commands

        monkeypatch.setattr(cli_commands, "read_state", lambda: state)
        monkeypatch.setattr(cli_commands.sys, "argv", ["quern", *argv])
        seen = {}
        monkeypatch.setattr(cli_commands, "_cmd_restart",
                            lambda args: seen.update(port=args.port,
                                                     proxy=args.proxy_port))
        # `cli()` returns for restart rather than exiting; other commands
        # exit, so both are tolerated.
        with contextlib.suppress(SystemExit):
            _cli_commands.cli()
        return seen

    def test_it_returns_to_the_port_it_was_on(self, monkeypatch):
        seen = self._resolved(
            monkeypatch, ["restart"],
            state={"server_port": 9190, "proxy_port": 9191},
        )
        assert seen == {"port": 9190, "proxy": 9191}, (
            "the restart moved the server to the default port"
        )

    def test_an_explicit_port_still_wins(self, monkeypatch):
        """`quern restart --port N` is a request to move, and adopting the
        running port must not override it."""
        seen = self._resolved(
            monkeypatch, ["restart", "--port", "9300"],
            state={"server_port": 9190, "proxy_port": 9191},
        )
        assert seen["port"] == 9300
        assert seen["proxy"] == 9191, "the proxy port was not asked about"

    def test_with_no_server_it_falls_back_to_the_defaults(self, monkeypatch):
        from server.lifecycle.ports import DEFAULT_PROXY_PORT, DEFAULT_SERVER_PORT

        seen = self._resolved(monkeypatch, ["restart"], state=None)
        assert seen == {"port": DEFAULT_SERVER_PORT, "proxy": DEFAULT_PROXY_PORT}

    def test_a_junk_port_in_state_does_not_become_the_port(self, monkeypatch):
        """State is a file on disk and can be anything. A non-integer must
        fall through to the default rather than reaching `bind`."""
        from server.lifecycle.ports import DEFAULT_SERVER_PORT

        seen = self._resolved(
            monkeypatch, ["restart"],
            state={"server_port": "not-a-port", "proxy_port": None},
        )
        assert seen["port"] == DEFAULT_SERVER_PORT

    def test_start_is_not_affected(self, monkeypatch):
        """Only restart adopts. `quern start` with no port means the default,
        which is how someone deliberately returns a moved server to 9100."""
        from server.cli import commands as _cli_commands
        from server.cli import commands as cli_commands
        from server.lifecycle.ports import DEFAULT_SERVER_PORT

        monkeypatch.setattr(cli_commands, "read_state",
                            lambda: {"server_port": 9190, "proxy_port": 9191})
        monkeypatch.setattr(cli_commands.sys, "argv", ["quern", "start"])
        seen = {}
        monkeypatch.setattr(cli_commands, "_cmd_start",
                            lambda args: seen.update(port=args.port))
        with contextlib.suppress(SystemExit):
            _cli_commands.cli()
        assert seen == {"port": DEFAULT_SERVER_PORT}


# --------------------------------------------------------------------------
# A Node no MCP client can start the wrapper with (#506)
# --------------------------------------------------------------------------


def _node_sites(*statuses_versions):
    from server.lifecycle import node_env

    places = ["this terminal", "login shell", "GUI apps", "the Quern app"]
    return [node_env.NodeSite(place, "someone", status, "/n/node" if version else None, version)
            for place, (status, version) in zip(places, statuses_versions, strict=False)]


class TestMcpCannotStart:
    def test_every_place_too_old(self):
        from server.lifecycle import node_env
        from server.lifecycle.setup import mcp_cannot_start

        old = (node_env.TOO_OLD, "v22.12.0")
        assert mcp_cannot_start(_node_sites(old, old, old)) is True

    def test_one_place_with_a_good_node_is_enough(self):
        """A client reading that place starts it; mcp-install registers that
        one by absolute path."""
        from server.lifecycle import node_env
        from server.lifecycle.setup import mcp_cannot_start

        assert mcp_cannot_start(_node_sites(
            (node_env.TOO_OLD, "v22.12.0"), (node_env.OK, "v22.21.0"))) is False

    def test_missing_here_and_a_failed_probe_are_other_answers(self):
        from server.lifecycle import node_env
        from server.lifecycle.setup import mcp_cannot_start

        assert mcp_cannot_start(_node_sites((node_env.MISSING, None))) is False
        assert mcp_cannot_start(None) is False


class TestNodeSeverity:
    def _warning(self):
        return CheckResult(name="Node.js", status=CheckStatus.WARNING, message="v22.12.0 here")

    def test_a_person_running_setup_gets_an_error(self):
        from server.lifecycle.setup import _node_severity

        result = _node_severity(self._warning(), True, after_update=False)
        assert result.status == CheckStatus.ERROR
        assert "cannot start" in result.message

    def test_an_update_keeps_the_warning(self):
        from server.lifecycle.setup import _node_severity

        assert _node_severity(self._warning(), True, after_update=True).status == CheckStatus.WARNING

    def test_a_node_that_can_start_it_is_left_alone(self):
        from server.lifecycle.setup import _node_severity

        assert _node_severity(self._warning(), False, after_update=False).status == CheckStatus.WARNING


class TestTheClosingLine:
    def test_it_names_the_node_the_floor_and_the_fix(self, capsys, monkeypatch):
        from server.lifecycle import node_env
        from server.lifecycle import setup as setup_mod

        old = (node_env.TOO_OLD, "v22.12.0")
        setup_mod._print_mcp_blocked(_node_sites(old, old))
        out = capsys.readouterr().out
        assert "MCP will not start" in out
        assert "Node v22.12.0 here" in out and "22.19+" in out
        assert "setup' again" in out


class TestAfterUpdateFromTheEnvironment:
    """The menu bar's Finish Update runs `quern setup` in a Terminal: it says
    so with QUERN_SETUP_AFTER_UPDATE=1, and only "1" counts."""

    def _read(self, monkeypatch, value):
        from server.lifecycle import setup as setup_mod

        seen = {}

        def stop(*a, **k):
            seen["after_update"] = setup_mod_after["value"]
            raise SystemExit(0)

        setup_mod_after = {"value": None}
        real = setup_mod._node_severity

        def spy(result, blocked, *, after_update):
            setup_mod_after["value"] = after_update
            return real(result, blocked, after_update=after_update)

        if value is None:
            monkeypatch.delenv(setup_mod.AFTER_UPDATE_ENV, raising=False)
        else:
            monkeypatch.setenv(setup_mod.AFTER_UPDATE_ENV, value)
        from server.lifecycle import node_env

        _stub_the_checks_before_the_venv(monkeypatch)
        old = (node_env.TOO_OLD, "v22.12.0")
        monkeypatch.setattr(setup_mod, "_probe_node_sites", lambda: _node_sites(old, old))
        monkeypatch.setattr(setup_mod, "_node_severity", spy)
        # Stop straight after the Node check, before anything asks the machine.
        monkeypatch.setattr(setup_mod, "_fix_developer_dir_for_setup", stop)
        with pytest.raises(SystemExit):
            setup_mod.run_setup()
        return setup_mod_after["value"]

    @pytest.mark.parametrize("value, expected", [
        ("1", True), (None, False), ("", False), ("0", False), ("yes", False),
    ])
    def test_only_one_means_after_an_update(self, monkeypatch, value, expected):
        assert self._read(monkeypatch, value) is expected


class TestCouldNotTellIsNotBlocked:
    """#506's error needs evidence: a place that could not tell may hold the
    node a client will use, so setup must not say none does (beta.3 cut)."""

    def test_an_unknown_place_is_not_evidence_of_no_node(self):
        from server.lifecycle import node_env
        from server.lifecycle.setup import mcp_cannot_start

        assert mcp_cannot_start(_node_sites(
            (node_env.UNKNOWN, None), (node_env.UNKNOWN, None), (node_env.MISSING, None),
        )) is False

    def test_a_too_old_node_with_nothing_unknown_is_still_blocked(self):
        from server.lifecycle import node_env
        from server.lifecycle.setup import mcp_cannot_start

        old = (node_env.TOO_OLD, "v22.12.0")
        assert mcp_cannot_start(_node_sites(old, old, (node_env.MISSING, None))) is True


class TestTheNewNodeRunsOnceBeforeTheProbe:
    BREW = "/opt/homebrew/bin/node"

    def _warm(self, *, which, exists, run=None):
        from server.lifecycle import setup as setup_mod

        seen = []
        setup_mod._first_run_of_new_node(
            run=run or (lambda argv, **kw: seen.append((argv, kw))),
            which=lambda name: which, exists=lambda p: p in exists,
        )
        return seen

    def test_it_runs_unhurried(self):
        (argv, kw), = self._warm(which=self.BREW, exists={self.BREW})
        assert argv == [self.BREW, "--version"]
        assert kw["timeout"] >= 60, "no longer than the probe's own timeout is no help"

    def test_homebrews_node_is_warmed_when_this_path_does_not_have_it(self):
        """Setup launched from an app has no Homebrew on PATH, but the probe
        still reads Homebrew's node through the Quern app's directories: that
        is the binary whose first run must happen here (#518 review)."""
        seen = self._warm(which=None, exists={self.BREW})
        assert [argv[0] for argv, _ in seen] == [self.BREW]

    def test_a_different_node_on_path_does_not_stand_in_for_homebrews(self):
        seen = self._warm(which="/Users/u/.nvm/versions/node/v22.22.0/bin/node",
                          exists={self.BREW})
        assert {argv[0] for argv, _ in seen} == {
            "/Users/u/.nvm/versions/node/v22.22.0/bin/node", self.BREW}

    def test_a_slow_or_failing_first_run_does_not_raise(self):
        import subprocess

        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])

        self._warm(which=self.BREW, exists={self.BREW}, run=slow)   # no exception


# ── A Mac without Xcode (#664 phase 5) ─────────────────────────────────────


class TestCommandLineToolsOnly:
    def _xcode_select(self, path, rc=0):
        return patch("server.lifecycle.setup._run",
                     return_value=(rc, path + "\n", ""))

    def test_the_command_line_tools_and_no_xcode(self, monkeypatch, tmp_path):
        from server.lifecycle import setup

        monkeypatch.setattr(setup, "APPLICATIONS", tmp_path)
        with self._xcode_select("/Library/Developer/CommandLineTools"):
            assert setup._command_line_tools_only() is True

    def test_an_xcode_in_applications_is_not_that(self, monkeypatch, tmp_path):
        """xcode-select merely pointed elsewhere: _diagnose_developer_dir's fix."""
        from server.lifecycle import setup

        (tmp_path / "Xcode.app" / "Contents" / "Developer").mkdir(parents=True)
        monkeypatch.setattr(setup, "APPLICATIONS", tmp_path)
        with self._xcode_select("/Library/Developer/CommandLineTools"):
            assert setup._command_line_tools_only() is False

    def test_a_full_xcode_selected_is_not_that(self, monkeypatch, tmp_path):
        from server.lifecycle import setup

        monkeypatch.setattr(setup, "APPLICATIONS", tmp_path)
        with self._xcode_select("/Applications/Xcode.app/Contents/Developer"):
            assert setup._command_line_tools_only() is False

    def test_the_check_skips_simulators_rather_than_failing(self):
        """It was an ERROR, and on such a Mac setup reported missing
        dependencies while an iPhone needs none of Xcode's."""
        with (
            _patch_which({"xcrun": "/usr/bin/xcrun"}),
            patch("server.lifecycle.setup.xcode_available", return_value=True),
            _patch_run(_mock_run(stdout="", returncode=1)),
            patch("server.lifecycle.setup._command_line_tools_only", return_value=True),
        ):
            result = check_xcode_cli_tools()
        assert result.status == CheckStatus.SKIPPED
        assert "simulators need Xcode" in result.message
        assert "iOS 27" in result.detail


class TestSetupIos:
    """The iPhone tools are set up whether or not Xcode is there."""

    def _stub(self, monkeypatch, xcode_status):
        from server.lifecycle import setup

        calls = []

        def result(name, status=CheckStatus.OK):
            def check(*a, **k):
                calls.append(name)
                return CheckResult(name=name, status=status, message="")
            return check
        monkeypatch.setattr(setup, "_fix_developer_dir_for_setup", lambda: None)
        monkeypatch.setattr(setup, "check_xcode_cli_tools",
                            result("Xcode CLI Tools", xcode_status))
        for name in ("check_libimobiledevice", "check_ideviceinstaller",
                     "check_pymobiledevice3", "check_tunneld", "check_iphones",
                     "check_idb"):
            monkeypatch.setattr(setup, name, result(name))
        monkeypatch.setattr(setup, "_setup_idb_companion",
                            lambda **k: calls.append("idb_companion") or CheckResult(
                                name="idb_companion", status=CheckStatus.OK, message=""))
        monkeypatch.setattr(setup, "_sim_bridge_supported", lambda: True)
        return setup, calls

    def test_without_xcode_the_phone_tools_are_still_set_up(self, monkeypatch, capsys):
        setup, calls = self._stub(monkeypatch, CheckStatus.SKIPPED)
        report = setup.SetupReport()

        ios = setup._setup_ios(report)

        assert ios.simulators is False and ios.pmd3.status == CheckStatus.OK
        assert ios.tunneld.status == CheckStatus.OK
        assert {"check_libimobiledevice", "check_ideviceinstaller", "check_pymobiledevice3",
                "check_tunneld", "check_iphones"} <= set(calls)
        assert "idb_companion" not in calls
        assert not report.has_errors

    def test_with_xcode_both_are(self, monkeypatch, capsys):
        setup, calls = self._stub(monkeypatch, CheckStatus.OK)
        assert setup._setup_ios(setup.SetupReport()).simulators is True
        assert "idb_companion" in calls and "check_iphones" in calls

    def test_sim_bridge_mac_reports_nothing_about_idb(self, monkeypatch, capsys):
        """Setup does not install idb where sim-bridge runs, so it says nothing
        about it: no "Not required" lines for tools it is not installing."""
        setup, _ = self._stub(monkeypatch, CheckStatus.OK)
        monkeypatch.setattr(setup, "_setup_idb_companion", lambda **k: CheckResult(
            name="idb_companion", status=CheckStatus.SKIPPED, message="Not required"))
        report = setup.SetupReport()
        setup._setup_ios(report)
        assert not [r for r in report.results if r.name.startswith("idb")]
        assert "idb" not in capsys.readouterr().out.lower()

    def test_sim_bridge_mac_still_reports_an_outdated_companion(self, monkeypatch, capsys):
        """An old idb_companion is still the fallback; its update offer stays."""
        setup, _ = self._stub(monkeypatch, CheckStatus.OK)
        offer = CheckResult(name="idb_companion", status=CheckStatus.WARNING,
                            message="Update failed; the installed build does not work with Xcode 27")
        monkeypatch.setattr(setup, "_setup_idb_companion", lambda **k: offer)
        report = setup.SetupReport()
        setup._setup_ios(report)
        assert offer in report.results


class TestCheckIphones:
    def _phones(self, monkeypatch, *, found, states, mount=None, answer=True):
        from server.device.ios import phone_readiness as r
        from server.lifecycle import setup

        monkeypatch.setattr(r, "phones", _async(found))
        monkeypatch.setattr(r, "readiness", _async_by_udid(states))
        self.mounted, self.revealed = [], []

        async def mount_image(udid, version):
            if mount:
                raise mount
            self.mounted.append((udid, version))
        monkeypatch.setattr(r, "mount_image", mount_image)

        async def reveal(udid):
            self.revealed.append(udid)
        monkeypatch.setattr(r, "reveal_developer_mode", reveal)
        monkeypatch.setattr(setup, "_prompt_yn", lambda *a, **k: answer)
        return setup

    def test_no_phone_is_not_a_problem(self, monkeypatch, capsys):
        setup = self._phones(monkeypatch, found=[], states={})
        result = setup.check_iphones()
        assert result.status == CheckStatus.SKIPPED and "doctor" in result.detail

    def test_a_ready_phone(self, monkeypatch, capsys):
        from server.device.ios.phone_readiness import Readiness

        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")], states={
            "P1": Readiness("P1", "iPhone 11", "27.2.1", developer_mode=True,
                            image_mounted=True, errors=[])})
        result = setup.check_iphones()
        assert result.status == CheckStatus.OK and "iPhone 11" in result.message

    def test_a_missing_image_is_mounted_when_asked(self, monkeypatch, capsys):
        from server.device.ios.phone_readiness import Readiness

        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")], states={
            "P1": Readiness("P1", "iPhone 11", "27.2.1", developer_mode=True,
                            image_mounted=False, errors=[])})
        result = setup.check_iphones()
        assert self.mounted == [("P1", "27.2.1")]
        assert result.status == CheckStatus.OK
        assert "GitHub" in capsys.readouterr().out          # where it comes from, said

    def test_declined_or_failed_mounts_are_left_to_doctor(self, monkeypatch, capsys):
        from server.device.ios.phone_readiness import Readiness

        state = {"P1": Readiness("P1", "iPhone 11", "27.2.1", developer_mode=True,
                                 image_mounted=False, errors=[])}
        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")],
                             states=state, answer=False)
        result = setup.check_iphones()
        assert self.mounted == [] and result.status == CheckStatus.WARNING
        assert "doctor --fix" in result.detail

        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")],
                             states=state, mount=OSError("no tunnel"))
        result = setup.check_iphones()
        assert "did not mount (no tunnel)" in result.detail

    def test_developer_mode_off_is_explained_and_its_switch_shown(self, monkeypatch, capsys):
        from server.device.ios.phone_readiness import Readiness

        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")], states={
            "P1": Readiness("P1", "iPhone 11", "27.2.1", developer_mode=False,
                            image_mounted=True, errors=[])})
        result = setup.check_iphones()
        assert self.revealed == ["P1"]
        assert result.status == CheckStatus.WARNING
        assert "Privacy & Security > Developer Mode" in result.detail

    def test_an_untrusted_mac_says_how_to_trust_it(self, monkeypatch, capsys):
        """An unpaired phone answers with its version (CodeRabbit on #711)."""
        from server.device.ios.phone_readiness import TRUST, Readiness

        setup = self._phones(monkeypatch, found=[("P1", "iPhone 11", "27.2.1")], states={
            "P1": Readiness("P1", "iPhone 11", "27.2.1", paired=False,
                            errors=[f"it does not trust this Mac yet: {TRUST}"])})
        result = setup.check_iphones()
        assert result.status == CheckStatus.WARNING and "tap Trust" in result.detail
        assert self.mounted == [] and self.revealed == []


def _async(value):
    async def f(*a, **k):
        return value
    return f


def _async_by_udid(states):
    async def f(udid):
        return states[udid]
    return f



class TestPlatformMatrix:
    """What quern can drive, from what setup found."""

    def _ios(self, *, xcode, pmd3=CheckStatus.OK, tunneld=CheckStatus.OK):
        from server.lifecycle.setup import IosFacts

        return IosFacts(xcode, CheckResult(name="pymobiledevice3", status=pmd3, message=""),
                        CheckResult(name="tunneld", status=tunneld, message=""))

    def _rows(self, ios, adb=None, emulator=None, avds=None):
        from server.lifecycle.setup import platform_matrix

        return {name: (status, how) for name, status, how in
                platform_matrix(ios, adb, emulator, avds)}

    def test_command_line_tools_only_and_no_android(self):
        rows = self._rows(self._ios(xcode=False))
        assert rows["iOS simulators"][0] == CheckStatus.SKIPPED
        assert rows["iPhones, iOS 27+"][0] == CheckStatus.OK
        assert "no Xcode" in rows["iPhones, iOS 27+"][1]
        assert rows["iPhones before iOS 27"][0] == CheckStatus.SKIPPED
        assert rows["Android emulators"][0] == CheckStatus.SKIPPED
        assert rows["Android devices"][0] == CheckStatus.SKIPPED

    def test_xcode_and_android_studio_with_a_virtual_device(self):
        rows = self._rows(self._ios(xcode=True), adb="/sdk/adb",
                          emulator="/sdk/emulator", avds=["Pixel_7"])
        assert all(status == CheckStatus.OK for status, _ in rows.values())
        assert "setup_wda" in rows["iPhones before iOS 27"][1]
        assert rows["Android emulators"][1] == "1 virtual device"

    def test_one_step_left_is_named(self):
        rows = self._rows(self._ios(xcode=True, tunneld=CheckStatus.WARNING),
                          adb="/sdk/adb", emulator="/sdk/emulator", avds=[])
        assert rows["iPhones, iOS 27+"] == (
            CheckStatus.WARNING, rows["iPhones, iOS 27+"][1])
        assert "tunneld install" in rows["iPhones, iOS 27+"][1]
        assert rows["iPhones before iOS 27"][0] == CheckStatus.WARNING
        assert rows["Android emulators"][0] == CheckStatus.WARNING
        assert "Device Manager" in rows["Android emulators"][1]

    def test_avds_that_could_not_be_listed_are_not_none(self):
        rows = self._rows(self._ios(xcode=False), adb="/sdk/adb", emulator="/sdk/emulator",
                          avds=None)
        assert rows["Android emulators"][0] == CheckStatus.WARNING
        assert "could not list" in rows["Android emulators"][1]

    def test_no_pymobiledevice3_no_iphones(self):
        rows = self._rows(self._ios(xcode=False, pmd3=CheckStatus.WARNING,
                                    tunneld=CheckStatus.WARNING))
        assert rows["iPhones, iOS 27+"][0] == CheckStatus.SKIPPED
        assert "pipx install pymobiledevice3" in rows["iPhones, iOS 27+"][1]

    def test_android_studio_s_sdk_counts_off_path(self, monkeypatch, tmp_path):
        """Android Studio puts adb and the emulator in its SDK, which is not
        on PATH; quern's backend finds them there, so the report must too."""
        from server.lifecycle import setup

        sdk = tmp_path / "sdk"
        for sub, name in (("platform-tools", "adb"), ("emulator", "emulator")):
            (sdk / sub).mkdir(parents=True)
            (sdk / sub / name).write_text("")
        monkeypatch.setenv("ANDROID_HOME", str(sdk))
        monkeypatch.setattr("server.device.android.adb.shutil.which", lambda name: None)
        monkeypatch.setattr(setup, "_run", lambda cmd, **k: (0, "Pixel_7\nPixel_6\n", ""))

        adb, emulator, avds = setup._android_facts()
        assert adb == str(sdk / "platform-tools" / "adb")
        assert avds == ["Pixel_7", "Pixel_6"]


class TestToolSitesLeaveOutUnneededIdb:
    """The end-of-setup tool list says "not found" for a missing tool; for idb
    on a Mac where sim-bridge runs, that reads as missing what is not needed."""

    @staticmethod
    def _sites():
        base = {"role": "cli", "version": None, "source": "", "volatile_path": False}
        return [dict(base, name="idb", available=False), dict(base, name="adb", available=False)]

    def _report(self, monkeypatch, sim_bridge: bool):
        from server.lifecycle import setup

        monkeypatch.setattr(setup, "_collect_sites_sync", self._sites)
        monkeypatch.setattr(setup, "_report_drift", lambda sites: [])
        monkeypatch.setattr(setup, "_sim_bridge_supported", lambda: sim_bridge)
        return [r.name for r in setup.report_tool_sites()]

    def test_missing_idb_is_not_listed_where_sim_bridge_runs(self, monkeypatch):
        assert self._report(monkeypatch, sim_bridge=True) == ["adb (cli)"]

    def test_missing_idb_is_listed_where_idb_is_the_backend(self, monkeypatch):
        assert self._report(monkeypatch, sim_bridge=False) == ["idb (cli)", "adb (cli)"]
