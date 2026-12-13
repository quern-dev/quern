"""A web clear whose reply was lost is not a miss (#875).

The Web Inspector's clear empties the focused input and fires its `input` and
`change` events. When the page runs it and the reply is lost, the field may be
empty already; sending the clear again, or over a new connection, fires those
events a second time. So a clear with no answer is checked by reading the
field, and never sent again. Only a page that answered "nothing here" is a
miss that may be retried.
"""

from __future__ import annotations

import asyncio

import pytest

import server.device.web.webinspector as wi
from server.device.controller import DeviceController
from server.device.web.phone_webinspector import PhoneWebInspector
from server.device.web.webinspector import (
    _CLEAR_FOCUSED_JS,
    _FOCUSED_VALUE_JS,
    VISIBLE_S,
    SimulatorWebInspector,
)


class _Inspector:
    """A simulator inspector whose clear gives `outcomes` in turn, one per
    connection, and whose field reads `value`."""

    def __init__(self, log, outcome, value=None, pages=(1,)):
        self.log, self.outcome, self.value, self.page_ids = log, outcome, value, pages

    async def connected_applications(self):
        return [{"application_id": "PID:9", "bundle_id": "com.example.app"}]

    async def pages(self, app_id):
        return [{"page_id": p} for p in self.page_ids]

    async def on_screen(self, app_id, page_id):
        return True

    async def clear_focused_input(self, app_id, page_id):
        self.log.append(("clear", page_id))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def focused_input_value(self, app_id, page_id):
        self.log.append(("read", page_id))
        return self.value


def _ctrl(monkeypatch, outcome, value=None, pages=(1,)):
    ctrl = DeviceController()
    ctrl._is_android = lambda _u: False
    ctrl._is_physical = lambda _u: False
    log: list = []

    async def booted():
        return 1

    async def connected():
        return _Inspector(log, outcome, value, pages)

    async def close():
        log.append(("reconnect",))

    async def owner(_app_id):
        return "SIM"

    ctrl._booted_simulator_count = booted
    ctrl._connected_web_inspector = connected
    ctrl._close_web_inspector = close
    monkeypatch.setattr(wi, "simulator_udid_for_application", owner)
    return ctrl, log


async def test_an_unanswered_clear_that_emptied_the_field_counts(monkeypatch):
    ctrl, log = _ctrl(monkeypatch, None, value="")
    assert await ctrl._clear_web_input("SIM") is True
    assert log == [("clear", 1), ("read", 1)]


@pytest.mark.parametrize("value", ["still here", None], ids=["not empty", "unreadable"])
async def test_an_unanswered_clear_is_never_sent_again(monkeypatch, value):
    ctrl, log = _ctrl(monkeypatch, None, value=value)
    assert await ctrl._clear_web_input("SIM") is False
    assert log == [("clear", 1), ("read", 1)], "wrote the clear a second time"


@pytest.mark.parametrize(("value", "cleared"), [("", True), (None, False)])
async def test_a_clear_that_raised_after_sending_is_read_not_retried(monkeypatch, value,
                                                                    cleared):
    # CodeRabbit on #883: it was not retried, and not read either.
    ctrl, log = _ctrl(monkeypatch, wi.ConnectionLost("incomplete read"), value=value)
    assert await ctrl._clear_web_input("SIM") is cleared
    assert log == [("clear", 1), ("read", 1)]


async def test_an_unanswered_clear_asks_no_other_page(monkeypatch):
    ctrl, log = _ctrl(monkeypatch, None, value="x", pages=(1, 2))
    await ctrl._clear_web_input("SIM")
    assert ("clear", 2) not in log


async def test_a_definite_miss_is_still_retried_on_a_new_connection(monkeypatch):
    # The reconnect is for a dead long-lived connection; a page that said
    # "nothing focused" was sent nothing that acts.
    ctrl, log = _ctrl(monkeypatch, False)
    assert await ctrl._clear_web_input("SIM") is False
    assert log == [("clear", 1), ("reconnect",), ("clear", 1)]


