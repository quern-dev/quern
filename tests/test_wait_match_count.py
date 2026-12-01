"""`wait_for_element` says how many elements matched (#816).

With Settings' search open the root's rows are still in the tree behind the
results, so a wait on "General" matched the copy under the overlay and
answered `matched: true` with nothing to say there were two. The first match
in tree order is still the one judged; `match_count` says it was one of
several, as `get_element_state`'s answer does.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest

from server.models import WaitCondition
from tests.test_wait_probe_when_needed import SIM, _controller, _row, _Sim


@pytest.fixture(autouse=True)
def _no_screenshot():
    with patch("server.device.controller_ui._capture_screenshot",
               AsyncMock(return_value=None)):
        yield


async def _wait(ctrl, condition=WaitCondition.EXISTS, timeout=0.3, **kw):
    result, _ = await ctrl.wait_for_element(
        condition=condition, timeout=timeout, interval=0.05, udid=SIM, **kw)
    return result


TWO = [_row("General", 100, "general-a"), _row("General", 400, "general-b")]


async def test_a_match_of_several_says_how_many():
    result = await _wait(_controller(_Sim(static=TWO, probed=[])), label="General")
    assert result["matched"] is True
    assert result["match_count"] == 2
    assert result["element"]["identifier"] == "general-a", "the first in tree order"


async def test_a_single_match_carries_no_count():
    result = await _wait(_controller(_Sim(static=TWO[:1], probed=[])), label="General")
    assert result["matched"] is True and "match_count" not in result


async def test_a_timed_out_wait_on_several_says_how_many():
    """Found, but never in the state asked for: the count is part of what the
    caller needs to know about why."""
    result = await _wait(_controller(_Sim(static=TWO, probed=[])), label="General",
                         condition=WaitCondition.VALUE_EQUALS, value="never")
    assert result["matched"] is False
    assert result["match_count"] == 2


async def test_an_absence_carries_no_count():
    result = await _wait(_controller(_Sim(static=[], probed=[])), label="General",
                         condition=WaitCondition.NOT_EXISTS)
    assert result["matched"] is True and "match_count" not in result


async def test_the_count_is_of_the_read_that_matched():
    """A match in the static tree is judged without probing (#196), and the
    count is of that read: a tab only probing finds is not counted. Probing
    to count would add ~3 s to every wait, so the docs say this instead
    (CodeRabbit on #833). Pinned so a change to it is a decision."""
    sim = _Sim(static=TWO[:1], probed=[_row("General", 800, "general-tab")])
    result = await _wait(_controller(sim), label="General")
    assert result["matched"] is True and "match_count" not in result
    assert sim.calls == [False], "a static match is answered without probing"


async def test_a_wait_that_had_to_probe_counts_the_probed_read():
    """When the static read missed, the probed read is the one judged, and
    it counts everything it holds."""
    sim = _Sim(static=[], probed=[_row("General", 800, "tab-a"), _row("General", 850, "tab-b")])
    result = await _wait(_controller(sim), label="General")
    assert result["matched"] is True and result["match_count"] == 2


async def test_with_a_web_overlay_held_the_probed_read_is_judged_and_counted():
    """A held web overlay sends a static match to the probed read, as the
    docs say, and that read's count includes what only probing finds."""
    sim = _Sim(static=TWO[:1], probed=[_row("General", 800, "general-tab")])
    ctrl = _controller(sim)
    ctrl._web_overlay[SIM] = ([], time.time())  # held, with nothing in it to merge
    result = await _wait(ctrl, label="General")
    assert sim.calls[:2] == [False, True]
    assert result["matched"] is True and result["match_count"] == 2
