"""Packages installed past a dependency's cap: CVE-2026-111497's Brotli 1.2.1."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from server.lifecycle import security_pins, setup
from server.lifecycle.setup import CheckStatus


def test_brotli_is_pinned_to_the_fixed_release():
    assert security_pins.requirements() == ["Brotli>=1.2.1"]


def _fake_pip(tmp_path, code):
    log = tmp_path / "args"
    pip = tmp_path / "pip"
    pip.write_text(f'#!/bin/sh\necho "$@" > "{log}"\necho "pip says no" >&2\nexit {code}\n')
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)
    return str(pip), log


def test_apply_installs_without_deps(tmp_path):
    pip, log = _fake_pip(tmp_path, 0)
    assert security_pins.apply(pip) is None
    assert log.read_text().split() == ["install", "--no-deps", "Brotli>=1.2.1"]


def test_apply_reports_pips_failure(tmp_path):
    pip, _ = _fake_pip(tmp_path, 1)
    assert security_pins.apply(pip) == "pip says no"


def test_apply_reports_a_pip_that_cannot_run(tmp_path):
    assert security_pins.apply(str(tmp_path / "no-such-pip"))


class TestApplyFailures:
    """Every way pip can fail is a message, never a crash on the start path."""

    def test_a_pip_that_is_not_executable(self, tmp_path):
        pip = tmp_path / "pip"
        pip.write_text("#!/bin/sh\nexit 0\n")      # no exec bit: PermissionError
        assert security_pins.apply(str(pip))

    def test_a_pip_that_hangs(self, tmp_path):
        pip = tmp_path / "pip"
        pip.write_text("#!/bin/sh\nsleep 5\n")
        pip.chmod(0o755)
        assert security_pins.apply(str(pip), timeout=1)

    def test_an_error_on_stdout_only_is_still_named(self, tmp_path):
        pip = tmp_path / "pip"
        pip.write_text("#!/bin/sh\necho 'no matching distribution'\nexit 1\n")
        pip.chmod(0o755)
        assert security_pins.apply(str(pip)) == "no matching distribution"


def _venv_with(tmp_path, *dists):
    site = tmp_path / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    for d in dists:
        (site / f"{d}.dist-info").mkdir()
    return tmp_path / ".venv"


class TestTheStartPathSeesIt:
    """The blocker the review found: `git pull` or a re-run install.sh keeps a
    venv whose stamp is current, so the start path skipped and the override
    never ran. An unfixed Brotli in the venv now reads as out of sync."""

    @pytest.mark.parametrize("dist, left", [
        ("brotli-1.2.0", True), ("Brotli-1.2.0", True), ("brotli-1.2.0rc1", True),
        ("brotli-1.2.1", False), ("brotli-1.10.0", False),
    ])
    def test_reads_the_venvs_own_metadata(self, tmp_path, dist, left):
        venv = _venv_with(tmp_path, "mitmproxy-12.3.0", dist)
        assert bool(security_pins.unfixed_in_venv(venv)) is left

    def test_a_venv_without_it_is_unfixed(self, tmp_path):
        """CodeRabbit, #546: a current stamp and no Brotli at all must not read
        as safe, or the start path never installs one."""
        venv = _venv_with(tmp_path, "mitmproxy-12.3.0")
        assert security_pins.unfixed_in_venv(venv) == [
            ("Brotli", None, "1.2.1", security_pins.OVERRIDES[0][2])]

    def test_a_directory_nobody_installed_into_has_nothing_to_report(self, tmp_path):
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        assert security_pins.unfixed_in_venv(tmp_path / ".venv") == []

    def test_any_stale_metadata_counts(self, tmp_path):
        """An interrupted upgrade can leave both; the older may describe the
        files installed (CodeRabbit, #547)."""
        venv = _venv_with(tmp_path, "brotli-1.2.1", "Brotli-1.2.0")
        assert security_pins.unfixed_in_venv(venv)[0][1] == "1.2.0"

    def test_a_current_stamp_with_an_unfixed_brotli_is_out_of_sync(self, tmp_path):
        from server.__main__ import DEPS_STAMP_NAME, python_deps_state

        venv = _venv_with(tmp_path, "brotli-1.2.0")
        (venv / "bin").mkdir()
        (venv / "bin" / "pip").write_text("")
        (tmp_path / "pyproject.toml").write_text("")
        (venv / DEPS_STAMP_NAME).touch()          # newer than pyproject.toml
        state = python_deps_state(tmp_path)
        assert state["in_sync"] is False and "Brotli 1.2.0" in state["reason"]


def test_doctor_names_an_unfixed_node(monkeypatch, capsys):
    from server.cli.doctor import _report_node
    from server.lifecycle import node_env

    site = node_env.NodeSite("this command", "x", node_env.OK, "/n/node", "v22.22.2")
    monkeypatch.setattr(node_env, "probe", lambda: [site])
    monkeypatch.setattr(node_env, "manager_of", lambda path: "fnm")
    _report_node()
    out = capsys.readouterr().out
    assert "security: Node 22.22.2 lacks the fix" in out and "fnm install 22" in out


class TestSetupChecksQuernsOwnVenv:
    """CodeRabbit, #546: setup run from another active venv does not re-exec,
    so the check must name quern's venv rather than read this interpreter."""

    def _venv(self, tmp_path, *dists):
        venv = _venv_with(tmp_path, *dists)
        (venv / "bin").mkdir()
        (venv / "bin" / "pip").write_text("")
        return venv

    def test_reports_the_hole_in_querns_venv(self, tmp_path):
        result = setup.check_security_pins(self._venv(tmp_path, "brotli-1.2.0"))
        assert result.status == CheckStatus.WARNING
        assert "Brotli 1.2.0" in result.message and "1.2.1+" in result.message
        assert "CVE-2026-111497" in result.detail and "doctor --fix" in result.detail

    def test_repairs_querns_venv_with_its_own_pip(self, tmp_path, monkeypatch):
        venv = self._venv(tmp_path, "brotli-1.2.0")
        used = []

        def apply(pip, **_k):
            used.append(pip)
            site = next(venv.glob("lib/python*/site-packages"))
            (site / "brotli-1.2.0.dist-info").rename(site / "brotli-1.2.1.dist-info")
        monkeypatch.setattr(security_pins, "apply", apply)
        result = setup.check_security_pins(venv, apply=True)
        assert result.status == CheckStatus.OK
        assert used == [str(venv / "bin" / "pip")]

    def test_a_failed_repair_is_said(self, tmp_path, monkeypatch):
        monkeypatch.setattr(security_pins, "apply", lambda pip, **k: "no network")
        result = setup.check_security_pins(self._venv(tmp_path, "brotli-1.2.0"), apply=True)
        assert result.status == CheckStatus.WARNING and "no network" in result.detail

    def test_ok_when_fixed(self, tmp_path):
        result = setup.check_security_pins(self._venv(tmp_path, "brotli-1.2.1"))
        assert result.status == CheckStatus.OK

    def test_no_venv_is_skipped_not_ok(self, tmp_path):
        """Could not check is not checked: SKIPPED, never OK."""
        assert setup.check_security_pins(None).status == CheckStatus.SKIPPED
        assert setup.check_security_pins(tmp_path / ".venv").status == CheckStatus.SKIPPED

    def test_setup_runs_the_check_on_querns_venv(self):
        import inspect
        source = inspect.getsource(setup.run_setup)
        assert 'check_security_pins(project_root / ".venv"' in source and "apply=True" in source


class TestStaleMetadataRepair:
    """CodeRabbit, #548: 1.2.0's metadata beside 1.2.1's left pip satisfied and
    the check unfixed, so `doctor --fix` could never clear it."""

    def _venv(self, tmp_path, *versions):
        site = tmp_path / ".venv" / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        for v in versions:
            (site / f"brotli-{v}.dist-info").mkdir()
        log = tmp_path / "pip.log"
        pip = tmp_path / ".venv" / "bin" / "pip"
        pip.parent.mkdir()
        # Like pip: installing (or reinstalling) Brotli writes 1.2.1's metadata.
        pip.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n'
                       f'mkdir -p "{site}/brotli-1.2.1.dist-info"\n')
        pip.chmod(0o755)
        return tmp_path / ".venv", str(pip), log, site

    def test_stale_beside_fixed_is_reinstalled_then_removed(self, tmp_path):
        venv, pip, log, site = self._venv(tmp_path, "1.2.0", "1.2.1")
        assert security_pins.apply(pip) is None
        calls = log.read_text().splitlines()
        assert calls[0].split() == ["install", "--no-deps", "Brotli>=1.2.1"]
        assert "--force-reinstall" in calls[1].split()
        assert sorted(p.name for p in site.iterdir()) == ["brotli-1.2.1.dist-info"]
        assert security_pins.unfixed_in_venv(venv) == []

    def test_a_clean_venv_is_installed_once(self, tmp_path):
        venv, pip, log, site = self._venv(tmp_path, "1.2.1")
        assert security_pins.apply(pip) is None
        assert len(log.read_text().splitlines()) == 1

    def test_metadata_is_never_removed_without_a_fixed_one_beside_it(self, tmp_path):
        """A pip that installed nothing leaves 1.2.0 alone: it is the only
        record of what is there."""
        venv, pip, log, site = self._venv(tmp_path, "1.2.0")
        Path(pip).write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
        assert security_pins.apply(pip) is None
        assert (site / "brotli-1.2.0.dist-info").is_dir()

    def test_a_failed_reinstall_is_reported_and_removes_nothing(self, tmp_path):
        venv, pip, log, site = self._venv(tmp_path, "1.2.0", "1.2.1")
        Path(pip).write_text(
            f'#!/bin/sh\necho "$@" >> "{log}"\n'
            'case "$*" in *force-reinstall*) echo "no network" >&2; exit 1;; esac\n')
        assert security_pins.apply(pip) == "no network"
        assert (site / "brotli-1.2.0.dist-info").is_dir()