# ------------------------------------------------- the simulator's inspector

def _sim(answers):
    inspector = SimulatorWebInspector.__new__(SimulatorWebInspector)
    sent: list = []

    async def evaluate(app_id, page_id, expression, timeout=None):
        sent.append((expression, timeout))
        return answers.pop(0)

    inspector.evaluate = evaluate
    return inspector, sent


@pytest.mark.parametrize(("answer", "outcome"), [
    ("cleared", True), ("not focused", False), ("not cleared", False), (None, None),
])
async def test_the_simulator_clear_tells_no_answer_from_a_miss(answer, outcome):
    inspector, _ = _sim([answer])
    assert await inspector.clear_focused_input("PID:9", 1) is outcome


async def test_reading_the_field_sends_no_clear():
    inspector, sent = _sim(["", False, None])
    assert await inspector.focused_input_value("PID:9", 1) == ""
    assert await inspector.focused_input_value("PID:9", 1) is None   # not an input
    assert await inspector.focused_input_value("PID:9", 1) is None   # no answer
    assert all(expr == _FOCUSED_VALUE_JS and t == VISIBLE_S for expr, t in sent)
    assert _CLEAR_FOCUSED_JS not in {expr for expr, _ in sent}


# ------------------------------------------------- the phone's

class _Session:
    def __init__(self, answers):
        self.answers, self.sent = answers, []

    async def runtime_evaluate(self, script, return_by_value=False):
        self.sent.append(script)
        return self.answers.pop(0)


def _phone(session):
    inspector = PhoneWebInspector.__new__(PhoneWebInspector)

    async def get(_app_id, _page_id):
        return session

    inspector._session = get
    return inspector


async def test_a_phone_page_with_no_session_was_sent_nothing():
    assert await _phone(None).clear_focused_input("PID:9", 1) is False


@pytest.mark.parametrize(("answer", "outcome"), [
    ("cleared", True), ("not focused", False), (None, None),
])
async def test_the_phone_clear_tells_no_answer_from_a_miss(answer, outcome):
    assert await _phone(_Session([answer])).clear_focused_input("PID:9", 1) is outcome


class _RaisingSession:
    async def runtime_evaluate(self, script, return_by_value=False):
        raise ConnectionResetError("the reply never came")


class _SilentSession:
    async def runtime_evaluate(self, script, return_by_value=False):
        await asyncio.sleep(60)


@pytest.mark.parametrize("session", [_RaisingSession(), _SilentSession()],
                         ids=["raised", "no reply"])
async def test_a_phone_clear_with_no_reply_is_unknown_not_a_miss(monkeypatch, session):
    # CodeRabbit on #883: a reply that never came ran into `bounded`'s 30 s
    # and ended the call as a miss, with no read.
    import server.device.web.phone_webinspector as pwi
    monkeypatch.setattr(pwi, "VISIBLE_S", 0.05)
    outcome = await asyncio.wait_for(_phone(session).clear_focused_input("PID:9", 1), 5)
    assert outcome is None


class _PhoneInspector:
    def __init__(self, value):
        self.value, self.log = value, []

    async def connected_applications(self):
        return [{"application_id": "PID:9", "bundle_id": "com.example.app"}]

    async def pages(self, app_id):
        return [{"page_id": 1}, {"page_id": 2}]

    async def clear_focused_input(self, app_id, page_id):
        self.log.append(("clear", page_id))
        return None

    async def focused_input_value(self, app_id, page_id):
        self.log.append(("read", page_id))
        return self.value


@pytest.mark.parametrize(("value", "cleared"), [("", True), ("still here", False)])
async def test_an_unanswered_phone_clear_is_read_and_asks_no_other_page(value, cleared):
    inspector = _PhoneInspector(value)
    assert await DeviceController._clear_on_phone(inspector) is cleared
    assert inspector.log == [("clear", 1), ("read", 1)]
