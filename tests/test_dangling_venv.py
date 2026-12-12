"""A venv whose Python was removed by a package manager (#555).

The venv's `python` is a symlink to the interpreter it was built from. When
Homebrew removes that interpreter, the installed `quern` wrapper used to exec
the dangling link and die before any Python ran, so `quern doctor` and
`quern setup` -- the diagnosis and the repair -- were the commands that could
not run. These pin the three parts of the fix: the wrapper falls back and says
why, the bootstrap explains a missing dependency instead of a traceback, and
setup warns about a Python `brew autoremove` may delete.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import server.__main__ as bootstrap
from server.lifecycle import setup
from server.lifecycle.setup import CheckStatus

BASH = "/bin/bash"


def _stub(path: Path, body: str, version: tuple[int, int] = (3, 13),
          base: str = "$0") -> Path:
    """A fake interpreter: answers the wrapper's probe, else runs `body`.

    The probe fails for a version too old, and otherwise prints the base
    interpreter, which is the stub itself unless `base` says it is in a venv.
    """
    probe = "exit 1" if version < setup.PYTHON_MIN else f'echo "{base}"; exit 0'
    path.write_text(f'#!/bin/sh\nif [ "$1" = "-c" ]; then {probe}; fi\n{body}\n')
    path.chmod(0o755)
    return path


@pytest.fixture
def install(tmp_path):
    """A project root with a venv dir, a wrapper for it, and an empty PATH dir."""
    root = tmp_path / "quern"
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = tmp_path / "quern-wrapper"
    return root, venv_bin, bindir, wrapper


def _write_wrapper(root: Path, wrapper: Path) -> None:
    wrapper.write_text(setup._wrapper_script(root, root / ".venv" / "bin" / "python"))
    wrapper.chmod(0o755)


def _run_isolated(wrapper: Path, bindir: Path, *args: str) -> subprocess.CompletedProcess:
    """Run with only `bindir` on PATH, plus the three tools the wrapper needs.

    For tests where a host Python in /usr/bin would change which one is picked.
    """
    for tool in ("dirname", "readlink", "env"):
        src = next(Path(d, tool) for d in ("/usr/bin", "/bin") if Path(d, tool).exists())
        (bindir / tool).symlink_to(src)
    return subprocess.run([BASH, str(wrapper), *args],
                          env={"PATH": str(bindir), "HOME": str(bindir.parent)},
                          capture_output=True, text=True, timeout=30)


def _run(wrapper: Path, bindir: Path, *args: str) -> subprocess.CompletedProcess:
    # /bin and /usr/bin for dirname, readlink and env; bindir for the stubs.
    # Neither of the system dirs holds a python3.11+ on a Mac, and the test
    # asserts on which stub ran, so a stray system python3 would show.
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(bindir.parent)}
    return subprocess.run([BASH, str(wrapper), *args], env=env,
                          capture_output=True, text=True, timeout=30)


class TestTheWrapper:
    def test_a_working_venv_python_is_run_as_before(self, install):
        root, venv_bin, bindir, wrapper = install
        _stub(venv_bin / "python", 'echo "venv $*"')
        _write_wrapper(root, wrapper)

        out = _run(wrapper, bindir, "status")

        assert out.returncode == 0
        assert out.stdout.strip() == "venv -m server status"
        assert out.stderr == ""

    def test_a_dangling_venv_python_falls_back_and_names_what_is_missing(self, install, tmp_path):
        root, venv_bin, bindir, wrapper = install
        gone = tmp_path / "gone" / "opt" / "python@3.13" / "bin" / "python3.13"
        # Two hops, as in a real venv: python -> python3.13 -> the interpreter.
        (venv_bin / "python3.13").symlink_to(gone)
        (venv_bin / "python").symlink_to("python3.13")
        newest = setup._supported_versions()[0]
        _stub(bindir / f"python{newest}", 'echo "fallback PYTHONPATH=$PYTHONPATH $*"')
        _write_wrapper(root, wrapper)

        out = _run(wrapper, bindir, "setup", "--yes")

        assert out.returncode == 0
        assert out.stdout.strip() == f"fallback PYTHONPATH={root} -P -m server setup --yes"
        assert str(gone) in out.stderr, "the target is what is missing, not the link"
        assert "quern setup" in out.stderr

    def test_the_fallback_prefers_a_supported_python_over_python3(self, install, tmp_path):
        root, venv_bin, bindir, wrapper = install
        (venv_bin / "python").symlink_to(tmp_path / "nowhere" / "python3")
        oldest = setup._supported_versions()[-1]
        _stub(bindir / "python3", 'echo "python3"')
        _stub(bindir / f"python{oldest}", f'echo "python{oldest}"')
        _write_wrapper(root, wrapper)

        out = _run_isolated(wrapper, bindir, "doctor")

        # A bare python3 can be macOS's 3.9, which has no -P.
        assert out.stdout.strip() == f"python{oldest}"

    def test_a_python_from_another_venv_runs_as_its_base_interpreter(self, install, tmp_path):
        # An active venv's python3.X would make the bootstrap believe it is in
        # quern's venv, and setup would skip the rebuild.
        root, venv_bin, bindir, wrapper = install
        (venv_bin / "python").symlink_to(tmp_path / "nowhere" / "python3")
        oldest = setup._supported_versions()[-1]
        base = _stub(tmp_path / "base-python", 'echo "base $*"')
        _stub(bindir / f"python{oldest}", 'echo "venv python ran"', base=str(base))
        _write_wrapper(root, wrapper)

        out = _run_isolated(wrapper, bindir, "setup")

        assert "venv python ran" not in out.stdout
        assert out.stdout.strip() == "base -P -m server setup"

    def test_the_probe_rejects_an_old_python_and_names_the_base_of_a_new_one(self, install):
        # The stubs answer the probe without running it; this runs its Python.
        root, _, _, wrapper = install
        _write_wrapper(root, wrapper)
        lines = [ln for ln in wrapper.read_text().splitlines() if ln.startswith("probe=")]
        probe = subprocess.run([BASH, "-c", "\n".join(lines) + '\nprintf %s "$probe"'],
                               capture_output=True, text=True, timeout=30).stdout
        assert probe

        new = subprocess.run([sys.executable, "-c", probe],
                             capture_output=True, text=True, timeout=30)
        assert new.returncode == 0
        assert new.stdout.strip() == (sys._base_executable or sys.executable)

        old = subprocess.run([sys.executable, "-c", "import sys; sys.version_info = (3, 9, 0)\n"
                              + probe], capture_output=True, text=True, timeout=30)
        assert old.returncode == 1
        assert old.stdout == ""

    def test_shell_characters_in_the_install_path_are_text(self, tmp_path):
        root = tmp_path / 'q$HOME`touch pwned`"x'
        venv_bin = root / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        wrapper = tmp_path / "quern-wrapper"
        _stub(venv_bin / "python", 'echo "venv $*"')
        _write_wrapper(root, wrapper)

        out = _run(wrapper, bindir, "status")
        assert out.stdout.strip() == "venv -m server status"

        # And the fallback hands the bootstrap the path as written.
        (venv_bin / "python").unlink()
        (venv_bin / "python").symlink_to(tmp_path / "nowhere" / "python3")
        oldest = setup._supported_versions()[-1]
        _stub(bindir / f"python{oldest}", 'echo "$PYTHONPATH"')
        out = _run_isolated(wrapper, bindir, "status")
        assert out.stdout.strip() == str(root)
        assert not list(tmp_path.rglob("pwned"))

    @pytest.mark.parametrize("name", ["quern", "my quern", "it's quern"])
    def test_the_recovery_command_can_be_pasted(self, tmp_path, name):
        root = tmp_path / name
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python").symlink_to(tmp_path / "nowhere")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        wrapper = tmp_path / "quern-wrapper"
        _write_wrapper(root, wrapper)

        out = _run_isolated(wrapper, bindir, "status")

        line = out.stderr.splitlines()[-1].strip()
        assert shlex.split(line) == [f"{root}/quern", "setup"]

    def test_with_no_python_at_all_it_says_how_to_recover(self, install, tmp_path):
        root, venv_bin, bindir, wrapper = install
        (venv_bin / "python").symlink_to(tmp_path / "nowhere" / "python3")
        _write_wrapper(root, wrapper)
        if any(Path(d, "python3").exists() for d in ("/usr/bin", "/bin")):
            # Every Mac has /usr/bin/python3 (a shim), so the last candidate
            # is found there; drop the system dirs and give the wrapper the
            # few tools it needs by path instead.
            for tool in ("dirname", "readlink", "env"):
                src = next(Path(d, tool) for d in ("/usr/bin", "/bin") if Path(d, tool).exists())
                (bindir / tool).symlink_to(src)
            env = {"PATH": str(bindir), "HOME": str(tmp_path)}
            out = subprocess.run([BASH, str(wrapper), "status"], env=env,
                                 capture_output=True, text=True, timeout=30)
        else:
            out = _run(wrapper, bindir, "status")

        assert out.returncode == 1
        assert "found to fall back on" in out.stderr
        assert f"{root}/quern setup" in out.stderr

    def test_a_python3_too_old_for_the_bootstrap_is_passed_over(self, install, tmp_path):
        root, venv_bin, bindir, wrapper = install
        (venv_bin / "python").symlink_to(tmp_path / "nowhere" / "python3")
        _stub(bindir / "python3", 'echo "old python3 ran"', version=(3, 9))
        for tool in ("dirname", "readlink", "env"):
            src = next(Path(d, tool) for d in ("/usr/bin", "/bin") if Path(d, tool).exists())
            (bindir / tool).symlink_to(src)
        _write_wrapper(root, wrapper)

        out = subprocess.run([BASH, str(wrapper), "status"],
                             env={"PATH": str(bindir), "HOME": str(tmp_path)},
                             capture_output=True, text=True, timeout=30)

        assert "old python3 ran" not in out.stdout
        assert out.returncode == 1
        assert "found to fall back on" in out.stderr

    def test_it_keeps_the_lines_other_code_reads(self, install):
        root, _, _, _ = install
        text = setup._wrapper_script(root, root / ".venv" / "bin" / "python")
        lines = text.splitlines()
        # quern_cmd and uninstall recognise the header; the menu-bar app reads
        # the install root from "# Points to:" (InstallKind.swift).
        assert lines[1] == "# Quern wrapper — auto-generated by ./quern setup"
        assert lines[2] == f"# Points to: {root}"


class TestTheBootstrapSaysWhatIsWrong:
    @pytest.fixture
    def outside_a_venv(self, monkeypatch, tmp_path):
        monkeypatch.setattr(bootstrap.sys, "prefix", "/usr/local", raising=False)
        monkeypatch.setattr(bootstrap.sys, "base_prefix", "/usr/local", raising=False)
        monkeypatch.setattr(bootstrap, "_find_project_root", lambda: tmp_path)
        return tmp_path

    def _missing(self, monkeypatch, name: str) -> None:
        def boom():
            raise ModuleNotFoundError(f"No module named '{name}'", name=name)
        monkeypatch.setattr(bootstrap, "_main", boom)

    def test_a_missing_dependency_is_a_message_and_exit_1(
        self, monkeypatch, capsys, outside_a_venv,
    ):
        venv_bin = outside_a_venv / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        gone = outside_a_venv / "gone" / "python3.13"
        (venv_bin / "python").symlink_to(gone)
        self._missing(monkeypatch, "uvicorn")

        with pytest.raises(SystemExit) as exc:
            bootstrap.main()

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "'uvicorn'" in err
        assert os.path.realpath(gone) in err
        assert "quern setup" in err

    def test_with_no_venv_it_says_there_is_none(self, monkeypatch, capsys, outside_a_venv):
        self._missing(monkeypatch, "fastapi.routing")

        with pytest.raises(SystemExit):
            bootstrap.main()

        err = capsys.readouterr().err
        assert "'fastapi'" in err
        assert "There is no venv" in err

    def test_inside_a_venv_the_traceback_is_kept(self, monkeypatch):
        monkeypatch.setattr(bootstrap.sys, "prefix", "/x/.venv", raising=False)
        monkeypatch.setattr(bootstrap.sys, "base_prefix", "/usr/local", raising=False)
        self._missing(monkeypatch, "uvicorn")

        with pytest.raises(ModuleNotFoundError):
            bootstrap.main()

    def test_a_missing_quern_module_is_not_blamed_on_the_venv(self, monkeypatch, outside_a_venv):
        self._missing(monkeypatch, "server.nonexistent")

        with pytest.raises(ModuleNotFoundError):
            bootstrap.main()


def _brew_info(on_request, formula: str = "python@3.14") -> str:
    return json.dumps({"formulae": [
        {"name": formula, "installed": [{"installed_on_request": on_request}]}]})


class TestTheHomebrewCheck:
    @pytest.fixture
    def brew(self, monkeypatch):
        """A venv on Homebrew's python@3.14, with `brew` answering from `state`."""
        state = {"on_request": False, "info_rc": 0, "tab_rc": 0, "calls": []}

        def fake_run(cmd, timeout=None, **_):
            state["calls"].append(cmd)
            if cmd[:2] == ["brew", "info"]:
                return state["info_rc"], _brew_info(state["on_request"]), ""
            if cmd[:2] == ["brew", "tab"]:
                if state["tab_rc"] == 0:
                    state["on_request"] = True
                return state["tab_rc"], "", "tab failed" if state["tab_rc"] else ""
            raise AssertionError(f"unexpected command {cmd}")

        monkeypatch.setattr(setup, "_run", fake_run)
        monkeypatch.setattr(setup, "_which", lambda name: "/opt/homebrew/bin/brew")
        monkeypatch.setattr(setup.sys, "base_prefix",
                            "/opt/homebrew/Cellar/python@3.14/3.14.7/Frameworks/"
                            "Python.framework/Versions/3.14", raising=False)
        return state

    def test_the_formula_is_read_from_opt_or_cellar(self):
        assert setup._brew_formula_of("/opt/homebrew/opt/python@3.12/bin") == "python@3.12"
        assert setup._brew_formula_of(
            "/opt/homebrew/Cellar/python@3.14/3.14.7/Frameworks") == "python@3.14"
        assert setup._brew_formula_of("/Library/Frameworks/Python.framework/Versions/3.12") is None

    def test_a_python_installed_on_request_is_ok(self, brew):
        brew["on_request"] = True
        result = setup.check_venv_python_kept()
        assert result.status is CheckStatus.OK
        assert not any(c[:2] == ["brew", "tab"] for c in brew["calls"])

    def test_a_dependency_only_python_is_marked_when_the_user_agrees(self, brew, monkeypatch):
        monkeypatch.setattr(setup, "_prompt_yn", lambda *a, **k: True)
        result = setup.check_venv_python_kept()
        assert ["brew", "tab", "--installed-on-request", "python@3.14"] in brew["calls"]
        assert result.status is CheckStatus.OK
        assert "now marked" in result.message

    def test_declining_leaves_a_warning_with_the_command(self, brew, monkeypatch):
        monkeypatch.setattr(setup, "_prompt_yn", lambda *a, **k: False)
        result = setup.check_venv_python_kept()
        assert result.status is CheckStatus.WARNING
        assert "brew tab --installed-on-request python@3.14" in result.detail
        assert not any(c[:2] == ["brew", "tab"] for c in brew["calls"])

    def test_a_failed_mark_is_not_reported_as_done(self, brew, monkeypatch):
        brew["tab_rc"] = 1
        monkeypatch.setattr(setup, "_prompt_yn", lambda *a, **k: True)
        result = setup.check_venv_python_kept()
        assert result.status is CheckStatus.WARNING
        assert "Could not mark" in result.message

    def test_could_not_ask_is_not_ok(self, brew):
        brew["info_rc"] = 1
        result = setup.check_venv_python_kept()
        assert result.status is CheckStatus.WARNING
        assert "could not ask" in result.message

    def test_the_named_formula_is_read_not_the_first_listed(self, monkeypatch):
        # `brew info --installed <f>` ignores <f> and lists everything; `git`,
        # kept on request, sorted first and passed for the Python.
        calls = []

        def fake_run(cmd, timeout=None, **_):
            calls.append(cmd)
            return 0, json.dumps({"formulae": [
                {"name": "git", "installed": [{"installed_on_request": True}]},
                {"name": "python@3.14", "installed": [{"installed_on_request": False}]},
            ]}), ""

        monkeypatch.setattr(setup, "_run", fake_run)
        assert setup._installed_on_request("python@3.14") is False
        assert "--installed" not in calls[0]
        assert setup._installed_on_request("python@3.13") is None

    def test_with_several_kegs_the_linked_one_is_read(self, monkeypatch):
        # `brew tab` marks the linked keg; the list starts at the oldest.
        kegs = [{"version": "3.14.6", "installed_on_request": False},
                {"version": "3.14.7", "installed_on_request": True}]
        info = {"name": "python@3.14", "installed": kegs, "linked_keg": "3.14.7"}
        monkeypatch.setattr(setup, "_run",
                            lambda *a, **k: (0, json.dumps({"formulae": [info]}), ""))
        assert setup._installed_on_request("python@3.14") is True
        info["linked_keg"] = None
        assert setup._installed_on_request("python@3.14") is None

    def test_a_missing_quern_venv_is_not_replaced_by_the_running_python(
            self, brew, tmp_path):
        assert setup.check_venv_python_kept(tmp_path / ".venv" / "bin" / "python") is None
        assert brew["calls"] == []

    def test_yes_does_not_answer_the_mark(self, brew, monkeypatch):
        # It outlasts setup and changes what autoremove keeps: -y is not consent.
        monkeypatch.setattr(setup, "_ASSUME_YES", True)
        monkeypatch.setattr(setup, "_UNASKED", [])
        result = setup.check_venv_python_kept()
        assert result.status is CheckStatus.WARNING
        assert not any(c[:2] == ["brew", "tab"] for c in brew["calls"])

    def test_querns_own_venv_is_checked_not_the_running_one(self, brew, tmp_path):
        # Setup can run from some other venv; its base says nothing of quern's.
        target = tmp_path / "opt" / "python@3.12" / "bin" / "python3.12"
        target.parent.mkdir(parents=True)
        target.write_text("")
        venv_python = tmp_path / ".venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.symlink_to(target)
        brew["on_request"] = True

        setup.check_venv_python_kept(venv_python)

        assert brew["calls"][0][-1] == "python@3.12"

    def test_a_venv_not_on_homebrew_python_says_nothing(self, monkeypatch):
        monkeypatch.setattr(setup.sys, "base_prefix", "/usr/local/python3.12", raising=False)
        monkeypatch.setattr(setup, "_run", lambda *a, **k: pytest.fail("asked brew"))
        assert setup.check_venv_python_kept() is None


