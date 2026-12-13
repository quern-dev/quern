"""Every patch a test makes on a server module must be able to reach code.

`patch("server.x.y.name")` and `monkeypatch.setattr(y, "name", ...)` replace
one binding: the attribute `name` on module `server.x.y`. Code sees the
replacement only if it looks that binding up at call time:

- by a bare `name` inside `server/x/y.py` itself;
- as `y.name` through the module object, from anywhere;
- through `from server.x.y import name` written inside a function body,
  which runs at call time.

A `from server.x.y import name` at the top of another module copies the
binding at import time, and later patches never reach that copy.

A patch nothing reads still succeeds, so the test passes while the real code
runs. That is how a refactor goes wrong without a sound: move a function to a
new module, re-export it from the old one so imports keep working, and every
test that patched the old path now patches an alias no one calls. Those tests
then exercise the real thing (brew, xcrun, the network) and stay green.

So this fails on a patch whose target no code can read.
"""

from __future__ import annotations

import ast
import importlib
import pathlib
import types
from collections import defaultdict

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
TESTS = ROOT / "tests"


def _module_name(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")


def _absolute(node: ast.ImportFrom, here: str, is_package: bool) -> str:
    """The module a `from ... import` names, with relative imports resolved."""
    if not node.level:
        return node.module or ""
    parts = here.split(".") if is_package else here.split(".")[:-1]
    parts = parts[: len(parts) - node.level + 1]
    return ".".join(parts + ([node.module] if node.module else []))


def _aliases(tree: ast.AST, here: str = "", is_package: bool = False) -> dict[str, str]:
    """Local name -> the dotted path it was imported as."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    top = a.name.split(".")[0]
                    out[top] = top
        elif isinstance(node, ast.ImportFrom):
            base = _absolute(node, here, is_package)
            for a in node.names:
                out[a.asname or a.name] = f"{base}.{a.name}"
    return out


def _readable() -> tuple[dict[str, set[str]], set[tuple[str, str]]]:
    """What server code can see a patch on.

    Returns the bare names each module reads, and the (module, name) pairs
    read through a module object or a function-level import.
    """
    bare: dict[str, set[str]] = {}
    through: set[tuple[str, str]] = set()
    for path in SERVER.rglob("*.py"):
        tree = ast.parse(path.read_text())
        here = _module_name(path)
        is_package = path.name == "__init__.py"
        bare[here] = {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(fn):
                    if isinstance(node, ast.ImportFrom):
                        base = _absolute(node, here, is_package)
                        through |= {(base, a.name) for a in node.names}
        aliases = _aliases(tree, here, is_package)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                chain = []
                x: ast.AST = node
                while isinstance(x, ast.Attribute):
                    chain.append(x.attr)
                    x = x.value
                if isinstance(x, ast.Name) and x.id in aliases:
                    parts = [aliases[x.id], *reversed(chain)]
                    through |= {(".".join(parts[:i]), parts[i]) for i in range(1, len(parts))}
    return bare, through


def _patch_targets() -> dict[tuple[str, str], set[str]]:
    """(module, name) -> the test lines that patch it.

    Covers `patch("server.a.b.name")`, `setattr("server.a.b.name", ...)` and
    `setattr(mod, "name", ...)` / `patch.object(mod, "name")` where `mod` is a
    server module imported into the test.
    """
    targets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path in TESTS.rglob("*.py"):
        tree = ast.parse(path.read_text())
        aliases = {k: v for k, v in _aliases(tree).items() if v.startswith("server")}
        where = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            args = node.args
            if any(
                k.arg == "raising" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in node.keywords
            ):
                continue  # adds a name (conftest's `_real_*` stashes), replaces nothing
            if (
                called in ("patch", "setattr", "delattr")
                and args
                and isinstance(args[0], ast.Constant)
                and isinstance(args[0].value, str)
                and args[0].value.startswith("server.")
            ):
                module, _, name = args[0].value.rpartition(".")
                targets[(module, name)].add(f"{where}:{node.lineno}")
            elif (
                called in ("object", "setattr", "delattr")
                and len(args) >= 2
                and isinstance(args[0], ast.Name)
                and args[0].id in aliases
                and isinstance(args[1], ast.Constant)
                and isinstance(args[1].value, str)
            ):
                targets[(aliases[args[0].id], args[1].value)].add(f"{where}:{node.lineno}")
    return targets


def _dead_patches() -> list[str]:
    bare, through = _readable()
    dead = []
    for (module, name), sites in sorted(_patch_targets().items()):
        try:
            owner = importlib.import_module(module)
        except ImportError:
            continue  # the target is an attribute of a class or object, not a module
        if not isinstance(owner, types.ModuleType) or not hasattr(owner, name):
            continue  # patching it would raise, which is loud already
        if isinstance(getattr(owner, name), types.ModuleType):
            continue  # replaces this module's handle on a whole module
        if name in bare.get(module, ()) or (module, name) in through:
            continue
        dead.append(f"{module}.{name}  (patched at {', '.join(sorted(sites))})")
    return dead


def test_every_patch_on_a_server_module_can_reach_code() -> None:
    dead = _dead_patches()
    assert not dead, (
        "these patches replace a binding that no server code reads, so the "
        "test runs the real code instead. Patch the module whose code looks "
        "the name up (if it moved, patch its new home, and do not re-export "
        "it from the old one):\n  " + "\n  ".join(dead)
    )


def test_the_scan_finds_the_patches_it_must_judge() -> None:
    """Guard the guard: it has to see string patches and module-object
    patches, or every patch would pass by not being looked at."""
    targets = _patch_targets()
    assert ("server.device.ui.lookup", "_capture_screenshot") in targets
    assert ("server.cli.commands", "read_state") in targets
    assert len(targets) > 500


@pytest.mark.parametrize(
    ("module", "name", "readable"),
    [
        # read as a bare name in its own module
        ("server.device.ui.backend", "get_device_ui_reader", True),
        # read through the module object from another module
        # (`ui_lookup._capture_screenshot(...)` in controller_ui)
        ("server.device.ui.lookup", "_capture_screenshot", True),
        # read through the module object elsewhere (`wda.start_driver(...)`)
        ("server.device.ios.wda", "start_driver", True),
        # read by a function-level `from server.config import ...`
        ("server.config", "get_auto_install_cert", True),
        # read by nothing: models re-export it, and only devices.py reads it
        ("server.models", "env_name_shown", False),
    ],
)
def test_the_scan_tells_readable_from_dead(module: str, name: str, readable: bool) -> None:
    bare, through = _readable()
    assert (name in bare.get(module, ()) or (module, name) in through) is readable


#: Names tests patch that more than one module reads, kept as one binding: each
#: reader looks the name up through the module object (`ui_lookup.X`) rather
#: than importing it. `test_every_patch_on_a_server_module_can_reach_code`
#: counts a target as readable if *any* module reads it, so if one of these
#: readers went back to `from ... import X`, a patch here would still reach the
#: others and the guard would stay green while that reader ran the real thing
#: (CodeRabbit on #878). Hence a check per reader.
SHARED_READERS: dict[tuple[str, str], tuple[str, ...]] = {
    ("server.device.ui.lookup", "_capture_screenshot"): (
        "server.device.ui.tap",   # tap_element's not-found
        "server.device.ui.wait",  # wait_for_element's timeout
    ),
    ("server.device.ui.lookup", "SLOW_DEEP_MISS_SECONDS"): (
        "server.device.ui.tree",    # the tree read
        "server.device.ui.scroll",  # the scroll sweep
    ),
    ("server.device.ui.lookup", "DEEPEN_MAX_SHALLOW_SECONDS"): (
        "server.device.ui.tree",
    ),
}


def _reads_through_module(source: str, module: str, name: str, here: str) -> tuple[bool, bool]:
    """Whether `source` reads `module.name` through the module object, and
    whether it binds `name` directly (a `from module import name`, anywhere)."""
    tree = ast.parse(source)
    aliases = {k for k, v in _aliases(tree, here).items() if v == module}
    through = any(
        isinstance(n, ast.Attribute) and n.attr == name
        and isinstance(n.value, ast.Name) and n.value.id in aliases
        for n in ast.walk(tree)
    )
    direct = any(
        isinstance(n, ast.ImportFrom) and _absolute(n, here, False) == module
        and any(a.name == name for a in n.names)
        for n in ast.walk(tree)
    )
    return through, direct


@pytest.mark.parametrize(
    ("module", "name", "reader"),
    [(m, n, r) for (m, n), readers in SHARED_READERS.items() for r in readers],
)
def test_each_shared_reader_reads_through_the_module(module: str, name: str, reader: str) -> None:
    path = ROOT / (reader.replace(".", "/") + ".py")
    through, direct = _reads_through_module(path.read_text(), module, name, reader)
    assert through and not direct, (
        f"{reader} must read {name} as <{module.rsplit('.', 1)[1]} module>.{name}, "
        f"not import it: tests patch {module}.{name}, and a direct import would "
        f"keep the real one for {reader}"
    )


def test_the_shared_reader_check_can_fail() -> None:
    """Guard the guard: a direct import is caught, and so is a reader that no
    longer reads the name at all."""
    m, n = "server.device.ui.lookup", "_capture_screenshot"
    good = "from server.device.ui import lookup as ui_lookup\nui_lookup._capture_screenshot()\n"
    direct = "from server.device.ui.lookup import _capture_screenshot\n_capture_screenshot()\n"
    nested = ("from server.device.ui import lookup as ui_lookup\n"
              "def f():\n    from server.device.ui.lookup import _capture_screenshot\n")
    assert _reads_through_module(good, m, n, "server.device.ui.tap") == (True, False)
    assert _reads_through_module(direct, m, n, "server.device.ui.tap") == (False, True)
    assert _reads_through_module(nested, m, n, "server.device.ui.tap")[1] is True
    assert _reads_through_module("x = 1\n", m, n, "server.device.ui.tap") == (False, False)
