"""Checks in a #813 path: what makes a replay say bug or fixed (phase 3).

A check is a step that looks rather than acts. These drive the shape checks,
the verdict, the replay route reading checks against fake handlers, and the
`add_check` route that writes one into a recording -- never a real device.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server import principal as principal_mod
from server.api import actions as actions_api
from server.api import checks as checks_api
from server.api import landmarks as landmarks_api
from server.api import proxy as proxy_api
from server.api import recordings as recordings_api
from server.api import trace as trace_api
from server.models import AddCheckRequest
from server.recording import checks as checks_mod
from server.recording import path as path_mod
from server.recording import recorder as recording_mod
from server.recording import replay as replay_mod
from server.recording import steps as steps_mod
from tests import test_replays
from tests.test_replays import UDID, _controller, _path, _replay

#: The replay's faked handlers, shared with the phase 2 tests.
calls = test_replays.calls


def _check(check="element", condition="visible", **fields):
    base: dict = {"element": {"select": {"label": "Couldn't save"}},
            "screen": {"screen_name": "Error"},
            "app": {"bundle_id": "com.example.app"},
            "flow": {"flow": {"path_contains": "/save", "status_min": 500}}}
    base = base.get(check, {}) if isinstance(check, str) else {}
    return {"kind": "check", "check": check, "condition": condition, **base, **fields}


# -- the shape of a check ---------------------------------------------------------


class TestShape:
    @pytest.mark.parametrize("step", [
        _check(), _check(condition="value_equals", value="3"),
        _check("screen", "is"), _check("screen", "is_not", app="Probe"),
        _check("app", "not_running"), _check("flow", "seen"),
        _check(means="reached", timeout=0), _check(timeout=60),
        _check("flow", "not_seen", flow={"has_error": True}),
    ])
    def test_a_readable_check_has_nothing_wrong(self, step):
        assert checks_mod.malformed(step) == []

    @pytest.mark.parametrize("step, field", [
        (_check(check="pixels"), "check"),
        (_check(condition="is"), "condition"),
        (_check("screen", "visible"), "condition"),
        (_check(select={}), "select"),
        (_check(select={"label": "x", "x": 1}), "select"),
        (_check(select={"label": 3}), "select"),
        (_check(condition="value_contains"), "value"),
        (_check("screen", "is", screen_name=""), "screen_name"),
        (_check("app", "running", bundle_id=None), "bundle_id"),
        (_check("flow", "seen", flow={}), "flow"),
        (_check("flow", "seen", flow={"url": "x"}), "flow"),
        (_check("flow", "seen", flow={"status_min": True}), "flow"),
        (_check("flow", "seen", flow={"has_error": "yes"}), "flow"),
        (_check("flow", "seen", flow={"scheme": "ftp"}), "flow"),
        (_check("flow", "seen", flow={"scheme": "HTTP"}), "flow"),
        (_check("flow", "seen", flow={"scheme": 1}), "flow"),
        (_check(means="maybe"), "means"),
        (_check(timeout=61), "timeout"),
        (_check(timeout=True), "timeout"),
        (_check(timeout="5"), "timeout"),
        (_check(check=[]), "check"),
        (_check(condition=["visible"]), "condition"),
        (_check(means=["bug"]), "means"),
        (_check(select={"label": "a", "label_contains": "b"}), "select"),
        (_check(select={"label_prefix": "a", "label_contains": "b"}), "select"),
    ])
    def test_what_cannot_be_read_is_named_by_field(self, step, field):
        assert field in [f for f, _ in checks_mod.malformed(step)]

    def test_a_path_with_a_check_is_runnable_and_a_bad_one_refused_by_field(self):
        good = _path({"kind": "tap", "x": 1, "y": 2}, _check())
        assert replay_mod.check(good, {}, allow_gaps=False) == good["steps"]

        bad = _path(_check(condition="nope", select={"label": "secret-label"}))
        with pytest.raises(replay_mod.ReplayRefused) as e:
            replay_mod.check(bad, {}, allow_gaps=False)
        assert e.value.detail["malformed"][0]["field"] == "condition"
        assert "secret-label" not in json.dumps(e.value.detail)


# -- the verdict -------------------------------------------------------------------


def _read(*says, means="bug"):
    return [{"means": means, "says": s} for s in says]


class TestVerdict:
    BUGS = [_check(), _check("app", "not_running")]

    def test_no_bug_check_says_nothing(self):
        assert checks_mod.verdict([{"kind": "tap"}], []) is None
        reached = [_check(means="reached")]
        assert checks_mod.verdict(reached, _read("reached", means="reached")) is None

    def test_any_bug_held_is_bug_even_if_the_rest_never_ran(self):
        assert checks_mod.verdict(self.BUGS, _read("bug")) == "bug"
        assert checks_mod.verdict(self.BUGS, _read("fixed", "bug")) == "bug"

    def test_fixed_only_when_every_bug_check_was_read_as_fixed(self):
        assert checks_mod.verdict(self.BUGS, _read("fixed", "fixed")) == "fixed"
        assert checks_mod.verdict(self.BUGS, _read("fixed")) == "inconclusive"
        assert checks_mod.verdict(self.BUGS, _read("fixed", "unknown")) == "inconclusive"
        assert checks_mod.verdict(self.BUGS, []) == "inconclusive"

    @pytest.mark.parametrize("held, means, says", [
        (True, "bug", "bug"), (False, "bug", "fixed"), (None, "bug", "unknown"),
        (True, "reached", "reached"), (False, "reached", "not_reached"),
        (None, "reached", "unknown"),
    ])
    def test_what_a_reading_says(self, held, means, says):
        assert checks_mod.says({"means": means}, held) == says


class _Store:
    """The flow store: the flows a query in the window returns, as given."""

    def __init__(self, flows=()):
        self.flows = [SimpleNamespace(**{"simulator_udid": None, "device_id": "", **f})
                      for f in flows]
        self.asked = []

    async def query(self, params, allowed):
        self.asked.append(params)
        return list(self.flows), len(self.flows)


def _proxied(flows=(), running=True):
    """A request whose proxy is running (or not) over a store of these flows."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        proxy_adapter=SimpleNamespace(is_running=running), flow_store=_Store(flows),
        landmark_registry=None)))


