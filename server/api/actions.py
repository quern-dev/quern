"""One log entry per completed quern action, for the API layer.

The spine of the combined trace. Every handler that does something on a
caller's behalf wraps it in `action(...)`, and exactly one entry is written
when the block ends -- however it ends, because a failure is the entry most
worth having.

What counts as an action is decided by *who invoked it*, not by which module
it lives in: a thing quern did for a caller is an action, while the same work
reached from a terminal by someone running `quern setup` is not -- they are
watching it happen.

See docs/proposals/logging-spec.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import time
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import HTTPException

from server import logging_ext
from server.logging_ext import (
    reset_current_action,
    set_current_action,
)
from server.session import current_session

logger = logging.getLogger(__name__)

#: Outcomes of an action that did not do what a replay step would repeat.
_NOT_DONE = frozenset({"failed", "cancelled", "not_found", "ambiguous", "obstructed"})

#: The status the disconnect guard (`_run_until_client_leaves`) answers with
#: when the caller has gone: nginx's "client closed request". The guard turns
#: its cancellation into this, so an action sees an HTTPException rather than
#: a CancelledError, and must still record the action as cancelled (#848).
CLIENT_DISCONNECTED = 499


class ActionScope:
    """Collects what an action entry needs while the action is still running.

    The outcome and the resolved udid are not known until the work is done, so
    the handler fills them in and the context manager emits once, at the end.
    Exactly once: a START line plus a SUCCESS line makes a trace twice as long
    as the thing it describes, which is what `[PERF]` did.
    """

    __slots__ = (
        "name", "category", "udid", "outcome", "detail", "_start",
        "started_monotonic", "developer_image", "step",
    )

    def __init__(self, name: str, category: str) -> None:
        self.name = name
        self.category = category
        self.udid = ""
        self.outcome = "ok"
        self.detail = ""
        #: Set when this request mounted the phone's developer disk image
        #: (#664), and said on its response. On the request's own scope, which
        #: the child tasks it starts share, so no other request can take it.
        self.developer_image: str | None = None
        #: What the action did, in a form a replay can run (#813). Set by the
        #: handler only once the action has happened: an action that failed
        #: or found nothing changed nothing, and a replay must not repeat it.
        self.step: dict | None = None
        self._start = time.perf_counter()
        # Recorded as well as the perf_counter, because this one is published.
        # Same base on this platform, but perf_counter is documented only as
        # "a clock with the highest resolution", and a consumer aligning video
        # against it deserves the clock that is actually specified.
        self.started_monotonic = time.monotonic()

    @property
    def duration_ms(self) -> int:
        return int((time.perf_counter() - self._start) * 1000)


@contextlib.contextmanager
def action(
    name: str, *, category: str = "device.action",
) -> Iterator[ActionScope]:
    """Emit one action entry when the block ends, however it ends.

    A failure is still an action that happened, and it is the one most worth
    having in a trace -- so the entry is emitted from `finally`, not from the
    success path.
    """
    scope = ActionScope(name, category)
    # Set here rather than only in the decorator, so both forms behave the
    # same. They did not: a `with action(...)` handler relying on
    # `resolve_udid` to record the device got nothing, because the ContextVar
    # was only ever set by `logged_action`. Block-form handlers happen to
    # assign `act.udid` by hand, so the gap stayed invisible until a test
    # asked the question directly.
    token = set_current_action(scope)
    # The begin entry exists for one case the completion entry cannot cover:
    # an action that starts and never finishes. On a hang, a crash, or a
    # client that disconnects mid-sweep there is no completion entry at all,
    # and without this the trace simply shows nothing happened.
    #
    # It is DEBUG so the default trace stays one line per action -- turn the
    # level up (QUERN_LOG_LEVEL=debug, or `quern start -v`) and the pairs come
    # back, categorised, so `category=device.action` returns both halves.
    logging_ext.debug(
        logger, "%s started", name, category=category,
        # With the session: a begin entry is what is left of an action that
        # hung or was cut off, and that is when "which agent started this"
        # matters most (#254 review).
        extra_fields={"quern_action": name, "quern_outcome": "started",
                      "quern_session": current_session()},
    )
    try:
        yield scope
    except HTTPException as exc:
        # A 404 from a find-style call is an answer, not a fault: the element
        # genuinely was not there. Anything else is a failure.
        if exc.status_code == 404:
            scope.outcome = "not_found"
        elif exc.status_code == CLIENT_DISCONNECTED:
            # Abandoned, not broken, and possibly half-applied: a tap may have
            # gone out before the cancel. A recording reads `cancelled` as a
            # gap in the path; `failed` would drop the step as never done.
            scope.outcome = "cancelled"
        elif scope.outcome != "obstructed":   # set by the route: also an answer
            scope.outcome = "failed"
        raise
    except asyncio.CancelledError:
        # CancelledError is a BaseException, so `except Exception` misses it
        # and the entry would be written as `ok` for work that was abandoned
        # part-way. That is not hypothetical here: `_run_until_client_leaves`
        # cancels deliberately when the caller disconnects, which is the
        # common case, and reporting it as success is the exact bug the
        # action log exists to expose (CodeRabbit, #253).
        scope.outcome = "cancelled"
        raise
    except Exception:
        scope.outcome = "failed"
        raise
    finally:
        reset_current_action(token)
        logging_ext.action(
            logger,
            scope.name,
            category=scope.category,
            udid=scope.udid,
            outcome=scope.outcome,
            duration_ms=scope.duration_ms,
            detail=scope.detail,
            started_monotonic=scope.started_monotonic,
            # Only for an action that ended well: one set before a later
            # failure must not be replayed as if it had happened.
            step=scope.step if scope.outcome not in _NOT_DONE else None,
        )

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# UI inspection & interaction
# ---------------------------------------------------------------------------




def logged_action(
    name: str, *, category: str = "device.action",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator form, for handlers too long to wrap in a `with` block.

    Deliberately a decorator and not middleware. It wraps the endpoint
    *function*, so it sees the real exception and the real return value, it is
    opt-in per route rather than guessing from a status code, and it never
    touches `send`/`receive` -- which is what streaming endpoints and the
    disconnect guard depend on.

    The handler names its device with `current_action().udid = resolved`.
    """
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                # `action` owns the ContextVar, so both forms get it
                # from one place.
                with action(name, category=category):
                    return await fn(*args, **kwargs)
            return wrapper

        # A sync handler is rarer here but FastAPI accepts them, and
        # `await`ing one raises. Every route decorated today is async, so this
        # branch is a guard against the next one rather than a fix for a
        # current bug -- a silent TypeError at request time is a bad way to
        # find out.
        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            with action(name, category=category):
                return fn(*args, **kwargs)
        return sync_wrapper
    return decorate
