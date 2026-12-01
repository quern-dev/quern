"""`wait_for_element` says how many elements matched (#816).

With Settings' search open the root's rows are still in the tree behind the
results, so a wait on "General" matched the copy under the overlay and
answered `matched: true` with nothing to say there were two. The first match
in tree order is still the one judged; `match_count` says it was one of
several, as `get_element_state`'s answer does.
"""

from __future__ import annotations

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
