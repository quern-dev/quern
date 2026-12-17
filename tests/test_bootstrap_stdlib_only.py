"""Setup's bootstrap path must import only the standard library (#550).

`quern setup` on a fresh install, and install.sh's first run, execute in the
base interpreter, before quern's venv exists. Anything that path imports --
at module level, or lazily inside a function it calls -- must come from the
standard library, or every first install dies with ModuleNotFoundError.

It has happened twice: #455, and #546, where `security_pins` imported
`packaging` at module level and `create_venv` imports `security_pins`. Unit
tests, review and a live test of `create_venv` all missed that one, because
each ran in quern's venv, where `packaging` is installed. The guard in
`test_security_pins.py` blocks `packaging` for one module; this one covers the
next module someone adds to the path.

So the path is *run*, not scanned, in a child interpreter that can import only
the stdlib and `server.*`: `python -m server setup -y` from `_main`, through
`_maybe_reexec_in_venv`, `run_setup`'s checks and `create_venv` (with fake
`python -m venv` and `pip`, so its lazy imports execute), to the point where
setup re-execs into the new venv. Everything after that runs inside the venv
and may use third-party packages.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs in the child. Placeholders are filled with repr()s below.
CHILD = textwrap.dedent('''
    import importlib.abc
    import sys

    sys.path.insert(0, ROOT)
    ALLOWED = set(sys.stdlib_module_names) | {"server", "__main__"}

    class StdlibOnly(importlib.abc.MetaPathFinder):
        """What a stock Python without quern's venv can import."""

        def find_spec(self, name, path=None, target=None):
            top = name.partition(".")[0]
            if top in ALLOWED:
                return None
            importer = sys._getframe(1)
            while importer and importer.f_globals.get("__name__", "").startswith(
                    ("importlib", "_frozen_importlib")):
                importer = importer.f_back
            where = importer.f_globals.get("__name__", "?") if importer else "?"
            raise ModuleNotFoundError(
                f"setup's bootstrap imported third-party {name!r} (from {where}); "
                "it runs before the venv exists, where only the stdlib is there",
                name=name)

    sys.meta_path.insert(0, StdlibOnly())
    # Anything already imported was imported before the blocker: nothing
    # third-party may be among it either.
    leaked = sorted(m for m in sys.modules if m.partition(".")[0] not in ALLOWED)
    assert not leaked, f"third-party modules loaded before the test began: {leaked}"

    import server.__main__ as entry
    from server.lifecycle import setup

    def project():
        return PROJECT

    entry._find_project_root = project
    setup._find_project_root = project
    setup._find_best_python = lambda: FAKE_PYTHON

    def reexec(venv_path):
        print("REACHED_REEXEC", venv_path, flush=True)
        return 0

    setup._reexec_in_venv = reexec
    sys.argv = ["quern", "setup", "-y"]
    try:
        entry._main()
    except SystemExit as exc:
        print("EXIT", exc.code, flush=True)
''')

# `python -m venv <dir>` makes a venv with a pip that succeeds at everything;
# `--version` answers as a supported Python.
FAKE_PYTHON = textwrap.dedent('''\
    #!/bin/sh
    if [ "$1" = "--version" ]; then echo "Python 3.13.1"; exit 0; fi
    if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
        mkdir -p "$3/bin"
        printf '#!/bin/sh\\nexit 0\\n' > "$3/bin/pip"
        chmod +x "$3/bin/pip"
        printf '#!/bin/sh\\nexit 0\\n' > "$3/bin/python"
        chmod +x "$3/bin/python"
        exit 0
    fi
    exit 0
''')


def _base_python() -> str:
    """The interpreter the venv was made from: a stock Python, not the venv's."""
    return getattr(sys, "_base_executable", None) or sys.executable


def _run_bootstrap(tmp_path: Path) -> subprocess.CompletedProcess:
    project = tmp_path / "quern"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "quern"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_python = bin_dir / "python3.13"
    fake_python.write_text(FAKE_PYTHON)
    fake_python.chmod(0o755)
    brew = bin_dir / "brew"
    brew.write_text("#!/bin/sh\necho 'Homebrew 4.0.0'\n")
    brew.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()

    code = (f"ROOT = {str(ROOT)!r}\nPROJECT = __import__('pathlib').Path({str(project)!r})\n"
            f"FAKE_PYTHON = {str(fake_python)!r}\n" + CHILD)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "QUERN_STATE_DIR": str(tmp_path / "state"),
    }
    # -I: no user site, no PYTHONPATH, no cwd. -S: no site-packages at all,
    # so the child has the stdlib and nothing else, as a fresh install does.
    return subprocess.run(
        [_base_python(), "-I", "-S", "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
        stdin=subprocess.DEVNULL,
    )


def test_setup_reaches_the_venv_on_the_stdlib_alone(tmp_path):
    run = _run_bootstrap(tmp_path)
    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert "third-party" not in output, output
    # Positive evidence the path ran to its end: create_venv built the venv
    # and setup went to re-exec into it. A run that stopped early would pass
    # the checks above while covering nothing past the stop.
    assert f"REACHED_REEXEC {tmp_path / 'quern' / '.venv'}" in run.stdout, output
    assert (tmp_path / "quern" / ".venv" / "bin" / "pip").exists()
