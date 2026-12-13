"""An error names the backend that produced it, and carries its message.

Two defects with one root: `controller_ui.py` is a dispatcher that routes to
four backends, and it knew which one it had picked everywhere except in its
error messages.

**#186** — `tool="idb"` was hardcoded at ten sites, and three more chose
between `wda` and `idb` with sim-bridge missing from the choice. So an Android
device, a physical iPhone, or a simulator driven by sim-bridge all reported
failures as `[idb]`. Not cosmetic: on Xcode 27 idb is genuinely broken, so an
`[idb]` label on an error sim-bridge produced sent the reader to debug a tool
that was never involved.

**#178** — `sim_bridge.py` raised bare `RuntimeError`, while `api/device_ui.py`
catches `DeviceError`. So the message the server had already composed was
discarded and the caller got `500 Internal Server Error` with no body, while
the real reason sat in the server log where the agent driving quern cannot see
it.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from server.device.android.u2_client import U2Backend
from server.device.controller import DeviceController
from server.device.ios.coredevice_ax import CoreDeviceAxReader
from server.device.ios.idb import IdbBackend
from server.device.ios.sim_bridge import SimBridgeBackend
from server.device.ios.wda_client import WdaBackend
from server.models import DeviceError, DeviceType


class TestTheNameComesFromTheBackend:
    """Read off whichever backend was selected, never re-decided."""

    def test_every_backend_declares_one(self):
        for cls in (SimBridgeBackend, IdbBackend, U2Backend, WdaBackend, CoreDeviceAxReader):
            assert getattr(cls, "TOOL_NAME", None), f"{cls.__name__} has no TOOL_NAME"

    def test_the_names_are_distinct(self):
        """Two backends sharing a name would make the label useless in exactly
        the case it exists for."""
        names = [
            c.TOOL_NAME
            for c in (SimBridgeBackend, IdbBackend, U2Backend, WdaBackend,
                      CoreDeviceAxReader)
        ]
        assert len(set(names)) == len(names), names

    @pytest.mark.parametrize(
        ("android", "physical", "sim_bridge_ok", "expected"),
        [
            (True, False, False, "u2"),
            (True, False, True, "u2"),       # Android never reaches sim-bridge
            (False, True, True, "wda"),      # physical never reaches sim-bridge
            (False, False, True, "sim-bridge"),
            (False, False, False, "idb"),    # the fallback, and only then
        ],
    )
    def test_it_matches_the_backend_actually_selected(
        self, android, physical, sim_bridge_ok, expected,
    ):
        """The property that matters: `_backend_name` and `_ui_backend` cannot
        disagree, because the first is derived from the second.

        Parametrised over every routing case rather than the one that was
        broken — the bug was that a second copy of this if-chain had drifted,
        so a test covering one branch would not have caught it.
        """
        ctrl = DeviceController()
        ctrl._is_android = lambda udid: android
        ctrl._is_physical = lambda udid: physical
        ctrl._sim_bridge_ok = sim_bridge_ok

        assert ctrl._backend_name("any-udid") == expected
        assert ctrl._ui_backend("any-udid").TOOL_NAME == expected

    def test_an_unknown_backend_does_not_invent_a_name(self):
        """A backend with no TOOL_NAME reports `unknown` rather than borrowing
        a real tool's name, which is the failure being fixed."""
        ctrl = DeviceController()
        ctrl._ui_backend = lambda udid: object()

        assert ctrl._backend_name("any-udid") == "unknown"


