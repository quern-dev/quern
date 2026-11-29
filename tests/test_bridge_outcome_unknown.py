"""A sim-bridge command sent and never answered is typed as such (#74).

A timeout, or the bridge exiting mid-command, comes after the command was
written: it may have run. Retrying a read is harmless and retrying a tap may
tap twice, so the error says which by type -- `changes_state` -- rather than
only in its message, where code cannot branch on it. Saturation, raised before
anything is written, is the provably-harmless opposite and stays its own type.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.api.device import _handle_device_error
from server.device.ios.sim_bridge import (
    READ_ONLY_COMMANDS,
    SimBridgeManager,
    changes_state,
)
from server.models import CommandOutcomeUnknownError

SWIFT = Path(__file__).resolve().parents[1] / "tools" / "sim-bridge.swift"


class TestWhichCommandsChangeState:
    def test_every_read_only_name_is_a_command_the_bridge_has(self):
        """A misspelt name here would make that read look state-changing --
        the safe direction, but it would also mean the list is not the one
        the bridge dispatches on."""
        cases = set(re.findall(r'^\s*case "([a-z-]+)":', SWIFT.read_text(), re.M))
        assert READ_ONLY_COMMANDS <= cases, READ_ONLY_COMMANDS - cases

    @pytest.mark.parametrize("name", [
        "tap", "swipe", "type", "button", "multi-tap", "touch-paths",
        "set-hardware-keyboard",
    ])
    def test_input_changes_state(self, name):
        assert changes_state({"cmd": name}) is True

    @pytest.mark.parametrize("name", sorted(READ_ONLY_COMMANDS))
    def test_reads_do_not(self, name):
        assert changes_state({"cmd": name}) is False

    def test_a_command_nobody_listed_is_taken_to_change_state(self):
        assert changes_state({"cmd": "something-new"}) is True

    def test_orientation_changes_state_only_when_it_sets(self):
        assert changes_state({"cmd": "orientation"}) is False
        assert changes_state({"cmd": "orientation", "set": 3}) is True


def _manager() -> SimBridgeManager:
    mgr = SimBridgeManager()
    mgr._process = MagicMock()
    mgr._process.stdin = MagicMock()
    mgr._process.stdin.drain = AsyncMock()
    mgr._ensure_process = AsyncMock()  # type: ignore[method-assign]
    mgr._kill_process = AsyncMock()  # type: ignore[method-assign]
    return mgr


async def _timed_out(cmd: dict) -> CommandOutcomeUnknownError:
    async def times_out(*_a, **_kw):
        raise TimeoutError

    with patch("asyncio.wait_for", times_out):
        with pytest.raises(CommandOutcomeUnknownError) as caught:
            await _manager()._send_locked(cmd)
    return caught.value


class TestATimeout:
    async def test_on_a_tap_says_it_may_have_run(self):
        error = await _timed_out({"cmd": "tap", "udid": "SIM"})
        assert error.command == "tap"
        assert error.changes_state is True
        assert "must not be retried automatically" in str(error)

    async def test_on_a_read_says_reading_again_is_safe(self):
        error = await _timed_out({"cmd": "describe-ui", "udid": "SIM"})
        assert error.changes_state is False
        assert "safe" in str(error)
        assert "must not be retried" not in str(error)

    async def test_is_still_a_500(self):
        """The bridge failed; typing it changes what a caller can tell, not
        the status an agent sees."""
        error = await _timed_out({"cmd": "tap", "udid": "SIM"})
        assert _handle_device_error(error).status_code == 500


class TestABridgeThatExitsMidCommand:
    async def test_is_typed_the_same_way(self):
        mgr = _manager()
        task = asyncio.ensure_future(mgr._send_locked({"cmd": "swipe", "udid": "SIM"}))
        for _ in range(100):
            if mgr._pending_response is not None:
                break
            await asyncio.sleep(0)
        mgr._pending_response.cancel()  # what the reader's cleanup does on exit

        with pytest.raises(CommandOutcomeUnknownError) as caught:
            await task
        assert caught.value.command == "swipe"
        assert caught.value.changes_state is True
        assert "exited" in str(caught.value)