def test_the_bootstrap_entry_point_is_still_main():
    # pyproject's console script names server.__main__:main.
    assert callable(bootstrap.main) and bootstrap.main is not bootstrap._main
    assert "server.__main__:main" in Path(sys.modules["server"].__file__).parent.parent.joinpath(
        "pyproject.toml").read_text()


def test_setup_runs_the_homebrew_check_once_it_is_inside_the_venv(monkeypatch, tmp_path):
    """The check is worth nothing unless run_setup calls it."""
    from tests.test_setup import _stub_the_checks_before_the_venv

    _stub_the_checks_before_the_venv(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("")
    venv = tmp_path / ".venv"
    venv.mkdir()
    monkeypatch.setattr(setup, "_find_project_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(setup.sys, "prefix", str(venv), raising=False)
    monkeypatch.setattr(setup.sys, "base_prefix", "/opt/homebrew/opt/python@3.14", raising=False)
    monkeypatch.setattr(setup, "_venv_is_usable", lambda *a, **k: True)

    class Reached(Exception):
        pass

    def reached(venv_python=None):
        assert venv_python == tmp_path / ".venv" / "bin" / "python"
        raise Reached

    monkeypatch.setattr(setup, "check_venv_python_kept", reached)

    with pytest.raises(Reached):
        setup.run_setup()