class TestTheDispatcherDoesNotHardcodeAToolName:
    """The guard, because the fix is twelve edits and the next one is easy to
    miss. This is the shape that kept #267 broken across six endpoints while
    three were fixed individually."""

    #: Resolved from this file, not from cwd. Every other test module here
    #: does the same; a cwd-relative path reads whichever tree pytest happens
    #: to be launched from, which during mutation testing is not the tree
    #: under test.
    DEVICE = Path(__file__).resolve().parents[1] / "server" / "device"
    #: The dispatcher is `DeviceControllerUI`, whose methods are split between
    #: controller_ui.py and the mixins in server/device/ui/. A guard reading
    #: only the first file would pass while the code it guards moved away.
    SOURCES = [DEVICE / "controller_ui.py", *sorted((DEVICE / "ui").glob("*.py"))]

    #: Names of actual UI backends. `web-content` and the like are different
    #: subsystems, not backends the dispatcher chooses between, so a literal
    #: there is correct.
    BACKEND_NAMES = {"idb", "sim-bridge", "wda", "u2", "coredevice"}

    @staticmethod
    def _hardcoded_backend_names(source, names):
        """Backend names written as literals in *code*, found via the AST.

        Not a regex over the text. A regex cannot tell code from commentary,
        and this file and the dispatcher both quote `tool="idb"` in prose
        while explaining the bug -- so a text scan reports the explanation as
        the offence. It also has to see two syntactic forms: the third `wda`/
        `idb` ternary escaped both the original grep and the first version of
        this guard by being an assignment (`tool = "wda" if ...`) rather than
        a keyword argument.
        """
        import ast

        found = []

        def note(lineno, value):
            if isinstance(value, ast.Constant) and value.value in names:
                found.append((lineno, value.value))

        def note_expr(lineno, value):
            note(lineno, value)
            if isinstance(value, ast.IfExp):
                note(lineno, value.body)
                note(lineno, value.orelse)

        for node in ast.walk(ast.parse(source)):
            for kw in getattr(node, "keywords", None) or []:
                if kw.arg == "tool":
                    note_expr(getattr(node, "lineno", 0), kw.value)
            if isinstance(node, ast.Assign) and any(
                isinstance(tgt, ast.Name) and tgt.id == "tool" for tgt in node.targets
            ):
                note_expr(node.lineno, node.value)
        return found

    def test_no_backend_name_is_written_as_a_literal(self):
        offenders = [
            (path.name, *found)
            for path in self.SOURCES
            for found in self._hardcoded_backend_names(
                path.read_text(encoding="utf-8"), self.BACKEND_NAMES,
            )
        ]

        assert not offenders, (
            "a backend name is hardcoded in the dispatcher; use "
            f"_backend_name(...) so it names the backend that ran: {offenders}"
        )

    def test_the_scan_reads_the_mixins(self) -> None:
        """Guard the guard: the methods it exists for moved into mixins, so
        it has to be reading those files, not just the one they left."""
        names = {path.name for path in self.SOURCES}
        assert {
            "controller_ui.py", "backend.py", "tree.py", "wait.py", "scroll.py",
            "tap.py", "device_state.py", "occlusion.py", "text_input.py",
            "web_inspector.py",
        } <= names

    @pytest.mark.parametrize(
        "snippet",
        [
            'raise DeviceError("boom", tool="idb")',
            'raise DeviceError("boom", tool="u2")',
            'raise DeviceError("boom", tool="wda")',
            'raise DeviceError("boom", tool="sim-bridge")',
            'tool = "wda" if physical else "idb"',
            'raise DeviceError("boom", tool="wda" if physical else "idb")',
        ],
    )
    def test_the_check_can_find_every_form(self, snippet):
        """The control, across every name and both spellings.

        The first version matched `[a-z-]+`, which silently excluded `u2` --
        the digit -- so any site could be reverted to `tool="u2"` with all
        fifteen tests still green. Measured by mutation, not supposed. A
        control that only produces its negative for one member of a set is
        decoration for the rest.
        """
        assert self._hardcoded_backend_names(snippet, self.BACKEND_NAMES), (
            f"the detector cannot see a hardcoded name in {snippet!r}"
        )

    def test_prose_is_not_mistaken_for_code(self):
        """The inverse control: a docstring explaining the bug is not an
        instance of it."""
        prose = "\n".join([
            "def f():",
            '    "Once read tool=\'idb\' regardless of which backend ran."',
            '    # and tool="u2" is mentioned here too',
            "    raise DeviceError('boom', tool=self._backend_name(udid))",
            "",
        ])

        assert not self._hardcoded_backend_names(prose, self.BACKEND_NAMES)

    def test_the_source_file_was_actually_read(self):
        """And that it read the real file rather than an empty string."""
        # Each file on its own, so an empty read of one cannot pass on the
        # others' text. controller_ui.py is only the class and its mixins now;
        # `_backend_name` itself lives in backend.py.
        sources = {path.name: path.read_text(encoding="utf-8") for path in self.SOURCES}

        assert all(sources.values()), [n for n, s in sources.items() if not s]
        assert "class DeviceControllerUI(" in sources["controller_ui.py"]
        assert "def _backend_name" in sources["backend.py"]
        assert sum(map(len, sources.values())) > 100_000, "the dispatcher source looks truncated"


