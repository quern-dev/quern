"""A sim-bridge that starts but cannot drive simulators must say so (#748).

It used to report ready whatever its frameworks did, and the server routed on
a static check (swiftc, the source, a SimulatorKit file), so a bridge that
could resolve no touch input passed the handshake and every simulator gesture
went to it. The ready message now carries what loaded, and the server routes
on that.

The subprocess is faked with a real StreamReader fed the ready line, so the
reader task, the dispatch and the handshake are the shipped ones.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from server.device.ios import sim_bridge
from server.models import DeviceError

DEV = "/Applications/Xcode.app/Contents/Developer"

#: The real method, taken at import. tests/conftest.py stubs every backend's
#: `is_available` to answer yes for each test, which is right for tests about
#: something else and would make every assertion here about it vacuous.
_REAL_IS_AVAILABLE = sim_bridge.SimBridgeManager.is_available


def _ready(**fields) -> bytes:
    return (json.dumps({"event": "ready", **fields}) + "\n").encode()


class _FakeProc:
    def __init__(self, line: bytes):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(line)
        self.stderr = asyncio.StreamReader()
        self.stdin = MagicMock()
        self.returncode = None
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    terminate = kill

    async def wait(self):
        return self.returncode


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A Mac where every static check passes, so only the ready report decides."""
    state = {"dev": DEV, "digest": "a" * 64, "procs": []}
    monkeypatch.setattr(sim_bridge.SimBridgeManager, "is_available", _REAL_IS_AVAILABLE)
    monkeypatch.setattr(sim_bridge.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sim_bridge, "_find_source", lambda: tmp_path / "sim-bridge.swift")
    monkeypatch.setattr(sim_bridge, "find_simulator_kit", lambda d: Path(d) / "SimulatorKit")
    monkeypatch.setattr(sim_bridge, "_source_digest", lambda: state["digest"])

    async def probe(*args, **kwargs):
        return state["dev"] + "\n"

    monkeypatch.setattr(sim_bridge, "probe_stdout", probe)
    return state


def _manager(monkeypatch, host, line: bytes) -> sim_bridge.SimBridgeManager:
    mgr = sim_bridge.SimBridgeManager()
    mgr.ensure_binary = AsyncMock(return_value=Path("/fake/sim-bridge"))

    async def spawn(*args, **kwargs):
        proc = _FakeProc(line)
        host["procs"].append(proc)
        return proc

    monkeypatch.setattr(sim_bridge.asyncio, "create_subprocess_exec", spawn)
    return mgr


# --- reading the report --------------------------------------------------------


class TestTheReport:
    def test_everything_loaded_is_no_problem(self):
        assert sim_bridge.load_problem(
            {"event": "ready", "load_failures": {}, "hid": True}) is None

    def test_a_framework_that_failed_is_named_with_its_reason(self):
        problem = sim_bridge.load_problem({
            "event": "ready",
            "load_failures": {"SimulatorKit": "image not found"},
            "hid": False,
        })
        assert "SimulatorKit: image not found" in problem
        assert "idb" in problem and "xcode-select -p" in problem

    def test_unresolved_touch_symbols_alone_are_a_problem(self):
        problem = sim_bridge.load_problem(
            {"event": "ready", "load_failures": {}, "hid": False})
        assert "touch-input symbols" in problem

    @pytest.mark.parametrize("report", [
        None,
        {"event": "ready"},                                 # an old bridge's message
        {"event": "ready", "load_failures": {}},            # no hid
        {"event": "ready", "load_failures": [], "hid": True},
        {"event": "ready", "load_failures": {}, "hid": "yes"},
    ])
    def test_a_report_that_does_not_say_is_a_failure_not_a_pass(self, report):
        # "Could not tell" must never read as "works".
        assert sim_bridge.load_problem(report) is not None


# --- starting the bridge ---------------------------------------------------