# -- checks in a replay --------------------------------------------------------------


class TestInAReplay:
    async def test_an_element_that_shows_the_bug_says_bug(self, calls, monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": True, "element": {
                "type": "TextField", "label": "Note", "value": "hunter2"}}))
        result, _ = await _replay(_controller(), path=_path(
            {"kind": "tap", "x": 1, "y": 2}, _check(timeout=3)))

        assert result["verdict"] == "bug" and result["outcome"] == "passed"
        (row,) = result["checks"]
        assert (row["n"], row["held"], row["says"]) == (2, True, "bug")
        assert result["results"][1]["status"] == "bug"
        name, body = calls[-1]
        assert name == "wait_for_element"
        assert body["condition"] == "visible" and body["timeout"] == 3
        assert body["label"] == "Couldn't save"
        # A text field's value is what was typed: never in the answer.
        assert "hunter2" not in json.dumps(result)

    async def test_a_check_with_no_timeout_waits_its_own_default_not_wait_s(self, calls):
        """wait_s is how long an action waits for its element; a wait_s of 0
        would read a bug that takes a moment to show as fixed."""
        await _replay(_controller(), path=_path(_check()), wait_s=0)
        assert calls[-1][1]["timeout"] == checks_mod.DEFAULT_TIMEOUT

    async def test_the_bug_gone_says_fixed(self, calls, monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": False, "last_state": None}))
        result, _ = await _replay(_controller(), path=_path(_check()))
        assert result["verdict"] == "fixed"
        assert result["checks"][0]["says"] == "fixed"

    async def test_a_check_that_could_not_read_is_inconclusive_not_fixed(
            self, calls, monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", HTTPException(status_code=503, detail="no reader")))
        result, _ = await _replay(_controller(), path=_path(_check()))
        assert result["verdict"] == "inconclusive"
        assert result["checks"][0]["held"] is None
        assert "503" in result["checks"][0]["why"]

    async def test_diverging_before_the_check_is_inconclusive(self, calls, monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "tap_element", calls.fake(
            "tap_element", {"status": "not_found"}))
        result, _ = await _replay(_controller(), path=_path(
            {"kind": "tap_element", "select": {"label": "Go"}}, _check()), wait_s=0)
        assert result["outcome"] == "diverged"
        assert result["verdict"] == "inconclusive" and result["checks"] == []

    async def test_a_checkpoint_not_reached_stops_before_the_bug_check(
            self, calls, monkeypatch):
        """Without it, a replay on the wrong screen finds no error there and
        says fixed."""
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": False}))
        result, _ = await _replay(_controller(), path=_path(
            _check(means="reached", select={"label": "Compose"}), _check()))

        assert result["outcome"] == "diverged" and result["verdict"] == "inconclusive"
        assert result["divergence"]["n"] == 1
        assert "checkpoint did not hold" in result["divergence"]["reason"]
        assert [n for n, _ in calls] == ["wait_for_element"]
        assert result["screenshot_url"]

    async def test_a_checkpoint_reached_goes_on(self, calls):
        result, _ = await _replay(_controller(), path=_path(
            _check(means="reached"), _check()))
        assert [c["says"] for c in result["checks"]] == ["reached", "bug"]
        assert result["verdict"] == "bug"

    async def test_an_app_check_reads_whether_it_runs(self, calls):
        controller = _controller(app_running=AsyncMock(return_value=False))
        result, _ = await _replay(controller, path=_path(
            _check("app", "not_running", timeout=0)))
        assert result["verdict"] == "bug"
        controller.app_running.assert_awaited_with(UDID, "com.example.app")

    async def test_an_app_that_cannot_be_asked_is_inconclusive_not_fixed(self, calls):
        from server.device.controller import DeviceError

        controller = _controller(app_running=AsyncMock(side_effect=DeviceError("no tunnel")))
        result, _ = await _replay(controller, path=_path(_check("app", "not_running")))
        assert result["checks"][0]["held"] is None
        assert "no tunnel" in result["checks"][0]["why"]
        assert result["verdict"] == "inconclusive"

    async def test_a_bug_gone_after_skipped_gaps_is_not_fixed(self, calls, monkeypatch):
        """The gesture the replay skipped may be what made the bug."""
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": False}))
        gap = {"at": "2026-12-02T10:00:01.500000+00:00", "action": "gesture",
               "why": "this action has no replay step"}
        result, _ = await _replay(_controller(), allow_gaps=True, path=_path(
            {"kind": "tap", "x": 1, "y": 2}, _check(), complete=False, gaps=[gap]))
        assert result["gaps_passed"] and result["checks"][0]["after_gaps"] == 1
        assert result["checks"][0]["says"] == "fixed"
        assert result["verdict"] == "inconclusive"

    async def test_a_bug_shown_after_skipped_gaps_is_still_bug(self, calls):
        gap = {"at": "2026-12-02T10:00:01.500000+00:00", "action": "gesture",
               "why": "this action has no replay step"}
        result, _ = await _replay(_controller(), allow_gaps=True, path=_path(
            {"kind": "tap", "x": 1, "y": 2}, _check(), complete=False, gaps=[gap]))
        assert result["verdict"] == "bug"

    async def test_an_app_read_that_never_answers_is_bounded_and_inconclusive(
            self, calls, monkeypatch):
        import asyncio

        async def hang(udid, bundle_id):
            await asyncio.sleep(3600)
        monkeypatch.setattr(checks_api, "READ_S", 0.05)
        result, _ = await _replay(_controller(app_running=hang), path=_path(
            _check("app", "not_running", timeout=0)))
        assert result["checks"][0]["held"] is None
        assert "did not say" in result["checks"][0]["why"]
        assert result["verdict"] == "inconclusive"

    async def test_an_app_still_running_waits_out_its_timeout_then_says_fixed(self, calls):
        controller = _controller(app_running=AsyncMock(return_value=True))
        result, _ = await _replay(controller, path=_path(
            _check("app", "not_running", timeout=0.6)))
        assert result["verdict"] == "fixed"
        assert controller.app_running.await_count >= 2


class TestScreenAndFlowChecks:
    async def test_a_screen_check_with_no_knowledge_base_is_refused_before_anything_runs(
            self, calls):
        with pytest.raises(HTTPException) as e:
            await _replay(_controller(), path=_path(
                {"kind": "tap", "x": 1, "y": 2}, _check("screen", "is")))
        assert e.value.status_code == 400
        assert e.value.detail["checks"] == [{"step": 2, "check": "screen", "problem":
                                             "no knowledge base is loaded: load_landmarks first"}]
        assert calls == []

    async def test_a_flow_check_with_the_proxy_stopped_is_refused(self, calls, monkeypatch):
        monkeypatch.setattr(trace_api, "_proxy_is_running", lambda request: False)
        with pytest.raises(HTTPException) as e:
            await _replay(_controller(), path=_path(_check("flow", "seen")))
        assert e.value.status_code == 400
        assert "proxy" in e.value.detail["checks"][0]["problem"]

    async def test_a_flow_is_looked_for_from_the_replays_start_on_this_simulator(
            self, calls, monkeypatch):
        seen = []

        async def wait(request, body):
            seen.append(body)
            return {"matched": True, "flow": {"id": "f1", "request": {
                "method": "POST", "url": "https://api.example.com/save"},
                "response": {"status_code": 500}}}
        monkeypatch.setattr(trace_api, "_proxy_is_running", lambda request: True)
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        before = datetime.now(UTC)
        result, _ = await _replay(_controller(), path=_path(_check("flow", "seen")))

        assert result["verdict"] == "bug"
        assert result["checks"][0]["seen"]["status"] == 500
        (body,) = seen
        assert body.since >= before and body.simulator_udid == UDID
        assert (body.path_contains, body.status_min) == ("/save", 500)

    @pytest.mark.parametrize("answer, condition, held", [
        ({"matched": False}, "not_seen", True),
        ({"matched": False}, "seen", False),
        # Evicted in the window: absence cannot be told either way.
        ({"matched": False, "truncated": True}, "not_seen", None),
        ({"matched": False, "truncated": True}, "seen", None),
    ])
    async def test_a_flow_not_seen(self, monkeypatch, answer, condition, held):
        async def wait(request, body):
            return answer
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        out = await checks_api.read(_proxied(), _controller(), UDID,
                                    _check("flow", condition), 0, datetime.now(UTC))
        assert out["held"] is held

    @pytest.mark.parametrize("condition", ["seen", "not_seen"])
    async def test_a_proxy_stopped_by_the_end_is_no_answer(self, monkeypatch, condition):
        """The store outlives the proxy: a wait after a stop finds nothing."""
        async def wait(request, body):
            return {"matched": False}
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        out = await checks_api.read(_proxied(running=False), _controller(), UDID,
                                    _check("flow", condition), 0, datetime.now(UTC))
        assert out["held"] is None and "proxy stopped" in out["why"]

    @pytest.mark.parametrize("condition", ["seen", "not_seen"])
    async def test_a_match_on_a_phone_is_no_answer(self, monkeypatch, condition):
        """Its flows are not told apart here: the match may be another
        device's, so neither bug nor fixed rests on it."""
        async def wait(request, body):
            assert body.simulator_udid is None and body.device_serial is None
            return {"matched": True}
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        out = await checks_api.read(SimpleNamespace(), _controller(_is_physical=lambda u: True),
                                    UDID, _check("flow", condition), 0, datetime.now(UTC))
        assert out["held"] is None and "another device" in out["why"]

    async def test_no_match_on_a_phone_is_an_answer(self, monkeypatch):
        async def wait(request, body):
            return {"matched": False}
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        out = await checks_api.read(_proxied(), _controller(_is_physical=lambda u: True),
                                    UDID, _check("flow", "seen"), 0, datetime.now(UTC))
        assert out["held"] is False

    async def test_https_not_seen_is_not_no_request(self, monkeypatch):
        """A simulator passed through (#354) or not trusting the CA shows no
        HTTPS at all, which reads exactly like an app making no requests."""
        async def wait(request, body):
            return {"matched": False, "simulator_tls_note": "passed through: untrusted CA"}
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        out = await checks_api.read(_proxied(), _controller(), UDID,
                                    _check("flow", "seen"), 0, datetime.now(UTC))
        assert out["held"] is None and "passed through" in out["why"]

    @pytest.mark.parametrize("scheme, held", [
        # The proxy sees plain http whether or not the simulator trusts the
        # CA, so its absence is an answer (#850).
        ("http", False),
        ("https", None),
        (None, None),
    ])
    @pytest.mark.parametrize("note", ["passthrough_note", "rejection_note"])
    async def test_plain_http_not_seen_is_an_answer_on_a_passed_through_simulator(
            self, monkeypatch, scheme, held, note):
        """Through the real wait_for_flow and store: a simulator whose HTTPS is
        passed through (or failing) reads no-request as could-not-tell, except
        for a check that can only match http."""
        from server.proxy import sim_tls
        from server.proxy.flow_store import FlowStore
        for name in ("passthrough_note", "rejection_note"):
            monkeypatch.setattr(sim_tls, name, lambda app, udid, name=name: (
                "passed through" if name == note and udid == UDID else None))
        request = _proxied()
        request.app.state.flow_store = FlowStore()
        flow = {"path_contains": "/save"} | ({"scheme": scheme} if scheme else {})
        out = await checks_api.read(request, _controller(), UDID,
                                    _check("flow", "seen", flow=flow), 0, datetime.now(UTC))
        assert out["held"] is held
        assert ("why" in out) is (held is None)

    async def test_a_scheme_narrows_the_match(self, monkeypatch):
        """An https request is not a match for an http check, so it neither
        says bug nor makes the absence unreadable."""
        from server.models import FlowRecord, FlowRequest, FlowResponse
        from server.proxy import sim_tls
        from server.proxy.flow_store import FlowStore
        monkeypatch.setattr(sim_tls, "passthrough_note", lambda app, udid: "passed through")
        monkeypatch.setattr(sim_tls, "rejection_note", lambda app, udid: None)
        request = _proxied()
        request.app.state.flow_store = store = FlowStore()
        since = datetime.now(UTC)
        await store.add(FlowRecord(
            id="f1", timestamp=datetime.now(UTC), simulator_udid=UDID,
            request=FlowRequest(method="GET", url="https://api.example.com/save",
                                host="api.example.com", path="/save"),
            response=FlowResponse(status_code=500, reason="")))
        http = await checks_api.read(request, _controller(), UDID, _check(
            "flow", "seen", flow={"path_contains": "/save", "scheme": "http"}), 0, since)
        https = await checks_api.read(request, _controller(), UDID, _check(
            "flow", "seen", flow={"path_contains": "/save", "scheme": "https"}), 0, since)
        assert http["held"] is False and http["seen"]["matched"] is False
        assert https["held"] is True, https
        assert https["seen"]["flow_id"] == "f1"

    @pytest.mark.parametrize("others, held", [
        ([{"simulator_udid": None, "device_id": ""}], None),
        ([{"simulator_udid": "OTHER-SIM", "device_id": ""}], False),
        # Another device's match first must not hide an unattributed one.
        ([{"simulator_udid": "OTHER-SIM", "device_id": ""},
          {"simulator_udid": None, "device_id": ""}], None),
        ([], False),
    ])
    async def test_a_match_no_device_was_put_to_is_no_answer(self, monkeypatch, others,
                                                              held):
        async def wait(request, body):
            assert body.simulator_udid == UDID
            return {"matched": False}
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        request = _proxied(others)
        since = datetime.now(UTC)
        out = await checks_api.read(request, _controller(), UDID, _check("flow", "seen"),
                                    0, since)
        assert out["held"] is held
        (asked,) = request.app.state.flow_store.asked
        assert asked.since == since and asked.path_contains == "/save"
        assert asked.simulator_udid is None

    async def test_a_screen_known_by_its_url_not_matched_is_no_answer(self, monkeypatch):
        from server.models import Landmark, ScreenLandmarks

        async def identify(request, body):
            return {"matched": None, "confidence": "none"}
        monkeypatch.setattr(landmarks_api, "identify_screen", identify)
        # Built here, not in the lambda: an invalid one raised inside the
        # read reads as "could not tell", and the test passed on that.
        screens = [
            ScreenLandmarks(screen="Error", landmarks=[Landmark(web_url_contains="/error")]),
            ScreenLandmarks(screen="Home", landmarks=[Landmark(element="Button", label="H")])]
        registry = SimpleNamespace(all_screens=lambda app: screens)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            landmark_registry=registry)))
        out = await checks_api.read(request, _controller(), UDID,
                                    _check("screen", "is", screen_name="Error"), 0,
                                    datetime.now(UTC))
        assert out["held"] is None and "URL" in out["why"]
        native = await checks_api.read(request, _controller(), UDID,
                                       _check("screen", "is", screen_name="Home"), 0,
                                       datetime.now(UTC))
        assert native["held"] is False

    @pytest.mark.parametrize("answers, condition, held", [
        ([{"matched": "Error", "confidence": "exact"}], "is", True),
        ([{"matched": "Home", "confidence": "exact"}], "is", False),
        ([{"matched": None, "confidence": "none"}], "is_not", True),
        ([{"matched": "Error", "confidence": "exact"}], "is_not", False),
        ([{"matched": "Home", "confidence": "ambiguous", "ambiguous_with": ["Error"]}],
         "is", None),
        ([{"matched": None, "error": "no_landmarks_loaded"}], "is", None),
        # Waits for the screen to arrive.
        ([{"matched": "Home", "confidence": "exact"},
          {"matched": "Error", "confidence": "exact"}], "is", True),
    ])
    async def test_a_screen_check(self, monkeypatch, answers, condition, held):
        it = iter(answers)
        last = answers[-1]

        async def identify(request, body):
            return dict(next(it, last))
        monkeypatch.setattr(landmarks_api, "identify_screen", identify)
        monkeypatch.setattr(checks_api, "POLL_S", 0.01)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            landmark_registry=None)))
        out = await checks_api.read(request, _controller(), UDID,
                                    _check("screen", condition),
                                    0.05 if len(answers) > 1 else 0, datetime.now(UTC))
        assert out["held"] is held