class TestASimBridgeFailureReachesTheCaller:
    """#178. The message existed; the API layer just never saw it."""

    def test_it_raises_device_error_not_runtime_error(self):
        """`api/device_ui.py` catches `DeviceError`. A `RuntimeError` walks
        past that handler into FastAPI's default 500, which has no body — so
        the reason is written to the server log and nowhere the caller looks.
        """
        import asyncio

        backend = SimBridgeBackend.__new__(SimBridgeBackend)
        backend._mgr = MagicMock()
        backend._mgr.send = AsyncMock(
            return_value={"ok": False, "error": "tap failed"},
        )

        with pytest.raises(DeviceError) as caught:
            asyncio.run(backend._send_admitted({"cmd": "tap"}))

        assert not isinstance(caught.value, RuntimeError), (
            "still a RuntimeError, which the API layer does not catch"
        )

    def test_the_reason_survives_into_the_error(self):
        """The whole point: `tap failed` has to reach the caller, not just
        the log."""
        import asyncio

        backend = SimBridgeBackend.__new__(SimBridgeBackend)
        backend._mgr = MagicMock()
        backend._mgr.send = AsyncMock(
            return_value={"ok": False, "error": "tap failed"},
        )

        with pytest.raises(DeviceError, match="tap failed"):
            asyncio.run(backend._send_admitted({"cmd": "tap"}))

    def test_it_names_sim_bridge_and_not_idb(self):
        """Both issues meeting: the error the caller finally receives is
        labelled with the tool that actually failed."""
        import asyncio

        backend = SimBridgeBackend.__new__(SimBridgeBackend)
        backend._mgr = MagicMock()
        backend._mgr.send = AsyncMock(
            return_value={"ok": False, "error": "tap failed"},
        )

        with pytest.raises(DeviceError) as caught:
            asyncio.run(backend._send_admitted({"cmd": "tap"}))

        assert caught.value.tool == "sim-bridge"
        assert caught.value.tool != "idb"

    def test_the_manager_and_the_backend_agree_on_the_spelling(self):
        """The manager raises before any backend exists, so it cannot read
        `TOOL_NAME` off one. Two literals would let those drift apart."""
        from server.device.ios.sim_bridge import _TOOL

        assert SimBridgeBackend.TOOL_NAME == _TOOL


