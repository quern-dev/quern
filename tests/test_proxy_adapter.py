"""Tests for ProxyAdapter — parsing and emission without spawning mitmdump."""

import json
import os
import signal
from datetime import UTC
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.models import LogLevel, LogSource
from server.proxy.flow_store import FlowStore
from server.sources.proxy import ADDON_PATH, ProxyAdapter, _classify_level, _format_summary

FIXTURES = Path(__file__).parent / "fixtures"


def _load_fixture_flows() -> list[dict]:
    """Load flow events from the fixture file."""
    flows = []
    for line in (FIXTURES / "proxy_flow_sample.jsonl").read_text().strip().split("\n"):
        data = json.loads(line)
        if data.get("type") == "flow":
            flows.append(data)
    return flows


@pytest.fixture
def flow_store():
    return FlowStore(max_size=100)


@pytest.fixture
def emitted_entries():
    return []


@pytest.fixture
def adapter(flow_store, emitted_entries):
    async def capture(entry):
        emitted_entries.append(entry)

    return ProxyAdapter(
        device_id="test",
        on_entry=capture,
        flow_store=flow_store,
    )


@pytest.mark.asyncio
async def test_handle_flow_200(adapter, flow_store, emitted_entries):
    """A 200 GET should create a FlowRecord and an INFO LogEntry."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[0])  # 200 GET

    # FlowRecord stored
    assert flow_store.size == 1
    record = await flow_store.get("f_aaa111")
    assert record is not None
    assert record.request.method == "GET"
    assert record.request.host == "api.example.com"
    assert record.response.status_code == 200

    # LogEntry emitted
    assert len(emitted_entries) == 1
    entry = emitted_entries[0]
    assert entry.source == LogSource.PROXY
    assert entry.level == LogLevel.INFO
    assert entry.process == "network"
    assert entry.subsystem == "api.example.com"
    assert "GET" in entry.message
    assert "200" in entry.message


@pytest.mark.asyncio
async def test_handle_flow_401(adapter, flow_store, emitted_entries):
    """A 401 POST should produce a WARNING LogEntry."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[1])  # 401 POST

    assert flow_store.size == 1
    record = await flow_store.get("f_bbb222")
    assert record.response.status_code == 401

    entry = emitted_entries[0]
    assert entry.level == LogLevel.WARNING
    assert "POST" in entry.message
    assert "401" in entry.message


@pytest.mark.asyncio
async def test_handle_flow_500(adapter, flow_store, emitted_entries):
    """A 500 response should produce an ERROR LogEntry."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[2])  # 500 GET

    entry = emitted_entries[0]
    assert entry.level == LogLevel.ERROR
    assert "500" in entry.message


@pytest.mark.asyncio
async def test_handle_flow_connection_error(adapter, flow_store, emitted_entries):
    """A connection error (no response) should produce an ERROR LogEntry."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[3])  # Connection refused

    record = await flow_store.get("f_ddd444")
    assert record.error == "Connection refused"
    assert record.response is None

    entry = emitted_entries[0]
    assert entry.level == LogLevel.ERROR
    assert "ERROR" in entry.message


@pytest.mark.asyncio
async def test_all_fixture_flows_parsed(adapter, flow_store, emitted_entries):
    """All fixture flows should parse without errors."""
    flows = _load_fixture_flows()
    for flow_data in flows:
        await adapter._handle_flow(flow_data)

    assert flow_store.size == len(flows)
    assert len(emitted_entries) == len(flows)