# -- add_check ---------------------------------------------------------------------


def _rec(tmp_path, *, state="recording", kinds=None, principal="owner", rid="rec_aaaaaaaaaaaa"):
    return SimpleNamespace(
        id=rid, udid=UDID, state=state, dir=tmp_path, warnings=[], principal=principal,
        started_at=datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        filters=SimpleNamespace(kinds=kinds or recording_mod.KINDS))


def _manager(*recs):
    manager = recording_mod.RecordingManager.__new__(recording_mod.RecordingManager)
    manager._recordings = {r.id: r for r in recs}
    return manager


@pytest.fixture
def entries(monkeypatch):
    """The action entries written, by name, with their step."""
    out = []

    def write(logger, name, **kw):
        out.append((name, kw.get("outcome"), kw.get("step")))
    monkeypatch.setattr(actions_api.logging_ext, "action", write)
    return out


async def _add(manager, controller, rid="rec_aaaaaaaaaaaa", **body):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        recordings=manager, device_controller=controller, landmark_registry=None)))
    return await recordings_api.add_check(request, rid, AddCheckRequest(**body))


class TestAddCheck:
    async def test_a_check_that_shows_the_bug_is_written_into_the_recording(
            self, tmp_path, calls, entries):
        rec = _rec(tmp_path)
        other = _rec(tmp_path, rid="rec_bbbbbbbbbbbb")
        out = await _add(_manager(rec, other), _controller(), check="element",
                         condition="visible", label="Couldn't save", timeout=2)

        assert out["reading"]["says"] == "bug"
        assert out["step"] == {"kind": "check", "v": steps_mod.STEP_VERSION,
                               "check": "element", "condition": "visible",
                               "select": {"label": "Couldn't save"}, "means": "bug",
                               "timeout": 2}
        assert out["recordings"] == [rec.id, other.id]
        assert entries[-1] == ("add_check", "ok", out["step"])

    async def test_one_that_reads_fixed_now_is_refused_and_writes_no_step(
            self, tmp_path, calls, entries, monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": False}))
        with pytest.raises(HTTPException) as e:
            await _add(_manager(_rec(tmp_path)), _controller(), check="element",
                       condition="visible", label="Typo")
        assert e.value.status_code == 409
        assert "could never say bug" in e.value.detail["reason"]
        assert entries[-1][0] == "add_check" and entries[-1][2] is None

    async def test_record_anyway_writes_it_as_it_is(self, tmp_path, calls, entries,
                                                    monkeypatch):
        from server.api import device_ui
        monkeypatch.setattr(device_ui, "wait_for_element", calls.fake(
            "wait_for_element", {"matched": False}))
        out = await _add(_manager(_rec(tmp_path)), _controller(), check="element",
                         condition="visible", label="Later", record_anyway=True)
        assert out["reading"]["says"] == "fixed"
        assert entries[-1][2] == out["step"]

    async def test_a_flow_check_looks_from_the_recordings_start(
            self, tmp_path, calls, entries, monkeypatch):
        seen = []

        async def wait(request, body):
            seen.append(body)
            return {"matched": True}
        monkeypatch.setattr(trace_api, "_proxy_is_running", lambda request: True)
        monkeypatch.setattr(proxy_api, "wait_for_flow", wait)
        rec = _rec(tmp_path)
        await _add(_manager(rec), _controller(), check="flow", condition="seen",
                   flow={"path_contains": "/save"})
        assert seen[0].since == rec.started_at

    @pytest.mark.parametrize("body, code, says", [
        ({"check": "element", "condition": "visible"}, 400, "select"),
        ({"check": "app", "condition": "crashed", "bundle_id": "x"}, 400, "condition"),
        ({"check": "flow", "condition": "seen",
          "flow": {"path_contains": "/cb?token=abcdefgh123"}}, 400, "secret"),
        ({"check": "element", "condition": "value_equals", "label": "x",
          "value": "https://x.example/?access_token=abc"}, 400, "secret"),
        ({"check": "screen", "condition": "is", "screen_name": "Error"}, 409,
         "knowledge base"),
    ])
    async def test_refused_before_it_is_read(self, tmp_path, calls, entries, body, code,
                                             says):
        with pytest.raises(HTTPException) as e:
            await _add(_manager(_rec(tmp_path)), _controller(), **body)
        assert e.value.status_code == code
        assert says in json.dumps(e.value.detail)
        assert '"step": null' not in json.dumps(e.value.detail)
        assert calls == []
        assert "abc" not in json.dumps(e.value.detail)

    async def test_text_typed_in_the_recording_is_never_in_a_check(
            self, tmp_path, calls, entries):
        (tmp_path / recording_mod.PARAMS).write_text(json.dumps({
            "TEXT_1": {"ref": "v-1", "value": "hunter2"},
            "TEXT_2": {"ref": "v-2", "value": "3"}}))
        rec = _rec(tmp_path)
        for value in ("hunter2", "pw: hunter2!"):
            with pytest.raises(HTTPException) as e:
                await _add(_manager(rec), _controller(), check="element",
                           condition="value_contains", label="Password", value=value,
                           record_anyway=True)
            assert e.value.status_code == 400 and "typed" in e.value.detail
            assert "hunter2" not in json.dumps(e.value.detail)
        # A short typed value is refused only whole: "3" is in "13 items".
        out = await _add(_manager(rec), _controller(), check="element",
                         condition="value_equals", label="Count", value="13 items")
        assert out["step"]["value"] == "13 items"
        assert calls and not any(step for _, _, step in entries[:-1])

    async def test_text_typed_in_another_recording_of_the_device_is_refused_too(
            self, tmp_path, calls, entries):
        """Kept only in that recording's params, and maybe on screen now."""
        mine, theirs = tmp_path / "mine", tmp_path / "theirs"
        mine.mkdir()
        theirs.mkdir()
        (theirs / recording_mod.PARAMS).write_text(json.dumps({
            "TEXT_1": {"ref": "v-1", "value": "hunter2"}}))
        rec = _rec(mine)
        other = SimpleNamespace(**{**vars(_rec(theirs, rid="rec_bbbbbbbbbbbb")),
                                   "state": "stopped"})
        elsewhere = SimpleNamespace(**{**vars(_rec(tmp_path, rid="rec_cccccccccccc")),
                                       "udid": "OTHER-DEVICE"})
        with pytest.raises(HTTPException) as e:
            await _add(_manager(rec, other, elsewhere), _controller(), check="element",
                       condition="value_equals", label="Password", value="hunter2")
        assert e.value.status_code == 400 and "hunter2" not in json.dumps(e.value.detail)
        assert calls == []

    async def test_typed_values_that_cannot_be_read_refuse_the_check(
            self, tmp_path, calls, entries):
        (tmp_path / recording_mod.PARAMS).write_text("{not json")
        with pytest.raises(HTTPException) as e:
            await _add(_manager(_rec(tmp_path)), _controller(), check="element",
                       condition="visible", label="x")
        assert e.value.status_code == 409 and "could not be read" in e.value.detail
        assert calls == []

    async def test_a_recording_stopped_while_the_check_is_read_writes_nothing(
            self, tmp_path, calls, entries, monkeypatch):
        from server.api import device_ui

        rec = _rec(tmp_path)

        async def wait(request, body):
            rec.state = "stopped"
            return {"matched": True}
        monkeypatch.setattr(device_ui, "wait_for_element", wait)
        with pytest.raises(HTTPException) as e:
            await _add(_manager(rec), _controller(), check="element",
                       condition="visible", label="x")
        assert e.value.status_code == 409 and "stopped while" in e.value.detail
        assert entries[-1][0] == "add_check" and entries[-1][2] is None

    @pytest.mark.parametrize("rec_kw, code", [
        ({"state": "stopped"}, 409),
        ({"kinds": frozenset({"flows"})}, 409),
        ({"principal": "client:someone-else"}, 404),
    ])
    async def test_only_a_running_recording_of_actions_the_caller_owns(
            self, tmp_path, calls, entries, rec_kw, code):
        token = principal_mod.set_principal(principal_mod.client("me"))
        try:
            rec = _rec(tmp_path, **{"principal": "client:me", **rec_kw})
            with pytest.raises(HTTPException) as e:
                await _add(_manager(rec), _controller(), check="element",
                           condition="visible", label="x")
        finally:
            principal_mod.reset_principal(token)
        assert e.value.status_code == code
        assert calls == []


# -- the path carries it -------------------------------------------------------------


class TestInThePath:
    def test_a_written_check_is_a_step_of_the_exported_path(self, tmp_path):
        def line(action, at, step=None, category="device.action"):
            data = {"id": action, "timestamp": f"2026-12-02T10:00:{at}+00:00",
                    "message": action, "source": "server", "action": action,
                    "outcome": "ok", "udid": UDID, "category": category}
            if step:
                data["step"] = step
            return recording_mod._line("action", data)

        check = steps_mod.step("check", check="element", condition="visible",
                               select={"label": "Couldn't save"}, means="bug", timeout=5)
        (tmp_path / recording_mod.EVENTS).write_text("\n".join([
            recording_mod._line("started", recording_id="rec_x", udid=UDID),
            line("tap", "01", steps_mod.step("tap", x=1, y=2)),
            line("wait_for_element", "02", category="device.read"),
            line("add_check", "03", check, category="recording"),
            recording_mod._line("stopped")]) + "\n")

        path = path_mod.export(tmp_path)
        assert [s["kind"] for s in path["steps"]] == ["tap", "check"]
        assert path["complete"] is True
        assert replay_mod.check(path, {}, allow_gaps=False)[1]["check"] == "element"


# -- whether the app is running, on each kind of device ------------------------------


class TestAppRunning:
    @pytest.mark.parametrize("stdout, pid", [
        ("quern-rc=1\n", None), ("1234\nquern-rc=0\n", 1234),
        ("1234 5678\nquern-rc=0\n", 1234)])
    async def test_android_reads_pidof(self, stdout, pid):
        from server.device.android.adb import AdbBackend

        adb = AdbBackend()
        adb._run_adb_for_device = AsyncMock(return_value=(stdout, ""))
        assert await adb.running_pid("emulator-5554", "com.x") == pid
        assert "pidof com.x; echo quern-rc=$?" in adb._run_adb_for_device.await_args.args

    @pytest.mark.parametrize("stdout, stderr", [
        ("quern-rc=127\n", "pidof: not found"),   # no pidof
        ("quern-rc=1\n", "permission denied"),
        ("", ""),                                  # the shell said nothing at all
        ("/system/bin/sh: denied\nquern-rc=0\n", ""),
        ("quern-rc=0\n", ""),
        ("1234\n", ""),                           # cut off before its exit code
    ])
    async def test_android_could_not_ask_is_not_stopped(self, stdout, stderr):
        from server.device.android.adb import AdbBackend
        from server.device.controller import DeviceError

        adb = AdbBackend()
        adb._run_adb_for_device = AsyncMock(return_value=(stdout, stderr))
        with pytest.raises(DeviceError):
            await adb.running_pid("emulator-5554", "com.x")

    @pytest.mark.parametrize("kind, running", [("android", True), ("device", True),
                                               ("simulator", False)])
    async def test_each_kind_asks_its_own_backend(self, kind, running):
        from server.device.controller import DeviceController

        apps = SimpleNamespace(app_url=AsyncMock(return_value="/var/x.app"),
                               running_pids=AsyncMock(return_value=[7] if running else []))
        fake = SimpleNamespace(
            _is_android=lambda u: kind == "android", _is_physical=lambda u: kind == "device",
            adb=SimpleNamespace(running_pid=AsyncMock(return_value=7)),
            _apps=AsyncMock(return_value=apps),
            simctl=SimpleNamespace(running_pid=AsyncMock(return_value=None)))
        assert await DeviceController.app_running(fake, "U", "com.x") is running

    async def test_a_phone_app_not_installed_is_not_running(self):
        from server.device.controller import DeviceController

        apps = SimpleNamespace(app_url=AsyncMock(return_value=None), running_pids=AsyncMock())
        fake = SimpleNamespace(_is_android=lambda u: False, _is_physical=lambda u: True,
                               _apps=AsyncMock(return_value=apps))
        assert await DeviceController.app_running(fake, "U", "com.x") is False
        apps.running_pids.assert_not_awaited()


class TestAddCheckDeviceAccess:
    async def test_a_device_another_session_holds_is_refused_before_any_read(
            self, tmp_path, calls, entries, monkeypatch):
        """The recording is addressed by id, so its device never reaches the
        access middleware: the route checks it (as recording_keyframe does)."""
        from server import device_access

        def held(udid):
            assert udid == UDID
            raise HTTPException(status_code=423, detail="held by another session")
        monkeypatch.setattr(device_access, "check", held)
        with pytest.raises(HTTPException) as e:
            await _add(_manager(_rec(tmp_path)), _controller(), check="element",
                       condition="visible", label="x")
        assert e.value.status_code == 423
        assert calls == []
