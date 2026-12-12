"""Guards for the server/models/ package.

`server/models.py` became a package of one module per area. Two ways that can
go wrong without any import failing:

- A model defined in a submodule but left out of `server/models/__init__.py`.
  `from server.models import X` then fails only where X is used, and the tests
  that walk `dir(server.models)` (naive-datetime params, readme sync) silently
  skip it.
- A model whose annotation names a class from another submodule that the
  module does not import. Under `from __future__ import annotations` that is a
  string Pydantic resolves on first use, so the "not fully defined" error would
  surface on a request, not at import.
"""

import ast
import importlib
import inspect
import pkgutil
from types import ModuleType

import pydantic
import pytest

import server.models as models


def _submodules() -> list[ModuleType]:
    return [
        importlib.import_module(f"server.models.{m.name}")
        for m in pkgutil.iter_modules(models.__path__)
    ]


def _defined_in(module: ModuleType) -> set[str]:
    """Names a submodule defines at its top level (classes, functions and
    assignments), as opposed to names it imports."""
    tree = ast.parse(inspect.getsource(module))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_every_name_a_submodule_defines_is_exported() -> None:
    exported = set(models.__all__)
    missing = sorted(
        f"{module.__name__}.{name}"
        for module in _submodules()
        for name in _defined_in(module)
        if name not in exported
    )
    assert not missing, f"defined but not re-exported from server.models: {missing}"


def test_all_names_exist_once() -> None:
    assert len(models.__all__) == len(set(models.__all__))
    absent = [name for name in models.__all__ if not hasattr(models, name)]
    assert not absent


def test_the_scan_sees_every_kind_of_name() -> None:
    """Guard the guard: it has to see classes, functions and constants, or a
    dropped constant would pass unnoticed."""
    seen = {name for module in _submodules() for name in _defined_in(module)}
    assert {"LogEntry", "env_name_shown", "ENV_NAME", "_SIMULATOR_UDID_RE"} <= seen


@pytest.mark.parametrize(
    "name",
    [
        name
        for name in models.__all__
        if isinstance(getattr(models, name), type)
        and issubclass(getattr(models, name), pydantic.BaseModel)
    ],
)
def test_every_model_is_fully_defined(name: str) -> None:
    """Builds the schema, which resolves every annotation now rather than on
    the first request that uses the model."""
    getattr(models, name).model_json_schema()