class TestStarting:
    async def test_a_bridge_that_loaded_starts(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host, _ready(load_failures={}, hid=True))
        await mgr._ensure_process()
        assert mgr.load_failure is None
        assert not host["procs"][0].killed
        assert await mgr.is_available() is True
        await mgr._kill_process()

    async def test_a_bridge_that_cannot_drive_is_stopped_and_named(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host,
                       _ready(load_failures={"SimulatorKit": "image not found"}, hid=False))
        told = []
        mgr.on_load_failure = told.append

        with pytest.raises(DeviceError) as exc:
            await mgr._ensure_process()

        assert "SimulatorKit: image not found" in str(exc.value)
        assert host["procs"][0].killed, "the broken bridge was left running"
        assert told == [str(exc.value)]
        assert mgr.load_failure == str(exc.value)

    async def test_routing_stays_off_the_bridge_until_something_moves(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host, _ready(load_failures={}, hid=False))
        with pytest.raises(DeviceError):
            await mgr._ensure_process()
        assert await mgr.is_available() is False
        assert await mgr.is_available() is False, "a second probe forgot the failure"

        # A new quern (a new source) is worth trying again.
        host["digest"] = "b" * 64
        assert await mgr.is_available() is True
        assert mgr.load_failure is None

    async def test_selecting_another_xcode_is_worth_trying_again(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host, _ready(load_failures={}, hid=False))
        with pytest.raises(DeviceError):
            await mgr._ensure_process()
        host["dev"] = "/Applications/Xcode-beta.app/Contents/Developer"
        assert await mgr.is_available() is True

    async def test_the_failure_belongs_to_the_xcode_that_started_the_bridge(
        self, monkeypatch, host,
    ):
        """Switching Xcode while the broken bridge is being stopped must not
        block the new one (CodeRabbit on #807)."""
        mgr = _manager(monkeypatch, host, _ready(load_failures={}, hid=False))
        real_kill = mgr._kill_process

        async def kill_while_switching():
            host["dev"] = "/Applications/Xcode-good.app/Contents/Developer"
            await real_kill()

        mgr._kill_process = kill_while_switching
        with pytest.raises(DeviceError):
            await mgr._ensure_process()
        # The good Xcode is selected now, so the bridge is worth trying.
        assert await mgr.is_available() is True
        # And back on the one that failed, it would be blocked again only by
        # a fresh failure, not by the stale one carried across the switch.
        assert mgr.load_failure is None

    async def test_an_old_style_ready_message_is_a_failure(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host, _ready())
        with pytest.raises(DeviceError, match="did not say what loaded"):
            await mgr._ensure_process()
        assert await mgr.is_available() is False

    async def test_a_handler_that_raises_does_not_hide_the_failure(self, monkeypatch, host):
        mgr = _manager(monkeypatch, host, _ready(load_failures={}, hid=False))

        def boom(problem):
            raise RuntimeError("handler bug")

        mgr.on_load_failure = boom
        with pytest.raises(DeviceError):
            await mgr._ensure_process()
        assert await mgr.is_available() is False


# --- the controller ----------------------------------------------------------


def test_the_controller_routes_off_the_bridge_at_once():
    from server.device.controller import DeviceController

    ctrl = DeviceController()
    ctrl._adopt_sim_bridge_state(True)
    assert ctrl._sim_bridge_ok is True
    ctrl.sim_bridge_manager.on_load_failure("sim-bridge cannot drive simulators")
    assert ctrl._sim_bridge_ok is False


def test_the_bridge_sends_the_fields_the_server_reads():
    """The server reads `load_failures` and `hid`; the Swift side must send both.

    Nothing else ties the two halves together: a rename in either reads as a
    bridge that never says what loaded, which now stops it starting.
    """
    source = (Path(__file__).resolve().parents[1] / "tools" / "sim-bridge.swift").read_text()
    ready = next(line for line in source.splitlines() if '"event": "ready"' in line)
    assert '"load_failures": loadFailures' in ready
    assert '"hid": hidResolved' in ready