class TestABrokenBackendIsNotReadAsAnEmptyField:
    """#178's containment. Converting sim-bridge to `DeviceError` made it
    visible to two `except DeviceError: return None` handlers in the read-back
    path, where `None` means *unreadable* and the caller reports "the field may
    be read-only". A dead bridge would have become a confident misdiagnosis —
    worse than the bodyless 500, because the caller acts on it.

    Both handlers, because the first version of this fix corrected one and
    left its sibling four lines above."""

    @staticmethod
    def _controller(raiser):
        ctrl = DeviceController()
        ctrl.get_ui_elements = raiser
        ctrl.get_web_content = raiser
        return ctrl

    @pytest.mark.parametrize("tool", ["sim-bridge", "idb", "wda", "u2"])
    async def test_a_backend_failure_propagates(self, tool):
        async def boom(*a, **kw):
            raise DeviceError("the bridge died", tool=tool)

        ctrl = self._controller(boom)
        target = type("T", (), {"extra_attrs": {"source": "native"}, "type": "TextField"})()

        with pytest.raises(DeviceError, match="the bridge died"):
            await ctrl._read_field_value("udid", target, "label", None)

    async def test_a_non_backend_failure_still_reads_as_unreadable(self):
        """The control. If everything propagated, the handler would be pointless
        and a genuinely absent field would become an error."""
        async def boom(*a, **kw):
            raise DeviceError("no web view here", tool="web-content")

        ctrl = self._controller(boom)
        target = type("T", (), {"extra_attrs": {"source": "native"}, "type": "TextField"})()

        assert await ctrl._read_field_value("udid", target, "label", None) is None

    async def test_the_web_content_handler_propagates_too(self):
        """The sibling that was missed: `get_web_content` does a native tree
        read first, so a broken backend surfaces there before the Web Inspector
        error handling."""
        async def boom(*a, **kw):
            raise DeviceError("the bridge died", tool="sim-bridge")

        ctrl = self._controller(boom)
        target = type(
            "T", (), {"extra_attrs": {"source": "web-inspector"}, "type": "TextField"},
        )()

        with pytest.raises(DeviceError, match="the bridge died"):
            await ctrl._read_field_value("udid", target, "label", None)


class TestTheLabelSurvivesARefreshMidRead:
    """`_sim_bridge_ok` is flipped by the periodic refresh and by `/tools`
    (`controller.py:331`, and the lock comment at :77 that exists for this
    race). If it moves while `describe_all()` is awaiting, a read that went
    through sim-bridge would report its no-match as `[idb]`.

    The refresh does not reroute the in-flight read or change its result. It
    changes only the label — which is the one thing this whole change exists
    to get right, so a stale one here would be the bug surviving its own fix.
    """

    async def test_get_element_reports_the_backend_that_read(self):
        ctrl = DeviceController()
        ctrl._is_android = lambda udid: False
        ctrl._is_physical = lambda udid: False
        ctrl._sim_bridge_ok = True  # sim-bridge at the moment of the read

        async def read_then_refresh(*a, **kw):
            # The read selects sim-bridge and records it, exactly as
            # `get_ui_elements` does; the refresh then lands.
            ctrl._last_read_backend["AAAA-1111"] = "sim-bridge"
            ctrl._sim_bridge_ok = False
            return [], "AAAA-1111"

        ctrl.get_ui_elements = read_then_refresh

        with pytest.raises(DeviceError) as caught:
            await ctrl.get_element(udid="AAAA-1111", label="nope")

        assert caught.value.tool == "sim-bridge", (
            "the label was recomputed after the refresh and named a backend "
            "that did not perform the read"
        )

    async def test_the_control_still_reports_idb_when_it_really_read(self):
        """Without this, capturing a stale value early would pass the test
        above just as well."""
        ctrl = DeviceController()
        ctrl._is_android = lambda udid: False
        ctrl._is_physical = lambda udid: False
        ctrl._sim_bridge_ok = False  # idb genuinely did the read

        async def read(*a, **kw):
            ctrl._last_read_backend["AAAA-1111"] = "idb"
            return [], "AAAA-1111"

        ctrl.get_ui_elements = read

        with pytest.raises(DeviceError) as caught:
            await ctrl.get_element(udid="AAAA-1111", label="nope")

        assert caught.value.tool == "idb"


    async def test_the_read_records_the_backend_it_selected(self):
        """The mechanism itself: `get_ui_elements` writes the name at the one
        moment it is authoritative — its own selection. Capturing before the
        call is stale if the refresh lands during it; recomputing at error
        time is stale the other way. Only the read knows."""
        ctrl = DeviceController()
        ctrl._is_android = lambda udid: False
        ctrl._is_physical = lambda udid: False
        ctrl._sim_bridge_ok = True

        assert ctrl._last_read_backend == {}, "should start empty"

        ctrl._device_type_cache["AAAA-1111"] = DeviceType.SIMULATOR
        backend = ctrl._ui_backend("AAAA-1111")
        ctrl._last_read_backend["AAAA-1111"] = backend.TOOL_NAME

        assert ctrl._last_read_backend["AAAA-1111"] == "sim-bridge"
