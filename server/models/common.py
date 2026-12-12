"""Shared building blocks: UTC datetimes, env-name rules, and the mixins
several response models carry.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
)


def _as_utc(value: datetime | None) -> datetime | None:
    """Read a naive datetime as UTC.

    `?since=2026-09-21T12:00:00` is valid ISO 8601 and FastAPI parses it to a
    *naive* datetime. Everything it is compared against here is UTC-aware, so
    the comparison raises `TypeError: can't compare offset-naive and
    offset-aware datetimes` and a well-formed request comes back as HTTP 500.

    **`replace`, not `astimezone`.** `replace(tzinfo=UTC)` reads the wall
    clock the caller sent as UTC. `astimezone(UTC)` would read it as the
    *server's* local time and convert -- silently shifting the window by the
    machine's offset and returning the wrong rows rather than an error. The
    two are identical when the server runs in UTC, which is what CI does, so
    the wrong one passes every test unless the timezone is pinned to
    something else. See #259, where that cost an hour twice in one sitting.

    Naive is accepted rather than rejected because it is valid ISO 8601 and
    every hand-typed query omits the offset. Refusing it would turn a
    500 into a 422 without helping anyone.
    """
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


#: A datetime query parameter or field that tolerates a missing offset.
#:
#: Use this for **every** new datetime input. The per-handler
#: `if x.tzinfo is None` is what left six endpoints returning 500 on a
#: well-formed request while three others had been fixed one at a time --
#: the eighth would have been missed too. Annotating the type means a new
#: endpoint inherits the behaviour instead of having to remember it.
UtcDatetime = Annotated[datetime, AfterValidator(_as_utc)]


class SimulatorTlsNote(BaseModel):
    """Mixin for flow results that can be filtered to one simulator (#354)."""

    simulator_tls_note: str | None = None
    """Set when the result is filtered to a simulator whose TLS local capture
    passes through undecrypted, because it does not trust the CA. Its HTTPS
    requests are not in this result, and this says why and how to see them.
    Present even when there are no flows -- that is when it matters, since a
    passed-through simulator otherwise reads exactly like an app making no
    requests."""


class Completeness(BaseModel):
    """Whether an answer drawn from a fixed-size store can be trusted whole.

    The log buffers and the flow store evict their oldest entries at
    capacity, so "nothing matched" and "everything that matched is gone" used
    to come back identical: `total: 0` either way. An agent reading the first
    concluded the second -- confidently, and wrongly -- which is the failure
    #255, #313 and #318 describe. These fields separate them, on every log
    and flow answer that can be cut short.
    """

    truncated: bool = Field(
        default=False,
        description=(
            "True when entries stamped inside the requested window were "
            "evicted before this call, so the result -- including any count "
            "-- may be missing some. It says 'may', not 'is': the evicted "
            "entries are not known to match this query's other filters. False "
            "is a guarantee that nothing in the window was lost, with one "
            "exception: for a log tail (the newest N), false means only that "
            "the entries returned really are the newest N. Removals made by a "
            "filter change are not evictions; the call that changed the filter "
            "reports them as `purged`. To get a clean answer, ask about a "
            "window that starts after `complete_after`, or capture less (a "
            "narrower filter at the source) so the store turns over less often. "
            "On a summary delta (`since_cursor`) the window is \"arrived since "
            "the cursor\": true means something that arrived after it was "
            "evicted before this call."
        ),
    )
    complete_after: datetime | None = Field(
        default=None,
        description=(
            "Nothing stamped after this time has been evicted, so a window "
            "starting later is complete. Null only when nothing relevant was "
            "ever evicted."
        ),
    )
    eviction_note: str | None = Field(
        default=None,
        description=(
            "Set when `truncated` is: which process and library (or subsystem) "
            "the recent evictions mostly came from, with its share, and the "
            "set_log_filter call that keeps it out of the buffer (#797)."
        ),
    )


class Redaction(BaseModel):
    """What a flow answer hid, and what it was asked to show (#742)."""

    #: The secret header and query-parameter names redacted in this answer.
    redacted: list[str] | None = None
    #: What `reveal` asked to be shown: names, or ["*"] for everything.
    revealed: list[str] | None = None
    #: Said when anything was redacted -- how to see it -- and when a body that
    #: could hold a secret (not JSON or form) was shown as captured (#749).
    redaction_note: str | None = None


#: An env name a shell could export, as `start_profile` requires.
#: `env_name_shown` below is shared with `launch_app`, whose check is looser.
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NAME_PART = re.compile(r"[A-Za-z0-9_]*")


def env_name_shown(name: str) -> str:
    """A refused env name as it may be shown: up to its first character no
    name holds. Written as one string, `TOKEN=secret` is the obvious mistake,
    and quoting it whole would hand the value back (review on #839)."""
    head = _NAME_PART.match(name).group()
    return head if head == name else head + "…"