@pytest.mark.asyncio
async def test_parse_flow_with_timing(adapter, flow_store):
    """Timing data should be preserved in the FlowRecord."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[0])

    record = await flow_store.get("f_aaa111")
    assert record.timing.connect_ms == 12.4
    assert record.timing.tls_ms == 45.2
    assert record.timing.total_ms == 120.5


@pytest.mark.asyncio
async def test_parse_flow_with_tls(adapter, flow_store):
    """TLS info should be preserved in the FlowRecord."""
    flows = _load_fixture_flows()
    await adapter._handle_flow(flows[0])

    record = await flow_store.get("f_aaa111")
    assert record.tls is not None
    assert record.tls["version"] == "TLSv1.3"
    assert record.tls["sni"] == "api.example.com"


def test_classify_level_info():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest, FlowResponse

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path=""),
        response=FlowResponse(status_code=200),
    )
    assert _classify_level(flow) == LogLevel.INFO


def test_classify_level_warning():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest, FlowResponse

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path=""),
        response=FlowResponse(status_code=404),
    )
    assert _classify_level(flow) == LogLevel.WARNING


def test_classify_level_error_5xx():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest, FlowResponse

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path=""),
        response=FlowResponse(status_code=503),
    )
    assert _classify_level(flow) == LogLevel.ERROR


def test_classify_level_error_connection():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path=""),
        error="Connection refused",
    )
    assert _classify_level(flow) == LogLevel.ERROR


def test_format_summary_200():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest, FlowResponse, FlowTiming

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path="/v1/users"),
        response=FlowResponse(status_code=200, reason="OK", body_size=512),
        timing=FlowTiming(total_ms=120.5),
    )
    msg = _format_summary(flow)
    assert "GET /v1/users" in msg
    assert "200 OK" in msg
    assert "121ms" in msg or "120ms" in msg  # rounding


def test_format_summary_error():
    from datetime import datetime

    from server.models import FlowRecord, FlowRequest

    flow = FlowRecord(
        id="t",
        timestamp=datetime.now(UTC),
        request=FlowRequest(method="GET", url="", host="", path="/health"),
        error="Connection refused",
    )
    msg = _format_summary(flow)
    assert "GET /health" in msg
    assert "Connection refused" in msg


def test_reconfigure_port():
    """Reconfigure should update listen_port when stopped."""
    adapter = ProxyAdapter(flow_store=FlowStore())
    assert adapter.listen_port == 9101
    adapter.reconfigure(listen_port=9090)
    assert adapter.listen_port == 9090


def test_reconfigure_host():
    """Reconfigure should update listen_host when stopped."""
    adapter = ProxyAdapter(flow_store=FlowStore())
    assert adapter.listen_host == "0.0.0.0"
    adapter.reconfigure(listen_host="127.0.0.1")
    assert adapter.listen_host == "127.0.0.1"


def test_reconfigure_while_running_raises():
    """Reconfigure should raise when adapter is running."""
    adapter = ProxyAdapter(flow_store=FlowStore())
    adapter._running = True
    with pytest.raises(RuntimeError, match="Cannot reconfigure while running"):
        adapter.reconfigure(listen_port=9090)
    adapter._running = False  # clean up


# ---------------------------------------------------------------------------
# Intercept/mock event handler tests (Phase 2c)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_intercepted(adapter, emitted_entries):
    """_handle_intercepted should store held flow and emit NOTICE entry."""
    import asyncio
    import time

    data = {
        "id": "f_int1",
        "timestamp": time.time(),
        "request": {
            "method": "POST",
            "url": "https://api.example.com/v1/login",
            "host": "api.example.com",
            "path": "/v1/login",
            "headers": {},
        },
    }
    adapter._handle_intercepted(data)

    assert "f_int1" in adapter._held_flows
    assert adapter._held_flows["f_int1"]["request"]["method"] == "POST"
    assert adapter._intercept_event.is_set()

    # Allow the fire-and-forget emit to complete
    await asyncio.sleep(0.05)
    assert len(emitted_entries) == 1
    entry = emitted_entries[0]
    assert entry.level == LogLevel.NOTICE
    assert "INTERCEPTED" in entry.message
    assert "POST" in entry.message


@pytest.mark.asyncio
async def test_handle_released(adapter):
    """_handle_released should remove flow from held_flows."""
    adapter._held_flows["f_rel"] = {"id": "f_rel", "held_at": None, "request": {}}
    adapter._handle_released({"id": "f_rel"})
    assert "f_rel" not in adapter._held_flows


@pytest.mark.asyncio
async def test_handle_released_unknown_noop(adapter):
    """_handle_released for unknown flow should be a no-op."""
    adapter._handle_released({"id": "f_nope"})
    assert "f_nope" not in adapter._held_flows


@pytest.mark.asyncio
async def test_a_mocked_flow_is_stored_once_and_says_so(adapter, flow_store, emitted_entries):
    """A mocked request arrives as one flow carrying its rule (#374).

    It used to arrive twice -- a mock_hit record with no simulator, process or
    address, and the attributed flow -- and neither said it was a mock, so
    stored traffic double-counted and could not tell synthetic from real.
    """
    import time

    await adapter._handle_flow({
        "type": "flow",
        "id": "f_mock1",
        "timestamp": time.time(),
        "mock_rule_id": "mock_test",
        "simulator_udid": "32593887-01F3-47B8-AF34-B2D444DB37FA",
        "request": {
            "method": "GET", "url": "https://api.example.com/v1/data",
            "host": "api.example.com", "path": "/v1/data", "headers": {},
            "body": None, "body_size": 0, "body_truncated": False,
            "body_encoding": "utf-8",
        },
        "response": {
            "status_code": 200, "reason": "", "headers": {}, "body": "{}",
            "body_size": 2, "body_truncated": False, "body_encoding": "utf-8",
        },
    })

    assert flow_store.size == 1
    record = await flow_store.get("f_mock1")
    assert record.mock_rule_id == "mock_test"
    assert record.tags == ["mocked"]
    assert record.simulator_udid == "32593887-01F3-47B8-AF34-B2D444DB37FA"
    assert len(emitted_entries) == 1
    assert emitted_entries[0].message.startswith("MOCK (mock_test): ")


@pytest.mark.asyncio
async def test_an_unmocked_flow_carries_no_mock_marker(adapter, flow_store, emitted_entries):
    import time

    await adapter._handle_flow({
        "type": "flow", "id": "f_real", "timestamp": time.time(),
        "request": {"method": "GET", "url": "https://a/b", "host": "a", "path": "/b",
                    "headers": {}},
        "response": {"status_code": 200, "headers": {}},
    })
    record = await flow_store.get("f_real")
    assert record.mock_rule_id is None and record.tags == []
    assert not emitted_entries[0].message.startswith("MOCK")


@pytest.mark.asyncio
async def test_get_held_flows(adapter):
    """get_held_flows should return flows with computed age."""
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    adapter._held_flows["f_1"] = {
        "id": "f_1",
        "held_at": now - timedelta(seconds=5),
        "request": {"method": "GET", "path": "/test"},
    }

    held = adapter.get_held_flows()
    assert len(held) == 1
    assert held[0]["id"] == "f_1"
    assert held[0]["age_seconds"] >= 4.0  # at least 4 seconds old


@pytest.mark.asyncio
async def test_wait_for_held_timeout(adapter):
    """wait_for_held should return False on timeout."""
    result = await adapter.wait_for_held(timeout=0.1)
    assert result is False


@pytest.mark.asyncio
async def test_wait_for_held_signal(adapter):
    """wait_for_held should return True when event is set."""
    import asyncio

    async def signal_after():
        await asyncio.sleep(0.05)
        adapter._intercept_event.set()

    task = asyncio.create_task(signal_after())
    result = await adapter.wait_for_held(timeout=2.0)
    assert result is True
    await task


@pytest.mark.asyncio
async def test_handle_status_event_intercept_set(adapter):
    """The addon's echo does not change what the server reports: its record is
    the intercepts it set, and an echo of a scoped one is not the every-device
    pattern (#646)."""
    await adapter._handle_status_event({"event": "intercept_set", "pattern": "~d test.com",
                                        "simulator_udid": "32593887-01F3-47B8-AF34-B2D444DB37FA"})
    assert adapter._intercept_pattern is None


@pytest.mark.asyncio
async def test_handle_status_event_intercept_cleared(adapter):
    """A clear of every intercept empties the held list."""
    adapter._held_flows["f_1"] = {"id": "f_1"}
    await adapter._handle_status_event({"event": "intercept_cleared"})
    assert len(adapter._held_flows) == 0


@pytest.mark.asyncio
async def test_handle_status_event_mocks_cleared(adapter):
    """mocks_cleared status should clear mock rules."""
    adapter._mock_rules = [{"rule_id": "a"}, {"rule_id": "b"}]
    await adapter._handle_status_event({"event": "mocks_cleared", "rule_id": None})
    assert len(adapter._mock_rules) == 0


@pytest.mark.asyncio
async def test_handle_status_event_mock_cleared_specific_is_noop(adapter):
    """mocks_cleared with rule_id should be a no-op (caller already handled it)."""
    adapter._mock_rules = [{"rule_id": "a"}, {"rule_id": "b"}]
    await adapter._handle_status_event({"event": "mocks_cleared", "rule_id": "a"})
    # Per-rule echo is ignored — both rules still present
    assert len(adapter._mock_rules) == 2


@pytest.mark.asyncio
async def test_update_mock_preserves_rule(adapter):
    """update_mock should correctly update the rule in _mock_rules."""
    from unittest.mock import AsyncMock

    adapter.send_command = AsyncMock()

    # Seed a rule
    adapter._mock_rules = [
        {
            "rule_id": "r1",
            "pattern": "~d api.example.com",
            "response": {"status_code": 200, "body": "ok"},
        },
    ]

    updated = await adapter.update_mock("r1", response={"status_code": 404, "body": "not found"})

    assert updated["rule_id"] == "r1"
    assert updated["pattern"] == "~d api.example.com"  # unchanged
    assert updated["response"]["status_code"] == 404

    # _mock_rules should have exactly one rule with the updated response
    assert len(adapter._mock_rules) == 1
    assert adapter._mock_rules[0]["response"]["status_code"] == 404

    # Simulate the echo arriving — should NOT wipe the rule
    await adapter._handle_status_event({"event": "mocks_cleared", "rule_id": "r1"})
    assert len(adapter._mock_rules) == 1


# ---------------------------------------------------------------------------
# Server-side pattern validation (set_mock / set_intercept)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_mock_validates_pattern(adapter):
    """set_mock should reject invalid patterns before sending to addon."""
    adapter.send_command = MagicMock()  # should never be called

    with pytest.raises(ValueError, match="Invalid filter expression"):
        await adapter.set_mock(
            pattern="~p /api/v2/filters",
            response={"status_code": 404, "body": "not found"},
        )

    assert len(adapter._mock_rules) == 0
    adapter.send_command.assert_not_called()


@pytest.mark.asyncio
async def test_set_intercept_validates_pattern(adapter):
    """set_intercept should reject invalid patterns before sending to addon."""
    adapter.send_command = MagicMock()

    with pytest.raises(ValueError, match="Invalid filter expression"):
        await adapter.set_intercept("~p /api/v2/filters")

    assert adapter._intercept_pattern is None
    adapter.send_command.assert_not_called()


@pytest.mark.asyncio
async def test_set_mock_stores_response(adapter):
    """set_mock should store the response dict in _mock_rules for list_mocks."""
    from unittest.mock import AsyncMock

    adapter.send_command = AsyncMock()

    response = {
        "status_code": 404,
        "body": '{"error": "not found"}',
        "headers": {"content-type": "text/plain"},
    }
    rule_id = await adapter.set_mock(
        pattern="~d api.example.com",
        response=response,
    )

    assert len(adapter._mock_rules) == 1
    stored = adapter._mock_rules[0]
    assert stored["rule_id"] == rule_id
    assert stored["response"] == response
    assert stored["response"]["status_code"] == 404


# ---------------------------------------------------------------------------
# Stale mitmdump cleanup tests
# ---------------------------------------------------------------------------


def _mock_run(responses):
    """Create a side_effect function for subprocess.run that returns responses in order."""
    calls = iter(responses)

    def side_effect(*args, **kwargs):
        resp = next(calls)
        mock = MagicMock()
        mock.returncode = resp.get("returncode", 0)
        mock.stdout = resp.get("stdout", "")
        return mock

    return side_effect


def test_kill_stale_mitmdump_kills_our_process():
    """Should kill a stale mitmdump running our addon."""
    addon_cmd = f"/usr/bin/mitmdump -s {ADDON_PATH} --listen-port 9101"
    responses = [
        {"returncode": 0, "stdout": "12345\n"},  # lsof
        {"returncode": 0, "stdout": addon_cmd},  # ps
        {"returncode": 0, "stdout": "1"},  # ppid: not ours
        {"returncode": 0, "stdout": addon_cmd},  # is_live_quern: args
        {"returncode": 0, "stdout": "1"},  # its server is gone (launchd)
    ]

    with patch("server.sources.proxy.subprocess.run", side_effect=_mock_run(responses)):
        with patch("server.sources.proxy.os.kill") as mock_kill:
            # Make the process disappear after SIGTERM
            mock_kill.side_effect = lambda pid, sig: (
                None if sig == signal.SIGTERM else (_ for _ in ()).throw(ProcessLookupError)
            )

            # os.kill(pid, 0) check — process gone
            def kill_effect(pid, sig):
                if sig == 0:
                    raise ProcessLookupError

            mock_kill.side_effect = [None, ProcessLookupError]

            ProxyAdapter._kill_stale_mitmdump(9101)

            # First call: SIGTERM
            assert mock_kill.call_count >= 1
            mock_kill.assert_any_call(12345, signal.SIGTERM)


def test_kill_stale_mitmdump_spares_a_running_querns_proxy():
    """#405: the mitmdump of another running quern -- the person's daemon,
    met by a server started with another QUERN_STATE_DIR -- is not stale,
    and killing it took that quern's proxy away."""
    addon_cmd = f"/usr/bin/mitmdump -s {ADDON_PATH} --listen-port 9101"
    responses = [
        {"returncode": 0, "stdout": "12345\n"},  # lsof
        {"returncode": 0, "stdout": addon_cmd},  # ps
        {"returncode": 0, "stdout": "777"},  # ppid: another process's child
        {"returncode": 0, "stdout": addon_cmd},  # is_live_quern: args
        {"returncode": 0, "stdout": "777"},  # its parent
        {"returncode": 0, "stdout": "/opt/homebrew/bin/python3 -m server"},  # a quern
    ]

    with patch("server.sources.proxy.subprocess.run", side_effect=_mock_run(responses)):
        with patch("server.sources.proxy.os.kill") as mock_kill:
            ProxyAdapter._kill_stale_mitmdump(9101)
            mock_kill.assert_not_called()


def test_kill_stale_mitmdump_kills_its_own_earlier_spawn():
    """A mitmdump this server spawned is its own to replace, live or not."""
    addon_cmd = f"/usr/bin/mitmdump -s {ADDON_PATH} --listen-port 9101"
    responses = [
        {"returncode": 0, "stdout": "12345\n"},  # lsof
        {"returncode": 0, "stdout": addon_cmd},  # ps
        {"returncode": 0, "stdout": str(os.getpid())},  # ppid: us
    ]

    with patch("server.sources.proxy.subprocess.run", side_effect=_mock_run(responses)):
        with patch("server.sources.proxy.os.kill",
                   side_effect=[None, ProcessLookupError]) as mock_kill:
            ProxyAdapter._kill_stale_mitmdump(9101)
            mock_kill.assert_any_call(12345, signal.SIGTERM)


def test_kill_stale_mitmdump_skips_foreign_process():
    """Should NOT kill a process that isn't our mitmdump."""
    responses = [
        {"returncode": 0, "stdout": "99999\n"},  # lsof
        {"returncode": 0, "stdout": "/usr/bin/nginx -g daemon off;"},  # ps
    ]

    with patch("server.sources.proxy.subprocess.run", side_effect=_mock_run(responses)):
        with patch("server.sources.proxy.os.kill") as mock_kill:
            ProxyAdapter._kill_stale_mitmdump(9101)
            mock_kill.assert_not_called()


def test_kill_stale_mitmdump_port_free():
    """Should do nothing when the port is free."""
    responses = [
        {"returncode": 1, "stdout": ""},  # lsof — nothing found
    ]

    with patch("server.sources.proxy.subprocess.run", side_effect=_mock_run(responses)):
        with patch("server.sources.proxy.os.kill") as mock_kill:
            ProxyAdapter._kill_stale_mitmdump(9101)
            mock_kill.assert_not_called()


def test_kill_stale_mitmdump_lsof_fails():
    """Should not crash if lsof raises an exception."""
    with patch("server.sources.proxy.subprocess.run", side_effect=OSError("lsof not found")):
        with patch("server.sources.proxy.os.kill") as mock_kill:
            # Should not raise
            ProxyAdapter._kill_stale_mitmdump(9101)
            mock_kill.assert_not_called()


# --------------------------------------------------------------------------
# state.json's proxy_status must reach "running" (#122)
# --------------------------------------------------------------------------
#
# It was written as "starting" at boot (server/main.py) and only ever changed
# again by the watchdog writing "crashed". Nothing wrote "running", although
# state.py's own annotation lists it as a valid value — so the state machine was
# `starting -> (crashed)` with the success transition missing.
#
# Invisible while every consumer was authenticated, because the *API* computes
# status live and was always right. The menu-bar app reads the unauthenticated
# state files on purpose (no API key), so it was the first thing to surface a
# proxy that had been "starting" for three days.


def _adapter():
    from server.sources.proxy import ProxyAdapter

    return ProxyAdapter(on_entry=lambda _e: None)


async def test_the_addon_started_event_marks_the_proxy_running(monkeypatch):
    written = {}
    monkeypatch.setattr("server.sources.proxy.update_state",
                        lambda **kw: written.update(kw))

    await _adapter()._handle_status_event({"type": "status", "event": "started"})
    assert written == {"proxy_status": "running"}


async def test_the_addon_stopped_event_marks_it_stopped(monkeypatch):
    written = {}
    monkeypatch.setattr("server.sources.proxy.update_state",
                        lambda **kw: written.update(kw))

    await _adapter()._handle_status_event({"type": "status", "event": "stopped"})
    assert written == {"proxy_status": "stopped"}


async def test_an_explicit_stop_writes_stopped_without_the_addon(monkeypatch):
    """A hard kill gives the addon no chance to emit its own `stopped`, and the
    state file would otherwise keep claiming the proxy is running."""
    written = {}
    monkeypatch.setattr("server.sources.proxy.update_state",
                        lambda **kw: written.update(kw))

    a = _adapter()
    await a.stop()
    assert written.get("proxy_status") == "stopped"


async def test_other_status_events_do_not_touch_proxy_status(monkeypatch):
    """`intercept_set` and friends share this handler; only lifecycle events
    should move the field."""
    written = {}
    monkeypatch.setattr("server.sources.proxy.update_state",
                        lambda **kw: written.update(kw))

    a = _adapter()
    await a._handle_status_event({"type": "status", "event": "intercept_set", "pattern": "~u x"})
    await a._handle_status_event({"type": "status", "event": "mocks_cleared"})
    assert written == {}


async def test_state_writes_never_block_the_event_loop(monkeypatch):
    """update_state() takes fcntl.LOCK_EX and does synchronous file I/O. Called
    inline it would stall every other coroutine behind whichever writer holds
    the lock, for a write nothing is waiting on."""

    loop_thread = __import__("threading").get_ident()
    seen_on = []

    def blocking_write(**_kw):
        seen_on.append(__import__("threading").get_ident())

    monkeypatch.setattr("server.sources.proxy.update_state", blocking_write)

    a = _adapter()
    await a._handle_status_event({"type": "status", "event": "started"})
    await a.stop()

    assert seen_on, "no state write happened"
    assert all(t != loop_thread for t in seen_on), (
        "update_state ran on the event loop thread; it must go through "
        "asyncio.to_thread"
    )


class TestTlsRejectionsAreKeptAsObservations:
    """#156 phase 1: record the event, claim nothing from it.

    Deliberately not written back to any device's recorded trust. Doing that
    here would let a single hostile client on the network mark a device
    untrusted; turning this into a `TrustClaim` is #149's job.
    """

    def _adapter(self):
        from server.sources.proxy import ProxyAdapter

        return ProxyAdapter()

    def _event(self, **kw):
        base = {"sni": "www.apple.com", "client_ip": "192.168.1.50",
                "error": "tlsv1 alert unknown ca", "timestamp": 1789342844.95}
        base.update(kw)
        return base

    def test_a_rejection_is_recorded_with_who_and_what_and_when(self):
        a = self._adapter()
        a._handle_tls_rejected(self._event())
        (entry,) = list(a._tls_rejections)
        assert entry.sni == "www.apple.com"
        assert entry.client_ip == "192.168.1.50"
        # The exact instant, not merely "some time this year". `startswith
        # ("2026-")` was satisfied by `now()`, so ignoring the event's own
        # timestamp -- the whole "when" -- passed.
        assert entry.first_at == "2026-09-13T23:40:44.950000+00:00", entry.first_at
        assert entry.last_at == entry.first_at

    def test_the_tls_alert_is_kept_verbatim(self):
        """The only thing separating "does not trust the CA" from "this app
        pins". `tls_failed_client` fires for both, and dropping the alert made
        them identical -- then the log asserted the first, sending someone to
        reinstall a certificate that was never the problem.
        """
        a = self._adapter()
        a._handle_tls_rejected(self._event(error="tlsv1 alert unknown ca"))
        assert list(a._tls_rejections)[0].alert == "tlsv1 alert unknown ca"

    def test_a_pinning_style_refusal_is_not_called_a_ca_problem(self, caplog):
        import logging

        a = self._adapter()
        with caplog.at_level(logging.WARNING):
            a._handle_tls_rejected(
                self._event(error="tlsv1 alert certificate unknown")
            )
        logged = " ".join(r.getMessage() for r in caplog.records)
        assert "certificate unknown" in logged, "the alert was not surfaced"
        assert "does not trust the mitmproxy CA" not in logged, (
            "a pinned app was reported as an untrusted CA"
        )

    def test_a_retrying_client_does_not_evict_other_devices(self):
        """One loop used to consume all 50 slots with copies of itself, and the
        single rejection from the device you were debugging was the casualty.
        """
        a = self._adapter()
        a._handle_tls_rejected(self._event(sni="ipad.example", client_ip="10.0.0.9"))
        for _ in range(200):
            a._handle_tls_rejected(self._event())

        by_ip = {e.client_ip: e for e in a._tls_rejections}
        assert "10.0.0.9" in by_ip, "the one-off rejection was evicted by a retry storm"
        assert by_ip["192.168.1.50"].count == 200
        assert len(a._tls_rejections) == 2

    def test_a_repeat_moves_to_the_end(self):
        """Updating in place left an actively retrying device leftmost, so the
        next 50 unique keys evicted the one seen most recently -- while its own
        `last_at` said it had just been seen."""
        a = self._adapter()
        a._handle_tls_rejected(self._event(sni="retrying", client_ip="10.0.0.1"))
        a._handle_tls_rejected(self._event(sni="quiet", client_ip="10.0.0.2"))
        a._handle_tls_rejected(self._event(sni="retrying", client_ip="10.0.0.1"))

        assert [e.sni for e in a._tls_rejections] == ["quiet", "retrying"], (
            "the most recently seen rejection was not newest-last"
        )

        # And it survives pressure, which is the consequence that matters.
        for i in range(60):
            a._handle_tls_rejected(self._event(sni=f"filler{i}", client_ip="9.9.9.9"))
            a._handle_tls_rejected(self._event(sni="retrying", client_ip="10.0.0.1"))
        assert any(e.sni == "retrying" for e in a._tls_rejections), (
            "a device still actively refusing was evicted"
        )

    def test_repeats_update_the_last_seen_time(self):
        a = self._adapter()
        a._handle_tls_rejected(self._event(timestamp=1789342844.0))
        a._handle_tls_rejected(self._event(timestamp=1789349999.0))
        (entry,) = list(a._tls_rejections)
        assert entry.first_at == "2026-09-13T23:40:44+00:00", entry.first_at
        assert entry.last_at == "2026-09-14T01:39:59+00:00", entry.last_at
        assert entry.count == 2

    def test_it_is_still_bounded(self):
        a = self._adapter()
        for i in range(120):
            a._handle_tls_rejected(self._event(sni=f"h{i}"))
        assert len(a._tls_rejections) == 50
        assert list(a._tls_rejections)[-1].sni == "h119", "newest must survive"

    def test_a_missing_timestamp_does_not_lose_the_event(self):
        a = self._adapter()
        a._handle_tls_rejected({"sni": "h", "client_ip": None})
        assert len(a._tls_rejections) == 1
        assert list(a._tls_rejections)[0].first_at

    def test_nothing_is_written_to_the_cert_record(self):
        """Asserted against the file, not a patched symbol.

        The first version patched `server.proxy.cert_state.update_cert_state`.
        That catches nothing if the writer does `from ... import
        update_cert_state` at module scope -- the dominant idiom here -- because
        the name is bound before the patch runs. Demonstrated: a verdict landed
        on disk and this test reported all-clear.
        """
        from server.proxy.cert_state import read_cert_state

        before = read_cert_state()
        a = self._adapter()
        a._handle_tls_rejected(self._event())
        assert read_cert_state() == before, (
            "phase 1 recorded a verdict; a hostile client could mark a device "
            "untrusted"
        )


class TestRejectionsDoNotOutliveTheirSubprocess:
    """The field says "since the proxy started", and `stop()` is not always
    what ended the last run.

    If mitmdump exits on its own, `_read_loop` falls out of its loop and sets
    `_running = False` without `stop()` ever running -- so `is_running` goes
    false, the 409 guard on `POST /proxy/start` passes, a fresh subprocess is
    spawned, and the dead one's rejections are reported against it. Which is
    precisely the "told about a problem you just fixed" case the clearing was
    added to prevent.
    """

    def _adapter(self):
        from server.sources.proxy import ProxyAdapter

        return ProxyAdapter()

    async def test_starting_clears_what_the_last_run_saw(self, monkeypatch):
        a = self._adapter()
        a._handle_tls_rejected({"sni": "www.apple.com", "client_ip": "1.2.3.4"})
        assert len(a._tls_rejections) == 1

        # Stand in for mitmdump so start() gets far enough to clear.
        async def fake_exec(*args, **kwargs):
            proc = MagicMock()
            proc.returncode = None
            proc.stdout = MagicMock()
            proc.stderr = MagicMock()
            proc.stdin = MagicMock()
            return proc

        monkeypatch.setattr(
            "asyncio.create_subprocess_exec", fake_exec,
        )
        # `start()` runs these before it reaches the mocked subprocess, and
        # they shell out for real: `_kill_stale_mitmdump` finds whatever holds
        # the proxy port and terminates it. Unmocked, this test killed the
        # developer's own running proxy on 9101 -- which it did, once.
        monkeypatch.setattr(a, "_find_mitmdump", lambda: "/fake/mitmdump")
        monkeypatch.setattr(a, "_kill_stale_mitmdump", MagicMock(return_value=None))
        monkeypatch.setattr(a, "_read_loop", AsyncMock())
        monkeypatch.setattr(a, "_drain_stderr", AsyncMock())
        await a.start()
        try:
            assert not a._tls_rejections, (
                "a new proxy run reported the previous run's rejections"
            )
        finally:
            a._running = False

    def test_stopping_clears_them_too(self):
        # The orderly path, which already worked -- kept so a fix to one does
        # not quietly become a replacement for the other.
        a = self._adapter()
        a._handle_tls_rejected({"sni": "h", "client_ip": "1.2.3.4"})
        import asyncio

        asyncio.run(a.stop())
        assert not a._tls_rejections


class TestTheWiringItself:
    """Two whole seams had no test: the addon->adapter dispatch, and the
    reporting.

    Both were provably dead-able -- renaming the dispatch branch to
    `tls_rejected_NEVER_MATCHES`, or deleting `tls_rejections=` from the API,
    left the entire suite green. The feature could ship doing nothing.
    """

    async def test_a_line_from_the_addon_reaches_the_store(self):
        """Driven through `_read_loop`, so the `msg_type` branch is exercised
        rather than the handler being called directly."""
        import json

        from server.sources.proxy import ProxyAdapter

        a = ProxyAdapter()
        line = json.dumps({
            "type": "tls_rejected", "sni": "www.apple.com",
            "client_ip": "192.168.1.50", "error": "tlsv1 alert unknown ca",
            "timestamp": 1789342844.95,
        }).encode() + b"\n"

        class _Stdout:
            def __aiter__(self):
                async def gen():
                    yield line
                return gen()

        proc = MagicMock()
        proc.stdout = _Stdout()
        a._process = proc
        a._running = True
        await a._read_loop()

        assert [e.sni for e in a._tls_rejections] == ["www.apple.com"], (
            "the addon emitted a rejection and the dispatch dropped it"
        )

    def test_proxy_status_reports_them(self):
        """The symptom #156 names is `proxy_status` saying nothing."""
        from unittest.mock import MagicMock as _MM

        from fastapi.testclient import TestClient

        from server.main import ServerConfig, create_app
        from server.sources.proxy import ProxyAdapter

        adapter = ProxyAdapter()
        adapter._handle_tls_rejected({
            "sni": "www.apple.com", "client_ip": "192.168.1.50",
            "error": "tlsv1 alert unknown ca",
        })

        app = create_app(
            config=ServerConfig(api_key="test-key-12345"),
            enable_oslog=False, enable_crash=False, enable_proxy=False,
        )
        app.state.device_controller = _MM()
        app.state.device_controller._active_udid = None
        app.state.proxy_adapter = adapter
        client = TestClient(app)
        r = client.get(
            "/api/v1/proxy/status",
            headers={"Authorization": "Bearer test-key-12345"},
        )
        assert r.status_code == 200, r.text
        reported = r.json().get("tls_rejections")
        assert reported, "a recorded rejection never reached proxy_status"
        assert reported[0]["sni"] == "www.apple.com"
        assert reported[0]["alert"] == "tlsv1 alert unknown ca"


async def test_a_start_on_a_live_querns_proxy_port_names_the_holder(monkeypatch):
    """#405: the holder is left running, so spawning would only fail to bind
    with an error naming neither it nor the way out (review on #895)."""
    from unittest.mock import AsyncMock

    a = ProxyAdapter(listen_port=9101)
    monkeypatch.setattr(a, "_find_mitmdump", lambda: "/usr/bin/mitmdump")
    monkeypatch.setattr(a, "_kill_stale_mitmdump", MagicMock(return_value=777))
    spawn = AsyncMock()
    monkeypatch.setattr("server.sources.proxy.asyncio.create_subprocess_exec", spawn)
    assert await a._spawn() is False
    spawn.assert_not_called()
    assert "pid 777" in a._error and "another port" in a._error


def test_kill_stale_mitmdump_asks_only_for_listeners():
    """`lsof -i :PORT` also matches a connection *to* that port on a remote
    host, so a mitmdump forwarding to :8080 read as holding local 8080 (review
    on #895)."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return MagicMock(returncode=1, stdout="")

    with patch("server.sources.proxy.subprocess.run", side_effect=run):
        assert ProxyAdapter._kill_stale_mitmdump(8080) is None
    assert calls[0][0] == "lsof" and "-sTCP:LISTEN" in calls[0], calls[0]