class TestWithoutPackaging:
    """The 0.24.2 rehearsal: create_venv runs in the base interpreter, which
    has no `packaging`, and a module-level import of it failed every fresh
    install. Run in a subprocess with `packaging` blocked, as a stock Python."""

    def _run(self, code):
        import subprocess
        import sys
        from pathlib import Path as P
        root = P(__file__).resolve().parent.parent
        # -I: no user site, no PYTHONPATH -- so the tree goes on sys.path
        # first, ahead of the editable install, and packaging is blocked.
        prelude = (f"import sys; sys.path.insert(0, {str(root)!r}); "
                   "sys.modules['packaging'] = None; sys.modules['packaging.version'] = None\n")
        return subprocess.run([sys.executable, "-I", "-c", prelude + code],
                              cwd=root, capture_output=True, text=True, timeout=60)

    def test_the_module_imports_and_applies(self, tmp_path):
        pip = tmp_path / ".venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True)
        pip.write_text("#!/bin/sh\nexit 0\n")
        pip.chmod(0o755)
        run = self._run("import server.lifecycle.security_pins as s\n"
                        f"print(s.apply({str(pip)!r}))")
        assert run.returncode == 0, run.stderr
        assert run.stdout.strip() == "None"

    @pytest.mark.parametrize("installed, below", [
        ("1.2.0", True), ("1.2.1", False), ("1.2.10", False), ("1.10.0", False),
        ("1.2", True), ("1.2.1rc1", True), ("1.2.0+local", True), ("garbage", True),
    ])
    def test_the_fallback_comparison(self, installed, below):
        run = self._run("import server.lifecycle.security_pins as s\n"
                        f"print(s._below({installed!r}, '1.2.1'))")
        assert run.returncode == 0, run.stderr
        assert run.stdout.strip() == str(below)
